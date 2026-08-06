from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import shutil
import sqlite3
import secrets
import tempfile
import time
import uuid
from contextlib import closing, contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping, Sequence

from ..contracts.assist_public_work import (
    ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
    PUBLIC_WORK_ANALYSIS_KINDS,
    PUBLIC_WORK_CONTINUATION_SCHEMA,
    PUBLIC_WORK_EMPTY_PREFIX_DIGEST,
    PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS,
    PUBLIC_WORK_QUERY_CLOSURE_SCHEMA,
    PUBLIC_WORK_RESULT_EXTENTS,
    WORK_VIEW_TOKEN_SCHEMA,
    public_work_consumed_prefix_digest,
    public_work_focus_digest,
)
from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
    GovernedScopeRecord,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from ..contracts.storage import atomic_replace, process_file_lock
from ..contracts.http_server import HttpConflictError
from ..contracts.models import ProjectRecord
from ..contracts.paths import ContextPaths
from ..contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_APPLICATION_RECEIPT_SCHEMA,
    PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
    PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA,
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
    PublicProjectWorkContractError,
    public_project_work_payload_hash,
    validate_public_project_work_catalog_transaction,
    validate_public_project_work_contribution_command,
    validate_public_project_work_filters,
    validate_public_project_work_query_cursor,
    validate_public_project_work_observation,
    validate_public_project_work_participation_command,
    validate_public_project_work_project_id,
    validate_public_project_work_selector,
    validate_public_project_work_target_selector,
    validate_public_project_work_verification_command,
    validate_work_catalog_proposal,
)
from ..contracts.query import bounded_search_query_terms, sparse_search_document_terms
from ..contracts.sqlite_runtime import (
    assert_exact_runtime_sqlite_schema,
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import now_iso, sha256_text
from .generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetConflictError,
)


_LOGGER = logging.getLogger(__name__)


PUBLIC_PROJECT_WORK_CONTROL_SCHEMA = "public_project_work_control.v1"
PUBLIC_PROJECT_WORK_INDEX_SCHEMA = "public_project_work_index.v1"
PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA = "public_project_work_projection.v1"
PUBLIC_PROJECT_WORK_MERGE_LEASE_SECONDS = 300
PUBLIC_PROJECT_WORK_PROJECTION_LEASE_SECONDS = 120
PUBLIC_PROJECT_WORK_PROPOSAL_TTL_SECONDS = 30 * 24 * 60 * 60
PUBLIC_PROJECT_WORK_MAX_FUTURE_CLOCK_SKEW_SECONDS = 5 * 60
_TERMINAL_CATALOG_LIFECYCLES = frozenset(
    {"cancelled", "superseded", "archived"}
)
_DELIVERY_CONTRIBUTOR_ROLES = frozenset(
    {"primary_owner", "contributor", "coordinator", "maintainer"}
)
_DELIVERY_CONTRIBUTION_TEXT_FIELDS = (
    "observed_stage",
    "understanding_delta",
    "approach_delta",
    "execution_plan_delta",
    "progress_delta",
    "blocker_delta",
    "next_action_delta",
)
_ACTOR_CURRENT_STATUS_SOURCE_KINDS = frozenset(
    {"authenticated_mcp", "conversation_window"}
)
_PUBLIC_PROJECT_WORK_CONTROL_TABLES = frozenset(
    {
        "control_meta",
        "project_state",
        "catalog_revisions",
        "catalog_proposals",
        "pending_clarifications",
        "contributions",
        "verification_attestations",
        "feature_verification_state",
        "participation_grants",
        "work_package_state",
        "merge_units",
        "terminal_receipts",
        "projection_jobs",
        "feature_progress_current",
    }
)
_PUBLIC_PROJECT_WORK_CONTROL_COLUMNS = {
    "control_meta": ("key", "value"),
    "project_state": (
        "project_id",
        "governed_scope_ref",
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "access_principals_json",
        "catalog_revision",
        "catalog_json",
        "source_generation",
        "query_view_generation",
    ),
    "catalog_revisions": (
        "project_id",
        "catalog_revision",
        "catalog_json",
    ),
    "catalog_proposals": (
        "proposal_id",
        "payload_hash",
        "project_id",
        "actor_user_id",
        "actor_project_role",
        "base_catalog_revision",
        "proposal_kind",
        "origin_selector_json",
        "target_json",
        "patch_json",
        "explicitness",
        "source_json",
        "state",
        "expires_at",
        "created_at",
        "updated_at",
    ),
    "pending_clarifications": (
        "clarification_id",
        "project_id",
        "target_key",
        "target_json",
        "question",
        "source_proposal_id",
        "state",
        "expires_at",
        "updated_at",
    ),
    "contributions": (
        "contribution_seq",
        "contribution_id",
        "payload_hash",
        "project_id",
        "feature_id",
        "work_package_id",
        "contributor_user_id",
        "contributor_role",
        "source_kind",
        "source_id",
        "source_revision",
        "source_hash",
        "source_occurred_at_epoch",
        "supersedes_contribution_id",
        "contribution_json",
        "accepted_at",
    ),
    "verification_attestations": (
        "attestation_id",
        "payload_hash",
        "project_id",
        "feature_id",
        "work_package_id",
        "verification_revision",
        "attestor_user_id",
        "delivery_subject_json",
        "resulting_state_json",
    ),
    "feature_verification_state": (
        "project_id",
        "feature_id",
        "verification_revision",
        "verification_state_json",
    ),
    "participation_grants": (
        "project_id",
        "principal_user_id",
        "participation_mode",
        "allowed_attention_modes_json",
        "grant_revision",
        "scope_acl_version",
        "scope_lifecycle_epoch",
    ),
    "work_package_state": (
        "project_id",
        "feature_id",
        "work_package_id",
        "canonical_resource_id",
        "note_revision",
        "note_content_hash",
        "note_grant_id",
        "note_verification_revision",
        "note_contribution_high_watermark",
        "contribution_high_watermark",
        "verification_revision",
        "verification_state_json",
        "status",
        "note_status",
        "note_review_state",
        "note_conflict_fields_json",
        "last_input_revision_set_digest",
        "updated_at",
    ),
    "merge_units": (
        "merge_unit_id",
        "project_id",
        "feature_id",
        "work_package_id",
        "state",
        "catalog_revision",
        "contribution_high_watermark",
        "verification_revision",
        "control_base_note_revision",
        "control_base_note_content_hash",
        "generated_base_note_revision",
        "generated_base_note_content_hash",
        "generated_commit_started",
        "canonical_resource_id",
        "governed_scope_ref",
        "scope_acl_version",
        "scope_lifecycle_epoch",
        "access_principals_json",
        "frozen_work_package_status",
        "input_revision_set_digest",
        "lease_token",
        "lease_expires_at_epoch",
        "created_at",
    ),
    "terminal_receipts": (
        "receipt_id",
        "payload_hash",
        "principal_user_id",
        "receipt_json",
    ),
    "projection_jobs": (
        "source_generation",
        "state",
        "lease_token",
        "lease_expires_at_epoch",
    ),
    "feature_progress_current": (
        "project_id",
        "feature_id",
        "feature_progress_revision",
        "catalog_revision",
        "input_note_revision_set_digest",
        "progress_json",
        "source_generation",
    ),
}


class PublicProjectWorkError(RuntimeError):
    pass


class PublicProjectWorkAuthorizationError(PermissionError, PublicProjectWorkError):
    pass


class PublicProjectWorkConflictError(
    HttpConflictError, PublicProjectWorkError
):
    pass


class PublicProjectWorkStaleError(PublicProjectWorkConflictError):
    response_status = "stale"


class PublicProjectWorkAttentionOverflowError(
    PublicProjectWorkConflictError
):
    pass


def _empty_public_project_work_query_result(
    *, generation: int, offset: int
) -> dict[str, Any]:
    bounded_offset = max(0, int(offset))
    return {
        "generation": max(0, int(generation)),
        "query_summary": {
            "matched_total": 0,
            "target_resolution": {
                "mode": "no_match",
                "is_unique": False,
                "resolved_object": {},
            },
            "object_kind_counts": {},
            "formal_status_counts": {},
            "work_package_formal_status_counts": {},
            "work_package_progress_counts": {
                "matched": 0,
                "no_progress_observed": 0,
                "implementation_in_progress": 0,
                "implementation_reported_complete": 0,
                "verification_pending_after_completion_claim": 0,
                "reported_blocker": 0,
                "waiting_on_dependency": 0,
                "formal_done": 0,
                "verification_failed": 0,
            },
            "latest_matched_work_update_at": "",
            "feature_count": 0,
            "feature_summaries": [],
            "feature_summaries_truncated": False,
            "workstream_count": 0,
            "workstream_summaries": [],
            "workstream_summaries_truncated": False,
        },
        "page": {
            "offset": bounded_offset,
            "returned_count": 0,
            "matched_total": 0,
            "has_more": False,
        },
        "items": [],
    }


def assert_public_project_work_control_schema(
    paths: ContextPaths,
) -> None:
    """Validate an existing central Progress store without creating or writing it."""

    db_path = (
        paths.team_root
        / "transactions"
        / "public-project-work-progress"
        / "control.sqlite3"
    )
    _assert_public_project_work_control_schema_snapshot(db_path)


def _assert_public_project_work_control_schema_path(db_path: Path) -> None:
    assert_exact_runtime_sqlite_schema(
        db_path,
        table_columns=_PUBLIC_PROJECT_WORK_CONTROL_COLUMNS,
        meta_table="control_meta",
        schema_version=PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
        reset_required_error=(
            "public_project_work_control_schema_reset_required"
        ),
    )


def _assert_public_project_work_control_schema_snapshot(db_path: Path) -> None:
    """Inspect main DB + WAL from a stable temp snapshot, never the authority."""

    if not db_path.is_file():
        return
    source_wal = Path(f"{db_path}-wal")
    with tempfile.TemporaryDirectory(prefix="shared-context-schema-check-") as raw:
        snapshot_root = Path(raw)
        snapshot_db = snapshot_root / db_path.name
        snapshot_wal = Path(f"{snapshot_db}-wal")
        for _attempt in range(3):
            try:
                before = _sqlite_snapshot_signature(db_path, source_wal)
                if before[0] is None:
                    raise FileNotFoundError(db_path)
                snapshot_db.unlink(missing_ok=True)
                snapshot_wal.unlink(missing_ok=True)
                shutil.copyfile(db_path, snapshot_db)
                if before[1] is not None:
                    shutil.copyfile(source_wal, snapshot_wal)
                after = _sqlite_snapshot_signature(db_path, source_wal)
            except OSError:
                time.sleep(0.01)
                continue
            if before == after:
                _assert_public_project_work_control_schema_path(snapshot_db)
                return
            time.sleep(0.01)
    raise RuntimeError("public_project_work_control_schema_check_retry_required")


def _sqlite_snapshot_signature(
    db_path: Path,
    wal_path: Path,
) -> tuple[tuple[int, int] | None, tuple[int, int] | None]:
    def signature(path: Path) -> tuple[int, int] | None:
        try:
            stat = path.stat()
        except FileNotFoundError:
            return None
        return (int(stat.st_size), int(stat.st_mtime_ns))

    return signature(db_path), signature(wal_path)


class PublicProjectWorkStore:
    """Single authoritative WAL store for the Progress product plane."""

    def __init__(self, paths: ContextPaths | Path) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.root = (
            self.paths.team_root
            / "transactions"
            / "public-project-work-progress"
        )
        self.db_path = self.root / "control.sqlite3"
        self.root.mkdir(parents=True, exist_ok=True)
        _assert_public_project_work_control_schema_path(self.db_path)
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=_CONTROL_SCHEMA,
            meta_table="control_meta",
            schema_version=PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
            reset_required_error="public_project_work_control_schema_reset_required",
        )
        if set(self.schema_tables()) != set(
            _PUBLIC_PROJECT_WORK_CONTROL_TABLES
        ):
            raise RuntimeError(
                "public_project_work_control_schema_reset_required"
            )
        if self.schema_columns() != _PUBLIC_PROJECT_WORK_CONTROL_COLUMNS:
            raise RuntimeError(
                "public_project_work_control_schema_reset_required"
            )

    def connect(self) -> sqlite3.Connection:
        return open_runtime_sqlite(self.db_path)

    def schema_tables(self) -> list[str]:
        with closing(self.connect()) as db:
            rows = db.execute(
                """SELECT name FROM sqlite_master
                   WHERE type='table' AND name NOT LIKE 'sqlite_%'
                   ORDER BY name"""
            ).fetchall()
        return [str(row["name"]) for row in rows]

    def schema_columns(self) -> dict[str, tuple[str, ...]]:
        with closing(self.connect()) as db:
            return {
                table: tuple(
                    str(row["name"])
                    for row in db.execute(
                        f"PRAGMA table_info({table})"
                    ).fetchall()
                )
                for table in sorted(_PUBLIC_PROJECT_WORK_CONTROL_TABLES)
            }

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(self.db_path) as db:
            yield db

    def storage_status(self) -> dict[str, Any]:
        with closing(self.connect()) as db:
            projects = int(db.execute("SELECT COUNT(*) FROM project_state").fetchone()[0])
            pending_merges = int(
                db.execute(
                    "SELECT COUNT(*) FROM merge_units WHERE state IN ('pending','leased','retryable')"
                ).fetchone()[0]
            )
            suspended_merges = int(
                db.execute(
                    "SELECT COUNT(*) FROM merge_units WHERE state='suspended'"
                ).fetchone()[0]
            )
            pending_projections = int(
                db.execute(
                    "SELECT COUNT(*) FROM projection_jobs WHERE state IN ('pending','leased','retryable')"
                ).fetchone()[0]
            )
        return {
            "plane": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
            "authority": "single_sqlite_wal",
            "schema_version": PUBLIC_PROJECT_WORK_CONTROL_SCHEMA,
            "control_db_path": str(self.db_path),
            "projects": projects,
            "pending_merges": pending_merges,
            "suspended_merges": suspended_merges,
            "pending_projections": pending_projections,
        }

    def terminal_receipt(
        self,
        receipt_id: str,
        *,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT payload_hash, receipt_json FROM terminal_receipts WHERE receipt_id=?",
                (receipt_id,),
            ).fetchone()
        if row is None:
            return None
        if str(row["payload_hash"]) != payload_hash:
            raise PublicProjectWorkConflictError(
                "public_project_work_terminal_receipt_payload_conflict"
            )
        return json.loads(str(row["receipt_json"]))

    def current_catalog(self, project_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT catalog_json FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
        return json.loads(str(row["catalog_json"])) if row is not None else None

    def current_project_state(self, project_id: str) -> dict[str, Any] | None:
        with closing(self.connect()) as db:
            row = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
        return _row_dict(row) if row is not None else None


class PublicProjectWorkProjection:
    """Rebuildable, immutable Progress query generations."""

    def __init__(self, paths: ContextPaths | Path) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.root = self.paths.team_root / "indexes" / "public-project-work-progress"
        self.generations = self.root / "generations"
        self.state_path = self.root / "state.json"
        self.generations.mkdir(parents=True, exist_ok=True)

    def generation_db_path(self, generation: int) -> Path:
        return (
            self.generations
            / str(int(generation))
            / "query-index"
            / "index.sqlite3"
        )

    def state(self) -> dict[str, Any]:
        if not self.state_path.is_file():
            return {
                "schema_version": PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
                "query_view_generation": 0,
                "document_count": 0,
                "generation_digest": "",
            }
        value = json.loads(self.state_path.read_text(encoding="utf-8"))
        if value.get("schema_version") != PUBLIC_PROJECT_WORK_INDEX_SCHEMA:
            raise PublicProjectWorkConflictError(
                "public_project_work_index_schema_reset_required"
            )
        return value

    def build(
        self,
        generation: int,
        documents: Sequence[Mapping[str, Any]],
    ) -> tuple[dict[str, Any], Path]:
        generation_id = str(int(generation))
        generation_root = (
            self.generations / generation_id / "query-index"
        )
        generation_root.mkdir(parents=True, exist_ok=True)
        staged_db = generation_root / f"index.{uuid.uuid4().hex}.stage"
        db = sqlite3.connect(staged_db)
        try:
            db.execute("PRAGMA journal_mode=OFF")
            db.execute("PRAGMA synchronous=FULL")
            db.executescript(
                """
                CREATE TABLE metadata(key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE documents(
                    document_id TEXT PRIMARY KEY,
                    object_kind TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    workstream_id TEXT NOT NULL,
                    milestone_id TEXT NOT NULL,
                    feature_id TEXT NOT NULL,
                    work_package_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    relation_priorities_json TEXT NOT NULL,
                    roles_json TEXT NOT NULL,
                    status TEXT NOT NULL,
                    lifecycle TEXT NOT NULL,
                    freshness TEXT NOT NULL,
                    dependencies_json TEXT NOT NULL,
                    compact_json TEXT NOT NULL,
                    selector_json TEXT NOT NULL,
                    read_material_json TEXT NOT NULL,
                    default_visible INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE postings(
                    term TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    PRIMARY KEY(term, document_id)
                ) WITHOUT ROWID;
                CREATE TABLE exact_matches(
                    term TEXT NOT NULL,
                    document_id TEXT NOT NULL,
                    PRIMARY KEY(term, document_id)
                ) WITHOUT ROWID;
                CREATE INDEX documents_project_kind ON documents(project_id, object_kind);
                """
            )
            normalized = sorted(
                (_json_clone(dict(item)) for item in documents),
                key=lambda item: str(item["document_id"]),
            )
            for item in normalized:
                compact = dict(item["compact"])
                selector = validate_public_project_work_selector(
                    item["selector"],
                    expected_project_id=str(item["project_id"]),
                )
                if (
                    str(selector["object_kind"])
                    != str(item["object_kind"])
                    or str(selector["feature_id"])
                    != str(item.get("feature_id", ""))
                    or str(selector["work_package_id"])
                    != str(item.get("work_package_id", ""))
                    or not isinstance(item["default_visible"], bool)
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_index_document_invalid"
                    )
                read_material = _json_clone(dict(item["read_material"]))
                if str(selector["object_read_digest"]) != sha256_text(
                    _canonical_json(read_material)
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_index_read_material_invalid"
                    )
                db.execute(
                    "INSERT INTO documents VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        item["document_id"],
                        item["object_kind"],
                        item["project_id"],
                        item.get("workstream_id", ""),
                        item.get("milestone_id", ""),
                        item.get("feature_id", ""),
                        item.get("work_package_id", ""),
                        item.get("owner_user_id", ""),
                        _canonical_json(
                            item.get("relation_priorities", {})
                        ),
                        _canonical_json(item.get("roles", [])),
                        item.get("status", ""),
                        item.get("lifecycle", ""),
                        item.get("freshness", ""),
                        _canonical_json(item.get("dependencies", [])),
                        _canonical_json(compact),
                        _canonical_json(selector),
                        _canonical_json(read_material),
                        int(bool(item["default_visible"])),
                        item.get("updated_at", ""),
                    ),
                )
                searchable_fields = [
                    compact.get("title", ""),
                    compact.get("summary", ""),
                    compact.get("aliases", []),
                    item.get("roles", []),
                    item.get("status", ""),
                    item.get("lifecycle", ""),
                    item.get("feature_id", ""),
                    item.get("work_package_id", ""),
                    item.get("workstream_id", ""),
                    item.get("milestone_id", ""),
                    item.get("owner_user_id", ""),
                    list(item.get("relation_priorities", {})),
                    item.get("dependencies", []),
                    compact.get("milestone_id", ""),
                    compact.get("module_id", ""),
                    compact.get("release", ""),
                    compact.get("workstream_title", ""),
                    compact.get("workstream_aliases", []),
                ]
                for term in _projection_exact_terms(item, compact):
                    db.execute(
                        "INSERT INTO exact_matches(term,document_id) VALUES(?,?)",
                        (term, item["document_id"]),
                    )
                for term in sparse_search_document_terms(
                    searchable_fields
                ):
                    db.execute(
                        "INSERT OR IGNORE INTO postings(term,document_id) VALUES(?,?)",
                        (term, item["document_id"]),
                    )
            generation_digest = sha256_text(
                _canonical_json(normalized)
            )
            for key, value in (
                ("schema_version", PUBLIC_PROJECT_WORK_INDEX_SCHEMA),
                ("query_view_generation", generation_id),
                ("generation_digest", generation_digest),
                ("document_count", str(len(normalized))),
            ):
                db.execute("INSERT INTO metadata VALUES(?,?)", (key, value))
            db.commit()
        except Exception:
            db.close()
            staged_db.unlink(missing_ok=True)
            if generation_root.is_dir() and not any(
                generation_root.iterdir()
            ):
                generation_root.rmdir()
            generation_parent = generation_root.parent
            if generation_parent.is_dir() and not any(
                generation_parent.iterdir()
            ):
                generation_parent.rmdir()
            raise
        else:
            db.close()
        state = {
            "schema_version": PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
            "query_view_generation": int(generation),
            "document_count": len(documents),
            "generation_digest": generation_digest,
        }
        return state, staged_db

    def generation_state(self, generation: int) -> dict[str, Any]:
        generation_id = str(int(generation))
        db_path = self.generation_db_path(generation)
        if not db_path.is_file():
            raise PublicProjectWorkConflictError(
                "public_project_work_index_generation_missing"
            )
        with closing(
            sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        ) as db:
            rows = db.execute(
                "SELECT key, value FROM metadata"
            ).fetchall()
        metadata = {str(key): str(value) for key, value in rows}
        if metadata.get("schema_version") != PUBLIC_PROJECT_WORK_INDEX_SCHEMA:
            raise PublicProjectWorkConflictError(
                "public_project_work_index_schema_reset_required"
            )
        if int(metadata.get("query_view_generation", "0")) != int(
            generation
        ):
            raise PublicProjectWorkConflictError(
                "public_project_work_index_generation_mismatch"
            )
        return {
            "schema_version": PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
            "query_view_generation": int(generation),
            "document_count": int(metadata.get("document_count", "0")),
            "generation_digest": str(
                metadata.get("generation_digest", "")
            ),
        }

    def install_generation(
        self,
        state: Mapping[str, Any],
        staged_db: Path,
    ) -> dict[str, Any]:
        generation = int(state["query_view_generation"])
        generation_id = str(generation)
        generation_root = (
            self.generations / generation_id / "query-index"
        )
        final_db = self.generation_db_path(generation)
        expected = {
            "schema_version": PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
            "query_view_generation": generation,
            "document_count": int(state["document_count"]),
            "generation_digest": str(state["generation_digest"]),
        }
        try:
            os.link(staged_db, final_db)
        except FileExistsError:
            installed = self.generation_state(generation)
            if installed != expected:
                raise PublicProjectWorkConflictError(
                    "public_project_work_index_generation_immutable_conflict"
                )
        else:
            try:
                installed = self.generation_state(generation)
            except Exception:
                final_db.unlink(missing_ok=True)
                raise
            if installed != expected:
                final_db.unlink(missing_ok=True)
                raise PublicProjectWorkConflictError(
                    "public_project_work_index_generation_install_mismatch"
                )
        finally:
            staged_db.unlink(missing_ok=True)
        return expected

    def reconcile(
        self,
        *,
        official_generation: int,
        retained_generations: set[int],
    ) -> dict[str, Any]:
        generation = int(official_generation)
        retained = {
            int(value) for value in retained_generations if int(value) > 0
        }
        if generation < 1:
            state = {
                "schema_version": PUBLIC_PROJECT_WORK_INDEX_SCHEMA,
                "query_view_generation": 0,
                "document_count": 0,
                "generation_digest": "",
            }
            _atomic_write_json(self.state_path, state)
            return state
        if generation not in retained:
            raise PublicProjectWorkConflictError(
                "public_project_work_projection_authority_inconsistent"
            )
        state = self.generation_state(generation)
        _atomic_write_json(self.state_path, state)
        for child in self.generations.iterdir():
            if not child.is_dir():
                continue
            try:
                child_generation = int(child.name)
            except ValueError:
                continue
            if child_generation <= generation:
                for temporary in child.rglob("*.stage"):
                    try:
                        temporary.unlink(missing_ok=True)
                    except OSError:
                        continue
                legacy_db = child / "index.sqlite3"
                if self.generation_db_path(child_generation).is_file():
                    try:
                        legacy_db.unlink(missing_ok=True)
                    except OSError:
                        pass
            if (
                child_generation >= generation
                or child_generation in retained
            ):
                continue
            try:
                shutil.rmtree(child)
            except OSError:
                continue
        return state

    def query(
        self,
        *,
        generation: int,
        project_id: str,
        principal_user_id: str,
        principal_is_maintainer: bool,
        query: str,
        filters: Mapping[str, str],
        limit: int,
        offset: int = 0,
        default_visible_only: bool | None = None,
    ) -> dict[str, Any]:
        generation = int(generation)
        if generation < 1:
            return _empty_public_project_work_query_result(
                generation=0,
                offset=offset,
            )
        db_path = self.generation_db_path(generation)
        if not db_path.is_file():
            raise PublicProjectWorkConflictError(
                "public_project_work_index_generation_missing"
            )
        self.generation_state(generation)
        terms = bounded_search_query_terms(
            query,
            allow_empty=True,
            reason_prefix="public_project_work_query",
        )
        clauses = ["document.project_id=?"]
        filter_parameters: list[Any] = [project_id]
        direct_columns = {
            "workstream_id": "workstream_id",
            "milestone_id": "milestone_id",
            "feature_id": "feature_id",
            "work_package_id": "work_package_id",
            "owner_user_id": "owner_user_id",
            "status": "status",
            "business_lifecycle": "lifecycle",
            "freshness": "freshness",
        }
        for field, column in direct_columns.items():
            if field not in filters:
                continue
            clauses.append(f"document.{column}=?")
            filter_parameters.append(filters[field])
        if default_visible_only is None:
            default_visible_only = not str(query).strip() and not filters
        if default_visible_only:
            clauses.append("document.default_visible=1")
        if "role" in filters:
            clauses.append(
                """EXISTS(
                       SELECT 1 FROM json_each(document.roles_json)
                       WHERE json_each.value=?
                   )"""
            )
            filter_parameters.append(filters["role"])
        if "dependency_id" in filters:
            clauses.append(
                """EXISTS(
                       SELECT 1 FROM json_each(document.dependencies_json)
                       WHERE json_each.value=?
                   )"""
            )
            filter_parameters.append(filters["dependency_id"])
        where_sql = " AND ".join(clauses)
        bounded_limit = max(1, min(int(limit), 500))
        bounded_offset = max(0, int(offset))
        relation_sql = """COALESCE(
            (
                SELECT CAST(relation.value AS INTEGER)
                FROM json_each(document.relation_priorities_json)
                     AS relation
                WHERE relation.key=?
                LIMIT 1
            ),
            CASE
                WHEN ? AND document.object_kind='feature' THEN 2
                WHEN ? AND document.object_kind IN (
                    'catalog', 'work_package'
                ) THEN 3
                WHEN document.object_kind='feature' THEN 4
                ELSE 5
            END
        )"""
        relation_parameters = (
            principal_user_id,
            int(bool(principal_is_maintainer)),
            int(bool(principal_is_maintainer)),
        )
        with closing(sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)) as db:
            db.row_factory = sqlite3.Row
            exact_query = _normalize_projection_exact_term(query)
            resolved_target = _resolve_projection_query_target(
                db,
                normalized_query=exact_query,
                where_sql=where_sql,
                where_parameters=filter_parameters,
            )
            if resolved_target is not None:
                where_sql += " AND document.document_id=?"
                filter_parameters.append(resolved_target["document_id"])
            if terms:
                placeholders = ",".join("?" for _ in terms)
                match_cte = f"""WITH lexical AS (
                        SELECT document_id, COUNT(*) AS lexical_score
                        FROM postings
                        WHERE term IN ({placeholders})
                        GROUP BY document_id
                    ), exact AS (
                        SELECT document_id
                        FROM exact_matches
                        WHERE term=?
                    )"""
                match_from = """documents AS document
                    LEFT JOIN lexical USING(document_id)
                    LEFT JOIN exact USING(document_id)"""
                match_where = (
                    where_sql
                    if resolved_target is not None
                    else where_sql
                    + " AND (lexical.document_id IS NOT NULL "
                    + "OR exact.document_id IS NOT NULL)"
                )
                match_parameters: tuple[Any, ...] = (
                    *terms,
                    exact_query,
                    *filter_parameters,
                )
                rows = db.execute(
                    f"""{match_cte}
                        SELECT document.*,
                               {relation_sql} AS relation_priority,
                               COALESCE(lexical.lexical_score,0)
                               + CASE WHEN exact.document_id IS NOT NULL
                                      THEN 1000 ELSE 0 END AS score
                        FROM {match_from}
                        WHERE {match_where}
                        ORDER BY score DESC, relation_priority,
                                 document.updated_at DESC,
                                 document.document_id
                        LIMIT ? OFFSET ?""",
                    (
                        *terms,
                        exact_query,
                        *relation_parameters,
                        *filter_parameters,
                        bounded_limit,
                        bounded_offset,
                    ),
                ).fetchall()
            else:
                match_cte = ""
                match_from = "documents AS document"
                match_where = where_sql
                match_parameters = tuple(filter_parameters)
                rows = db.execute(
                    f"""SELECT document.*,
                              {relation_sql} AS relation_priority,
                              0 AS score
                       FROM documents AS document
                       WHERE {where_sql}
                       ORDER BY relation_priority, updated_at DESC,
                                document_id
                       LIMIT ? OFFSET ?""",
                    (
                        *relation_parameters,
                        *filter_parameters,
                        bounded_limit,
                        bounded_offset,
                    ),
                ).fetchall()
            grouped_counts = db.execute(
                f"""{match_cte}
                    SELECT document.object_kind, document.status, COUNT(*) AS total
                    FROM {match_from}
                    WHERE {match_where}
                    GROUP BY document.object_kind, document.status
                    ORDER BY document.object_kind, document.status""",
                match_parameters,
            ).fetchall()
            delivery_counts = db.execute(
                f"""{match_cte}
                    SELECT
                      SUM(CASE WHEN document.object_kind='work_package'
                               THEN 1 ELSE 0 END) AS work_packages,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND COALESCE(json_extract(
                                  document.compact_json,
                                  '$.delivery_state.implementation_status'
                                ),'not_started')='not_started'
                               THEN 1 ELSE 0 END) AS no_progress_observed,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND COALESCE(json_extract(
                                  document.compact_json,
                                  '$.delivery_state.implementation_status'
                                ),'not_started')='in_progress'
                               THEN 1 ELSE 0 END) AS implementation_in_progress,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND COALESCE(json_extract(
                                  document.compact_json,
                                  '$.delivery_state.implementation_reported_complete'
                                ),0)=1 THEN 1 ELSE 0 END)
                        AS implementation_reported_complete,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND COALESCE(json_extract(
                                  document.compact_json,
                                  '$.delivery_state.implementation_reported_complete'
                                ),0)=1
                                AND COALESCE(json_extract(
                                  document.compact_json,
                                  '$.delivery_state.verification_status'
                                ),'missing')!='passed'
                               THEN 1 ELSE 0 END) AS verification_pending,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND EXISTS(
                                  SELECT 1 FROM json_each(
                                    document.compact_json,
                                    '$.delivery_state.blocked_reason_types'
                                  ) WHERE value='reported_blocker'
                                ) THEN 1 ELSE 0 END) AS reported_blocker,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND EXISTS(
                                  SELECT 1 FROM json_each(
                                    document.compact_json,
                                    '$.delivery_state.blocked_reason_types'
                                  ) WHERE value='dependency'
                                ) THEN 1 ELSE 0 END) AS waiting_on_dependency,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND document.status='done'
                               THEN 1 ELSE 0 END) AS formal_done,
                      SUM(CASE WHEN document.object_kind='work_package'
                                AND document.status='verification_failed'
                               THEN 1 ELSE 0 END) AS verification_failed,
                      MAX(CASE WHEN document.object_kind='work_package'
                               THEN document.updated_at ELSE '' END)
                        AS latest_work_update_at
                    FROM {match_from}
                    WHERE {match_where}""",
                match_parameters,
            ).fetchone()
            workstream_count = int(
                db.execute(
                    f"""{match_cte}
                        SELECT COUNT(DISTINCT document.workstream_id)
                        FROM {match_from}
                        WHERE {match_where}
                          AND document.workstream_id!=''""",
                    match_parameters,
                ).fetchone()[0]
            )
            workstream_rows = db.execute(
                f"""{match_cte}
                    SELECT document.workstream_id,
                           MAX(COALESCE(json_extract(
                             document.compact_json,
                             '$.workstream_title'
                           ),'')) AS title,
                           COUNT(*) AS matched_objects,
                           SUM(CASE WHEN document.object_kind='feature'
                                    THEN 1 ELSE 0 END) AS features,
                           SUM(CASE WHEN document.object_kind='work_package'
                                    THEN 1 ELSE 0 END) AS work_packages,
                           SUM(CASE WHEN document.object_kind='work_package'
                                     AND document.status='done'
                                    THEN 1 ELSE 0 END) AS formal_done,
                           SUM(CASE WHEN document.object_kind='work_package'
                                     AND COALESCE(json_extract(
                                       document.compact_json,
                                       '$.delivery_state.implementation_reported_complete'
                                     ),0)=1 THEN 1 ELSE 0 END)
                             AS implementation_reported_complete,
                           SUM(CASE WHEN document.object_kind='work_package'
                                     AND COALESCE(json_extract(
                                       document.compact_json,
                                       '$.delivery_state.implementation_reported_complete'
                                     ),0)=1
                                     AND COALESCE(json_extract(
                                       document.compact_json,
                                       '$.delivery_state.verification_status'
                                     ),'missing')!='passed'
                                    THEN 1 ELSE 0 END) AS verification_pending
                    FROM {match_from}
                    WHERE {match_where}
                      AND document.workstream_id!=''
                    GROUP BY document.workstream_id
                    ORDER BY matched_objects DESC, document.workstream_id
                    LIMIT 8""",
                match_parameters,
            ).fetchall()
            feature_count = int(
                db.execute(
                    f"""{match_cte}
                        SELECT COUNT(DISTINCT document.feature_id)
                        FROM {match_from}
                        WHERE {match_where}
                          AND document.feature_id!=''""",
                    match_parameters,
                ).fetchone()[0]
            )
            feature_match_rows = db.execute(
                f"""{match_cte}
                    SELECT document.feature_id,
                           COUNT(*) AS matched_objects,
                           SUM(CASE WHEN document.object_kind='work_package'
                                    THEN 1 ELSE 0 END) AS matched_work_packages
                    FROM {match_from}
                    WHERE {match_where}
                      AND document.feature_id!=''
                    GROUP BY document.feature_id
                    ORDER BY document.feature_id
                    LIMIT 16""",
                match_parameters,
            ).fetchall()
            feature_ids = [str(row["feature_id"]) for row in feature_match_rows]
            feature_documents: dict[str, dict[str, Any]] = {}
            feature_progress_by_id: dict[str, dict[str, Any]] = {}
            feature_work_items_by_id: dict[str, list[dict[str, Any]]] = {}
            if feature_ids:
                feature_placeholders = ",".join("?" for _ in feature_ids)
                for feature_row in db.execute(
                    f"""SELECT feature_id, status, lifecycle, freshness,
                                compact_json, updated_at
                         FROM documents
                         WHERE project_id=? AND object_kind='feature'
                           AND feature_id IN ({feature_placeholders})""",
                    (project_id, *feature_ids),
                ).fetchall():
                    feature_documents[str(feature_row["feature_id"])] = {
                        **_row_dict(feature_row),
                        "compact": json.loads(str(feature_row["compact_json"])),
                    }
                for progress_row in db.execute(
                    f"""SELECT feature_id,
                                COUNT(*) AS work_packages,
                                SUM(CASE WHEN status='done' THEN 1 ELSE 0 END)
                                  AS formal_done,
                                SUM(CASE WHEN status='verification_failed'
                                         THEN 1 ELSE 0 END)
                                  AS verification_failed,
                                SUM(CASE WHEN COALESCE(json_extract(
                                      compact_json,
                                      '$.delivery_state.implementation_status'
                                    ),'not_started')='not_started'
                                    THEN 1 ELSE 0 END)
                                  AS no_progress_observed,
                                SUM(CASE WHEN COALESCE(json_extract(
                                      compact_json,
                                      '$.delivery_state.implementation_status'
                                    ),'not_started')='in_progress'
                                    THEN 1 ELSE 0 END)
                                  AS implementation_in_progress,
                                SUM(CASE WHEN COALESCE(json_extract(
                                      compact_json,
                                      '$.delivery_state.implementation_reported_complete'
                                    ),0)=1 THEN 1 ELSE 0 END)
                                  AS implementation_reported_complete,
                                SUM(CASE WHEN COALESCE(json_extract(
                                      compact_json,
                                      '$.delivery_state.implementation_reported_complete'
                                    ),0)=1 AND COALESCE(json_extract(
                                      compact_json,
                                      '$.delivery_state.verification_status'
                                    ),'missing')!='passed'
                                    THEN 1 ELSE 0 END)
                                  AS verification_pending,
                                SUM(CASE WHEN EXISTS(
                                      SELECT 1 FROM json_each(
                                        compact_json,
                                        '$.delivery_state.blocked_reason_types'
                                      ) WHERE value='reported_blocker'
                                    ) THEN 1 ELSE 0 END)
                                  AS reported_blocker,
                                SUM(CASE WHEN EXISTS(
                                      SELECT 1 FROM json_each(
                                        compact_json,
                                        '$.delivery_state.blocked_reason_types'
                                      ) WHERE value='dependency'
                                    ) THEN 1 ELSE 0 END)
                                  AS waiting_on_dependency,
                                MAX(updated_at) AS latest_work_update_at
                         FROM documents
                         WHERE project_id=? AND object_kind='work_package'
                           AND feature_id IN ({feature_placeholders})
                         GROUP BY feature_id""",
                    (project_id, *feature_ids),
                ).fetchall():
                    feature_progress_by_id[str(progress_row["feature_id"])] = (
                        _row_dict(progress_row)
                    )
                for work_row in db.execute(
                    f"""SELECT feature_id, work_package_id, status,
                                compact_json, updated_at
                         FROM documents
                         WHERE project_id=? AND object_kind='work_package'
                           AND feature_id IN ({feature_placeholders})
                         ORDER BY feature_id, updated_at DESC, work_package_id""",
                    (project_id, *feature_ids),
                ).fetchall():
                    feature_work_items_by_id.setdefault(
                        str(work_row["feature_id"]), []
                    ).append(
                        {
                            **_row_dict(work_row),
                            "compact": json.loads(str(work_row["compact_json"])),
                        }
                    )
        object_kind_counts: dict[str, int] = {}
        formal_status_counts: dict[str, int] = {}
        work_package_formal_status_counts: dict[str, int] = {}
        for count_row in grouped_counts:
            kind = str(count_row["object_kind"])
            status = str(count_row["status"])
            total = int(count_row["total"])
            object_kind_counts[kind] = object_kind_counts.get(kind, 0) + total
            formal_status_counts[status] = (
                formal_status_counts.get(status, 0) + total
            )
            if kind == "work_package":
                work_package_formal_status_counts[status] = total
        matched_total = sum(object_kind_counts.values())
        delivery = delivery_counts or {}
        resolved_object: dict[str, Any] = {}
        if resolved_target is not None and rows:
            resolved_row = rows[0]
            resolved_compact = json.loads(str(resolved_row["compact_json"]))
            resolved_object = {
                "object_kind": str(resolved_row["object_kind"]),
                "title": str(resolved_compact.get("title", "")),
                "feature_id": str(resolved_row["feature_id"]),
                "work_package_id": str(resolved_row["work_package_id"]),
            }
        target_resolution = {
            "mode": (
                "unique_title_or_alias"
                if resolved_object
                else "no_match"
                if matched_total == 0
                else "ranked_matches"
                if str(query).strip()
                else "unfiltered"
            ),
            "is_unique": bool(resolved_object),
            "resolved_object": resolved_object,
        }
        feature_summaries: list[dict[str, Any]] = []
        for match_row in feature_match_rows:
            feature_id = str(match_row["feature_id"])
            feature_document = feature_documents.get(feature_id, {})
            feature_compact = dict(feature_document.get("compact", {}))
            feature_progress = feature_progress_by_id.get(feature_id, {})
            notable_categories: dict[str, list[dict[str, Any]]] = {
                "implementation_reported_complete": [],
                "implementation_in_progress": [],
                "reported_blocker": [],
                "waiting_on_dependency": [],
                "verification_failed": [],
            }
            notable_truncated: dict[str, bool] = {
                key: False for key in notable_categories
            }
            for work_item in feature_work_items_by_id.get(feature_id, []):
                work_compact = work_item.get("compact", {})
                if not isinstance(work_compact, Mapping):
                    continue
                delivery_state = work_compact.get("delivery_state", {})
                if not isinstance(delivery_state, Mapping):
                    delivery_state = {}
                categories: list[str] = []
                if bool(delivery_state.get("implementation_reported_complete")):
                    categories.append("implementation_reported_complete")
                if str(delivery_state.get("implementation_status", "")) == (
                    "in_progress"
                ):
                    categories.append("implementation_in_progress")
                blocked_reason_types = {
                    str(value)
                    for value in delivery_state.get("blocked_reason_types", [])
                }
                if "reported_blocker" in blocked_reason_types:
                    categories.append("reported_blocker")
                if "dependency" in blocked_reason_types:
                    categories.append("waiting_on_dependency")
                if str(work_item.get("status", "")) == "verification_failed":
                    categories.append("verification_failed")
                reference = {
                    "work_package_id": str(work_item["work_package_id"]),
                    "title": str(work_compact.get("title", "")),
                    "latest_progress": str(
                        work_compact.get("latest_progress", "")
                    ),
                    "current_blocker": str(
                        work_compact.get("current_blocker", "")
                    ),
                    "next_action": str(work_compact.get("next_action", "")),
                    "updated_at": str(work_item.get("updated_at", "")),
                }
                for category in categories:
                    if len(notable_categories[category]) < 8:
                        notable_categories[category].append(reference)
                    else:
                        notable_truncated[category] = True
            feature_summaries.append(
                {
                    "feature_id": feature_id,
                    "title": str(feature_compact.get("title", "")),
                    "goal_and_boundary": str(feature_compact.get("summary", "")),
                    "formal_status": str(feature_document.get("status", "")),
                    "business_lifecycle": str(
                        feature_document.get("lifecycle", "")
                    ),
                    "freshness": str(feature_document.get("freshness", "")),
                    "updated_at": str(feature_document.get("updated_at", "")),
                    "matched_object_count": int(match_row["matched_objects"]),
                    "matched_work_package_count": int(
                        match_row["matched_work_packages"] or 0
                    ),
                    "work_package_count": int(
                        feature_progress.get("work_packages", 0) or 0
                    ),
                    "work_package_progress_counts": {
                        "no_progress_observed": int(
                            feature_progress.get("no_progress_observed", 0) or 0
                        ),
                        "implementation_in_progress": int(
                            feature_progress.get("implementation_in_progress", 0)
                            or 0
                        ),
                        "implementation_reported_complete": int(
                            feature_progress.get(
                                "implementation_reported_complete", 0
                            )
                            or 0
                        ),
                        "verification_pending_after_completion_claim": int(
                            feature_progress.get("verification_pending", 0)
                            or 0
                        ),
                        "reported_blocker": int(
                            feature_progress.get("reported_blocker", 0) or 0
                        ),
                        "waiting_on_dependency": int(
                            feature_progress.get("waiting_on_dependency", 0) or 0
                        ),
                        "formal_done": int(
                            feature_progress.get("formal_done", 0) or 0
                        ),
                        "verification_failed": int(
                            feature_progress.get("verification_failed", 0) or 0
                        ),
                    },
                    "latest_work_update_at": str(
                        feature_progress.get("latest_work_update_at", "") or ""
                    ),
                    "notable_work_packages": notable_categories,
                    "notable_work_packages_truncated": notable_truncated,
                }
            )
        query_summary = {
            "matched_total": matched_total,
            "target_resolution": target_resolution,
            "object_kind_counts": dict(sorted(object_kind_counts.items())),
            "formal_status_counts": dict(sorted(formal_status_counts.items())),
            "work_package_formal_status_counts": dict(
                sorted(work_package_formal_status_counts.items())
            ),
            "work_package_progress_counts": {
                "matched": int(delivery["work_packages"] or 0),
                "no_progress_observed": int(
                    delivery["no_progress_observed"] or 0
                ),
                "implementation_in_progress": int(
                    delivery["implementation_in_progress"] or 0
                ),
                "implementation_reported_complete": int(
                    delivery["implementation_reported_complete"] or 0
                ),
                "verification_pending_after_completion_claim": int(
                    delivery["verification_pending"] or 0
                ),
                "reported_blocker": int(delivery["reported_blocker"] or 0),
                "waiting_on_dependency": int(
                    delivery["waiting_on_dependency"] or 0
                ),
                "formal_done": int(delivery["formal_done"] or 0),
                "verification_failed": int(
                    delivery["verification_failed"] or 0
                ),
            },
            "latest_matched_work_update_at": str(
                delivery["latest_work_update_at"] or ""
            ),
            "feature_count": feature_count,
            "feature_summaries": feature_summaries,
            "feature_summaries_truncated": feature_count > 16,
            "workstream_count": workstream_count,
            "workstream_summaries": [
                {
                    "workstream_id": str(row["workstream_id"]),
                    "title": str(row["title"]),
                    "matched_object_count": int(row["matched_objects"]),
                    "feature_count": int(row["features"] or 0),
                    "work_package_count": int(row["work_packages"] or 0),
                    "formal_done_work_package_count": int(
                        row["formal_done"] or 0
                    ),
                    "implementation_reported_complete_count": int(
                        row["implementation_reported_complete"] or 0
                    ),
                    "verification_pending_after_completion_claim_count": int(
                        row["verification_pending"] or 0
                    ),
                }
                for row in workstream_rows
            ],
            "workstream_summaries_truncated": workstream_count > 8,
        }
        return {
            "generation": generation,
            "query_summary": query_summary,
            "page": {
                "offset": bounded_offset,
                "returned_count": len(rows),
                "matched_total": matched_total,
                "has_more": bounded_offset + len(rows) < matched_total,
            },
            "items": [
                {
                    **_row_dict(row),
                    "relation_priorities": json.loads(
                        str(row["relation_priorities_json"])
                    ),
                    "roles": json.loads(str(row["roles_json"])),
                    "dependencies": json.loads(str(row["dependencies_json"])),
                    "compact": json.loads(str(row["compact_json"])),
                    "selector": json.loads(str(row["selector_json"])),
                    "read_material": json.loads(
                        str(row["read_material_json"])
                    ),
                }
                for row in rows
            ],
        }

    def read_document(
        self,
        *,
        generation: int,
        project_id: str,
        object_kind: str,
        feature_id: str,
        work_package_id: str,
    ) -> dict[str, Any]:
        generation = int(generation)
        self.generation_state(generation)
        if object_kind == "catalog":
            document_id = f"catalog:{project_id}"
        elif object_kind == "feature":
            document_id = f"feature:{project_id}:{feature_id}"
        elif object_kind == "work_package":
            document_id = (
                f"work-package:{project_id}:{feature_id}:"
                f"{work_package_id}"
            )
        else:
            raise PublicProjectWorkContractError(
                "public_project_work_selector_object_kind_invalid"
            )
        db_path = self.generation_db_path(generation)
        with closing(
            sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
        ) as db:
            db.row_factory = sqlite3.Row
            row = db.execute(
                """SELECT * FROM documents
                   WHERE document_id=? AND project_id=? AND object_kind=?
                     AND feature_id=? AND work_package_id=?""",
                (
                    document_id,
                    project_id,
                    object_kind,
                    feature_id,
                    work_package_id,
                ),
            ).fetchone()
        if row is None:
            raise PublicProjectWorkStaleError(
                "public_project_work_selector_document_missing"
            )
        selector = validate_public_project_work_selector(
            json.loads(str(row["selector_json"])),
            expected_project_id=project_id,
        )
        read_material = json.loads(str(row["read_material_json"]))
        if str(selector["object_read_digest"]) != sha256_text(
            _canonical_json(read_material)
        ):
            raise PublicProjectWorkConflictError(
                "public_project_work_index_read_material_corrupt"
            )
        return {
            **_row_dict(row),
            "relation_priorities": json.loads(
                str(row["relation_priorities_json"])
            ),
            "roles": json.loads(str(row["roles_json"])),
            "dependencies": json.loads(str(row["dependencies_json"])),
            "compact": json.loads(str(row["compact_json"])),
            "selector": selector,
            "read_material": read_material,
        }


class PublicProjectWorkService:
    """Final central command, merge, verification and query boundary."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        scope_directory: GovernedScopeDirectory,
        project_provider: Callable[[str], ProjectRecord | None],
        generated_repository: CentralGeneratedAssetRepository,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.scope_directory = scope_directory
        self.project_provider = project_provider
        self.generated_repository = generated_repository
        self.store = PublicProjectWorkStore(self.paths)
        self.projection = PublicProjectWorkProjection(self.paths)
        self._assist_continuation_secret = _load_or_create_assist_secret(
            self.paths.team_root
            / "runtime"
            / "public-project-work"
            / "assist-continuation.key"
        )

    def context(
        self,
        principal: AuthenticatedPrincipal,
        project_id: str,
        query: str | None = None,
        limit: int | None = None,
        filters: Mapping[str, Any] | None = None,
        cursor: Mapping[str, Any] | None = None,
        selector: Mapping[str, Any] | None = None,
        operation: str = "context",
        start_line: int | None = None,
        line_count: int | None = None,
    ) -> dict[str, Any]:
        if selector is None and operation != "context":
            raise PublicProjectWorkContractError(
                "public_project_work_context_operation_requires_selector"
            )
        if selector is None and (start_line is not None or line_count is not None):
            raise PublicProjectWorkContractError(
                "public_project_work_context_read_parameters_require_selector"
            )
        if selector is None:
            if not isinstance(query, (str, type(None))):
                raise PublicProjectWorkContractError(
                    "public_project_work_context_query_string_required"
                )
            if limit is not None and (
                isinstance(limit, bool)
                or not isinstance(limit, int)
                or not 1 <= limit <= 50
            ):
                raise PublicProjectWorkContractError(
                    "public_project_work_context_limit_range_invalid"
                )
            query_cursor = (
                validate_public_project_work_query_cursor(cursor)
                if cursor is not None
                else None
            )
        else:
            query_cursor = None
            if cursor is not None:
                raise PublicProjectWorkContractError(
                    "public_project_work_exact_read_cursor_forbidden"
                )
        query_filters = validate_public_project_work_filters(filters)
        if selector is not None and filters is not None:
            raise PublicProjectWorkContractError(
                "public_project_work_exact_read_filters_forbidden"
            )
        project, scope = self._authorize_project(
            principal,
            project_id,
            action="read_project_work",
        )
        self._ensure_project_state(project, scope)
        if selector is not None:
            selected = validate_public_project_work_selector(
                selector, expected_project_id=project_id
            )
            selected_query, selected_start_line, selected_line_count = (
                _validate_selected_context_options(
                    selected,
                    operation=operation,
                    query=query,
                    limit=limit,
                    start_line=start_line,
                    line_count=line_count,
                )
            )
            return self._read_selected_context(
                principal,
                project,
                scope,
                selected,
                operation=operation,
                query=selected_query,
                start_line=selected_start_line,
                line_count=selected_line_count,
            )
        state = self.store.current_project_state(project_id)
        if state is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_project_state_missing"
            )
        if int(state["query_view_generation"]) < int(state["source_generation"]):
            try:
                self._process_projection_once()
            except Exception:
                pass
            state = self.store.current_project_state(project_id) or state
        self._ensure_projection_index_current(
            int(state["query_view_generation"])
        )
        self._reconcile_projection_files_best_effort()
        selected_limit = 20 if limit is None else int(limit)
        context_query = "" if query is None else query
        if query_cursor is not None and int(
            query_cursor["page_size"]
        ) != selected_limit:
            raise PublicProjectWorkContractError(
                "public_project_work_query_cursor_page_size_mismatch"
            )
        query_digest = _public_project_work_query_digest(
            project_id=project_id,
            principal=principal,
            scope=scope,
            query=context_query,
            filters=query_filters,
        )
        page_offset = 0
        with self.store.transaction() as db:
            locked_state = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            if locked_state is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_project_state_missing"
                )
            state = _row_dict(locked_state)
            catalog = json.loads(str(state["catalog_json"]))
            generation = int(state["query_view_generation"])
            if query_cursor is not None:
                if (
                    int(query_cursor["query_view_generation"]) != generation
                    or str(query_cursor["query_digest"]) != query_digest
                ):
                    raise PublicProjectWorkStaleError(
                        "public_project_work_query_cursor_stale"
                    )
                expected_cursor_seal = _public_project_work_query_cursor_seal(
                    self._assist_continuation_secret,
                    query_digest=query_digest,
                    query_view_generation=generation,
                    next_offset=int(query_cursor["next_offset"]),
                    page_size=selected_limit,
                )
                if not hmac.compare_digest(
                    str(query_cursor["seal"]), expected_cursor_seal
                ):
                    raise PublicProjectWorkContractError(
                        "public_project_work_query_cursor_seal_invalid"
                    )
                page_offset = int(query_cursor["next_offset"])
            projection_pending = int(state["query_view_generation"]) < int(
                state["source_generation"]
            )
            projection_filters = dict(query_filters)
            if (
                projection_pending
                and projection_filters.get("freshness") == "fresh"
            ):
                recalled = _empty_public_project_work_query_result(
                    generation=generation,
                    offset=page_offset,
                )
            else:
                if (
                    projection_pending
                    and projection_filters.get("freshness")
                    == "pending_merge"
                ):
                    projection_filters.pop("freshness")
                recalled = self.projection.query(
                    generation=generation,
                    project_id=project_id,
                    principal_user_id=principal.user_id,
                    principal_is_maintainer=self._is_maintainer(
                        principal, project
                    ),
                    query=context_query,
                    filters=projection_filters,
                    limit=selected_limit,
                    offset=page_offset,
                    default_visible_only=(
                        not context_query.strip() and not query_filters
                    ),
                )
        page = dict(recalled.get("page", {}))
        next_cursor: dict[str, Any] | None = None
        if bool(page.get("has_more", False)):
            next_offset = int(page_offset + len(recalled.get("items", [])))
            next_cursor = {
                "schema": PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA,
                "query_digest": query_digest,
                "query_view_generation": generation,
                "next_offset": next_offset,
                "page_size": selected_limit,
                "seal": _public_project_work_query_cursor_seal(
                    self._assist_continuation_secret,
                    query_digest=query_digest,
                    query_view_generation=generation,
                    next_offset=next_offset,
                    page_size=selected_limit,
                ),
            }
            next_cursor = validate_public_project_work_query_cursor(next_cursor)
        page.update(
            {
                "limit": selected_limit,
                "query_view_generation": generation,
                "next_cursor": next_cursor,
            }
        )
        items: list[dict[str, Any]] = []
        work_packages_by_id = {
            str(work_package["work_package_id"]): dict(work_package)
            for work_package in catalog.get("work_packages", [])
        }

        def work_package_reference(work_package_id: Any) -> dict[str, str]:
            selected_id = str(work_package_id)
            selected_package = work_packages_by_id.get(selected_id, {})
            return {
                "work_package_id": selected_id,
                "title": str(selected_package.get("title", "")),
            }

        for item in recalled["items"]:
            try:
                exact = self._selector_for_document(
                    project_id,
                    scope,
                    generation,
                    item,
                )
            except PublicProjectWorkStaleError:
                continue
            object_kind = str(item["object_kind"])
            read_material = dict(item["read_material"])
            current_roles = set(
                read_material.get("roles_by_user", {}).get(
                    principal.user_id, []
                )
            )
            if self._is_maintainer(principal, project):
                current_roles.add("maintainer")
            submission_control = (
                _submission_control_for_selector(
                    selector=exact,
                    verification_revision=int(
                        read_material["verification_revision"]
                    ),
                )
                if object_kind != "catalog"
                else {}
            )
            compact = _json_clone(dict(item["compact"]))
            if object_kind == "work_package":
                delivery_state = compact.get("delivery_state", {})
                if not isinstance(delivery_state, Mapping):
                    delivery_state = {}
                delivery_state = dict(delivery_state)
                declared_dependency_ids = [
                    str(value) for value in item.get("dependencies", [])
                ]
                blocking_dependency_ids = [
                    str(value)
                    for value in delivery_state.get(
                        "blocking_dependency_ids", []
                    )
                ]
                delivery_state.update(
                    {
                        "has_progress_observation": str(
                            delivery_state.get(
                                "implementation_status", "not_started"
                            )
                        )
                        != "not_started",
                        "has_reported_blocker": bool(
                            str(compact.get("current_blocker", "")).strip()
                        ),
                        "declared_dependencies": [
                            work_package_reference(value)
                            for value in declared_dependency_ids
                        ],
                        "blocking_dependencies": [
                            work_package_reference(value)
                            for value in blocking_dependency_ids
                        ],
                    }
                )
                compact["delivery_state"] = delivery_state
            elif object_kind == "feature":
                progress = read_material.get("progress", {})
                if not isinstance(progress, Mapping):
                    progress = {}
                delivery_summary = compact.get("delivery_summary", {})
                if not isinstance(delivery_summary, Mapping):
                    delivery_summary = {}
                delivery_summary = dict(delivery_summary)
                for source_field, target_field in (
                    (
                        "implementation_reported_complete_work_package_ids",
                        "implementation_reported_complete_items",
                    ),
                    (
                        "verification_pending_after_completion_claim_work_package_ids",
                        "verification_pending_after_completion_claim_items",
                    ),
                    (
                        "reported_blocker_work_package_ids",
                        "reported_blocker_items",
                    ),
                    (
                        "dependency_blocker_work_package_ids",
                        "waiting_on_dependency_items",
                    ),
                ):
                    delivery_summary[target_field] = [
                        work_package_reference(value)
                        for value in progress.get(source_field, [])
                    ]
                compact["delivery_summary"] = delivery_summary
            items.append(
                {
                    "object_kind": object_kind,
                    "workstream_id": item["workstream_id"],
                    "milestone_id": item["milestone_id"],
                    "feature_id": item["feature_id"],
                    "work_package_id": item["work_package_id"],
                    "owner_user_id": item["owner_user_id"],
                    "roles": sorted(current_roles),
                    "dependencies": list(item["dependencies"]),
                    "status": item["status"],
                    "business_lifecycle": item["lifecycle"],
                    "freshness": (
                        "pending_merge"
                        if projection_pending
                        else item["freshness"]
                    ),
                    "updated_at": item["updated_at"],
                    "compact": compact,
                    "exact_selector": exact,
                    **submission_control,
                }
            )
        pending_proposals = self._visible_pending_proposals(
            principal, project
        )
        pending_clarifications = self._visible_pending_clarifications(
            principal, project
        )
        assistant_guidance = _context_assistant_guidance(
            pending_clarifications
        )
        _, post_scope = self._authorize_project(
            principal,
            project_id,
            action="read_project_work",
            expected_scope_ref=scope.scope_ref,
            expected_acl_version=int(scope.acl_version),
            expected_lifecycle_epoch=int(scope.lifecycle_epoch),
        )
        if self._scope_read_fingerprint(
            scope
        ) != self._scope_read_fingerprint(post_scope):
            raise PublicProjectWorkStaleError(
                "public_project_work_context_scope_changed"
            )
        project_role = self._project_role(principal, project)
        is_member = (
            principal.user_id in set(project.member_user_ids)
            or project_role == "maintainer"
        )
        principal_capabilities = {
            "current_roles": [project_role],
            "can_read": True,
            "can_manage_catalog": project_role == "maintainer",
            "can_contribute": is_member,
            "can_verify": is_member,
            "can_manage_own_participation": True,
        }
        allowed_next_actions = ["query_project_work"]
        if items:
            allowed_next_actions.append("read_exact_work_item")
        if principal_capabilities["can_manage_catalog"]:
            allowed_next_actions.append("apply_catalog_transaction")
        if principal_capabilities["can_contribute"]:
            allowed_next_actions.append("submit_contribution")
        if principal_capabilities["can_verify"]:
            allowed_next_actions.append("submit_verification")
        allowed_next_actions.append("preview_participation_change")
        return {
            "status": (
                "partial" if projection_pending else "ok"
            ),
            "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
            "project": {
                "project_id": project.project_id,
                "display_name": project.display_name,
                "role": project_role,
                "governed_scope_ref": scope.scope_ref,
                "acl_version": scope.acl_version,
                "lifecycle_epoch": scope.lifecycle_epoch,
            },
            "catalog_revision": int(catalog["catalog_revision"]),
            "applied_filters": query_filters,
            "source_generation": int(state["source_generation"]),
            "query_view_generation": generation,
            "query_summary": {
                **dict(recalled.get("query_summary", {})),
                "complete_for_query_view_generation": True,
                "source_projection_pending": projection_pending,
                "observation_coverage": {
                    "covers": "central_accepted_route4_facts",
                    "observed_through": str(
                        recalled.get("query_summary", {}).get(
                            "latest_matched_work_update_at", ""
                        )
                    ),
                    "current_active_windows_fully_observed": "unknown",
                    "limitations": [
                        "current_or_active_window_facts_not_yet_submitted_are_not_visible"
                    ],
                },
            },
            "page": page,
            "relevant_work_items": items,
            "pending_catalog_proposals": pending_proposals,
            "pending_clarifications": pending_clarifications,
            "participation": self._participation_status(
                principal.user_id, project_id
            ),
            "principal_capabilities": principal_capabilities,
            "catalog_command_defaults": {
                "stage_profiles": ["standard_delivery", "custom"],
                "default_stage_profile_id": "standard_delivery",
                "feature_verification_profiles": [
                    "derived_required_work_packages",
                    "additional_required_checks",
                ],
                "default_feature_verification_profile_id": (
                    "derived_required_work_packages"
                ),
                "work_package_verification_profiles": [
                    "",
                    "implementation_test_acceptance",
                    "custom",
                ],
                "default_work_package_verification_profile_id": (
                    "implementation_test_acceptance"
                ),
                "catalog_business_lifecycles": [
                    "planned",
                    "active",
                    "paused",
                    "cancelled",
                    "superseded",
                    "archived",
                ],
            },
            "command_limits": {
                "max_catalog_changes": 100,
                "max_array_items": 100,
                "max_payload_bytes": 256_000,
            },
            "allowed_next_actions": allowed_next_actions,
            "status_semantics": {
                "formal_done_requires_current_verification_and_dependencies": True,
                "implementation_reported_complete_is_not_formal_done": True,
                "missing_verification_does_not_mean_not_implemented": True,
                "dependency_blocked_does_not_mean_not_implemented": True,
                "catalog_stage_is_not_observed_execution_stage": True,
                "reported_blocker_is_distinct_from_waiting_on_dependency": True,
                "no_progress_observed_is_not_proof_of_no_implementation": True,
                "answer_order": [
                    "implementation_progress",
                    "remaining_verification_or_blockers",
                    "formal_completion",
                ],
                "must_not_infer": (
                    "Do not infer that implementation has not started from "
                    "formal done=0, verification=missing, dependency blocked, "
                    "or a Catalog planning stage."
                ),
            },
            **assistant_guidance,
        }

    def query_assist_delta(
        self,
        principal: AuthenticatedPrincipal,
        project_id: str,
        *,
        query: str,
        max_total_items: int,
        result_extent: str,
        focus: Mapping[str, Any],
        known_work_view_token: Mapping[str, Any] | None,
        page_size: int = 3,
        continuation: Mapping[str, Any] | None = None,
        analysis_kind: str = "none",
        baseline_mode: str,
    ) -> dict[str, Any]:
        """Return the role-visible Work delta used by the Assist runtime.

        This is an internal Application Query, not a seventh Progress product
        command.  A matching token is fenced against the current authority and
        immutable projection generations before any projection documents are
        materialized.  When a generation advanced, the visible focus is
        materialized centrally so an unchanged digest can still refresh the
        token without sending compact items back to the Sidecar.
        """

        validate_public_project_work_project_id(project_id)
        if not isinstance(query, str):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_query_string_required"
            )
        try:
            encoded_query = query.encode("utf-8")
        except UnicodeEncodeError as exc:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_query_utf8_invalid"
            ) from exc
        if len(encoded_query) > 8_000:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_query_too_large"
            )
        if (
            isinstance(max_total_items, bool)
            or not isinstance(max_total_items, int)
            or not 1 <= max_total_items <= PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS
            or (result_extent == "bounded" and max_total_items > 16)
        ):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_max_total_items_range_invalid"
            )
        if result_extent not in PUBLIC_WORK_RESULT_EXTENTS:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_result_extent_invalid"
            )
        if (
            isinstance(page_size, bool)
            or not isinstance(page_size, int)
            or not 1 <= page_size <= 3
        ):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_page_size_range_invalid"
            )
        if analysis_kind not in PUBLIC_WORK_ANALYSIS_KINDS:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_analysis_kind_invalid"
            )
        if baseline_mode not in {"establish", "recheck"}:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_baseline_mode_invalid"
            )
        if analysis_kind == "priority_entry" and result_extent != "bounded":
            raise PublicProjectWorkContractError(
                "assist_public_project_work_priority_entry_extent_invalid"
            )
        normalized_focus = _validate_assist_work_focus(focus)
        if result_extent == "exhaustive" and any(normalized_focus.values()):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_exhaustive_focus_forbidden"
            )
        if analysis_kind == "priority_entry" and any(
            normalized_focus.values()
        ):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_priority_entry_focus_forbidden"
            )
        known = _validate_assist_work_view_token(known_work_view_token)
        normalized_continuation = _validate_assist_work_continuation(
            continuation
        )
        if baseline_mode == "establish" and (
            known is not None or normalized_continuation is not None
        ):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_establish_state_invalid"
            )
        if baseline_mode == "recheck" and known is None:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_recheck_token_required"
            )
        if normalized_continuation is not None:
            if known is None:
                raise PublicProjectWorkContractError(
                    "assist_public_project_work_delta_continuation_token_required"
                )
            if int(normalized_continuation["page_size"]) != page_size:
                raise PublicProjectWorkContractError(
                    "assist_public_project_work_delta_continuation_page_size_mismatch"
                )
            if (
                int(normalized_continuation["max_total_items"])
                != max_total_items
                or str(normalized_continuation["result_extent"])
                != result_extent
            ):
                raise PublicProjectWorkContractError(
                    "assist_public_project_work_delta_continuation_extent_mismatch"
                )
            expected_seal = _assist_continuation_seal(
                self._assist_continuation_secret,
                token=known,
                snapshot_digest=str(
                    normalized_continuation["snapshot_digest"]
                ),
                next_offset=int(normalized_continuation["next_offset"]),
                consumed_prefix_digest=str(
                    normalized_continuation["consumed_prefix_digest"]
                ),
                page_size=page_size,
                total_items=int(normalized_continuation["total_items"]),
                max_total_items=max_total_items,
                result_extent=result_extent,
            )
            if not hmac.compare_digest(
                str(normalized_continuation["seal"]), expected_seal
            ):
                raise PublicProjectWorkContractError(
                    "assist_public_project_work_delta_continuation_seal_invalid"
                )

        project, scope = self._authorize_project(
            principal,
            project_id,
            action="read_project_work",
        )
        self._ensure_project_state(project, scope)
        state = self.store.current_project_state(project_id)
        if state is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_project_state_missing"
            )
        if int(state["query_view_generation"]) < int(state["source_generation"]):
            try:
                self._process_projection_once()
            except Exception:
                pass
            state = self.store.current_project_state(project_id) or state
        self._reconcile_projection_files_best_effort()

        base_token = self._assist_work_view_token_base(
            principal=principal,
            project=project,
            scope=scope,
            state=state,
            query=query,
            max_total_items=max_total_items,
            result_extent=result_extent,
            focus=normalized_focus,
            analysis_kind=analysis_kind,
        )
        if baseline_mode == "recheck" and known is not None:
            admissible_scope_digests = {
                str(base_token["focus_digest"]),
                public_work_focus_digest(
                    query=query,
                    max_total_items=max_total_items,
                    result_extent=result_extent,
                    focus=normalized_focus,
                    coverage_complete=False,
                    analysis_kind=analysis_kind,
                ),
            }
            if str(known["focus_digest"]) not in admissible_scope_digests:
                raise PublicProjectWorkContractError(
                    "assist_public_project_work_delta_recheck_scope_mismatch"
                )
        if known is not None and _assist_work_view_base_matches(known, base_token):
            # Recheck both the authority fence and mutable project generations
            # after computing the candidate token.  The projection generation
            # is immutable, so an equal base makes the known visible digest the
            # current digest without querying or serializing any Work item.
            post_project, post_scope = self._authorize_project(
                principal,
                project_id,
                action="read_project_work",
                expected_scope_ref=scope.scope_ref,
                expected_acl_version=int(scope.acl_version),
                expected_lifecycle_epoch=int(scope.lifecycle_epoch),
            )
            post_state = self.store.current_project_state(project_id)
            if post_state is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_project_state_missing"
                )
            post_base = self._assist_work_view_token_base(
                principal=principal,
                project=post_project,
                scope=post_scope,
                state=post_state,
                query=query,
                max_total_items=max_total_items,
                result_extent=result_extent,
                focus=normalized_focus,
                analysis_kind=analysis_kind,
            )
            if (
                post_base == base_token
                and not any(normalized_focus.values())
                and normalized_continuation is None
            ):
                current_token = {
                    **post_base,
                    "visible_object_digest": str(known["visible_object_digest"]),
                }
                return self._assist_delta_response(
                    status="not_modified",
                    token=current_token,
                    principal=principal,
                    project=post_project,
                    scope=post_scope,
                    relevant_items=(),
                    focus_closure={
                        "workstream_ids": [],
                        "work_package_ids": [],
                        "feature_ids": [],
                        "dependency_work_package_ids": [],
                    },
                    coverage={
                        "complete": True,
                        "reasons": [],
                        "page_offset": 0,
                        "total_items": 0,
                        "consumed_prefix_digest": "",
                        "next_continuation": None,
                        "continuation_reset": False,
                    },
                    query_closure={},
                )

        if result_extent == "exhaustive":
            continuation_reset = bool(
                normalized_continuation is not None
                and (known is None or not _assist_work_view_base_matches(known, base_token))
            )
            requested_offset = (
                0
                if continuation_reset or normalized_continuation is None
                else int(normalized_continuation["next_offset"])
            )

            def read_exhaustive_page(offset: int) -> dict[str, Any]:
                source_cursor: dict[str, Any] | None = None
                if offset:
                    query_digest = _public_project_work_query_digest(
                        project_id=project_id,
                        principal=principal,
                        scope=scope,
                        query=query,
                        filters={},
                    )
                    generation = int(state["query_view_generation"])
                    source_cursor = {
                        "schema": PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA,
                        "query_digest": query_digest,
                        "query_view_generation": generation,
                        "next_offset": offset,
                        "page_size": page_size,
                        "seal": _public_project_work_query_cursor_seal(
                            self._assist_continuation_secret,
                            query_digest=query_digest,
                            query_view_generation=generation,
                            next_offset=offset,
                            page_size=page_size,
                        ),
                    }
                return self.context(
                    principal,
                    project_id,
                    query=query,
                    limit=page_size,
                    cursor=source_cursor,
                )

            context = read_exhaustive_page(requested_offset)
            page = context.get("page", {})
            if not isinstance(page, Mapping):
                raise PublicProjectWorkConflictError(
                    "assist_public_project_work_exhaustive_page_missing"
                )
            matched_total = int(page.get("matched_total", 0))
            coverage_complete = bool(
                matched_total <= max_total_items
            )
            coverage_reasons = (
                ["exhaustive_result_limit_exceeded"]
                if matched_total > max_total_items
                else []
            )
            relevant_items = [
                dict(item)
                for item in context.get("relevant_work_items", [])
                if isinstance(item, Mapping)
            ]
            if not coverage_complete:
                relevant_items = []
                requested_offset = 0
            current_token = self._assist_work_view_token_from_context(
                principal=principal,
                context=context,
                query=query,
                max_total_items=max_total_items,
                result_extent=result_extent,
                focus=normalized_focus,
                visible_items=relevant_items,
                coverage_complete=coverage_complete,
                analysis_kind=analysis_kind,
                query_closure={},
            )
            if (
                normalized_continuation is not None
                and not continuation_reset
                and (
                    known != current_token
                    or str(normalized_continuation["snapshot_digest"])
                    != str(current_token["visible_object_digest"])
                    or int(normalized_continuation["total_items"])
                    != matched_total
                )
            ):
                continuation_reset = True
                requested_offset = 0
                context = read_exhaustive_page(0)
                page = dict(context.get("page", {}))
                matched_total = int(page.get("matched_total", 0))
                relevant_items = [
                    dict(item)
                    for item in context.get("relevant_work_items", [])
                    if isinstance(item, Mapping)
                ]
                coverage_complete = matched_total <= max_total_items
                coverage_reasons = (
                    ["exhaustive_result_limit_exceeded"]
                    if not coverage_complete
                    else []
                )
                if not coverage_complete:
                    relevant_items = []
                current_token = self._assist_work_view_token_from_context(
                    principal=principal,
                    context=context,
                    query=query,
                    max_total_items=max_total_items,
                    result_extent=result_extent,
                    focus=normalized_focus,
                    visible_items=relevant_items,
                    coverage_complete=coverage_complete,
                    analysis_kind=analysis_kind,
                    query_closure={},
                )
            page_offset = requested_offset if coverage_complete else 0
            page_end = page_offset + len(relevant_items)
            prior_prefix = (
                str(normalized_continuation["consumed_prefix_digest"])
                if normalized_continuation is not None
                and not continuation_reset
                else PUBLIC_WORK_EMPTY_PREFIX_DIGEST
            )
            consumed_prefix = (
                public_work_consumed_prefix_digest(
                    prior_prefix, page_offset, relevant_items
                )
                if relevant_items
                else prior_prefix
            )
            next_continuation: dict[str, Any] | None = None
            if coverage_complete and page_end < matched_total:
                next_continuation = {
                    "schema": PUBLIC_WORK_CONTINUATION_SCHEMA,
                    "snapshot_digest": str(current_token["visible_object_digest"]),
                    "next_offset": page_end,
                    "consumed_prefix_digest": consumed_prefix,
                    "page_size": page_size,
                    "total_items": matched_total,
                    "max_total_items": max_total_items,
                    "result_extent": result_extent,
                    "seal": _assist_continuation_seal(
                        self._assist_continuation_secret,
                        token=current_token,
                        snapshot_digest=str(current_token["visible_object_digest"]),
                        next_offset=page_end,
                        consumed_prefix_digest=consumed_prefix,
                        page_size=page_size,
                        total_items=matched_total,
                        max_total_items=max_total_items,
                        result_extent=result_extent,
                    ),
                }
            response_context = dict(context)
            response_context.pop("relevant_work_items", None)
            return self._assist_delta_response(
                status="changed",
                token=current_token,
                principal=principal,
                project=project,
                scope=scope,
                relevant_items=(relevant_items if coverage_complete else ()),
                focus_closure={
                    "workstream_ids": [],
                    "work_package_ids": [],
                    "feature_ids": [],
                    "dependency_work_package_ids": [],
                },
                coverage={
                    "complete": coverage_complete,
                    "reasons": coverage_reasons,
                    "page_offset": page_offset,
                    "total_items": matched_total,
                    "consumed_prefix_digest": (
                        consumed_prefix if coverage_complete else ""
                    ),
                    "next_continuation": next_continuation,
                    "continuation_reset": continuation_reset,
                },
                context=response_context,
                query_closure={},
            )

        query_closure: dict[str, Any] = {}
        if analysis_kind == "priority_entry":
            (
                context,
                relevant_items,
                focus_closure,
                coverage,
                query_closure,
            ) = self._assist_priority_entry_query_closure(
                principal=principal,
                project_id=project_id,
                page_size=page_size,
            )
        else:
            context, relevant_items, focus_closure, coverage = (
                self._assist_materialize_focus(
                    principal=principal,
                    project_id=project_id,
                    query=query,
                    limit=max_total_items,
                    focus=normalized_focus,
                )
            )
            if (
                result_extent == "bounded"
                and len(relevant_items) > max_total_items
            ):
                relevant_items = []
                coverage = {
                    "complete": False,
                    "reasons": ["bounded_result_limit_exceeded"],
                }
        context_project = context.get("project", {})
        if not isinstance(context_project, Mapping):
            raise PublicProjectWorkConflictError(
                "assist_public_project_work_delta_project_missing"
            )
        # context() performs its own post-read authorization fence.  Rebuild
        # the token from that exact returned view rather than the earlier fast
        # snapshot, which may legitimately have advanced while materializing.
        current_token = self._assist_work_view_token_from_context(
            principal=principal,
            context=context,
            query=query,
            max_total_items=max_total_items,
            result_extent=result_extent,
            focus=normalized_focus,
            visible_items=relevant_items,
            coverage_complete=bool(coverage["complete"]),
            analysis_kind=analysis_kind,
            query_closure=query_closure,
        )
        page_offset = 0
        continuation_reset = False
        if normalized_continuation is not None:
            requested_offset = int(normalized_continuation["next_offset"])
            continuation_valid = (
                known is not None
                and known == current_token
                and str(normalized_continuation["snapshot_digest"])
                == str(current_token["visible_object_digest"])
                and int(normalized_continuation["total_items"])
                == len(relevant_items)
                and requested_offset <= len(relevant_items)
            )
            if continuation_valid:
                page_offset = requested_offset
            else:
                continuation_reset = True
        identity_and_focus_current = (
            known is not None
            and str(known["project_id"]) == str(current_token["project_id"])
            and str(known["principal_fingerprint"])
            == str(current_token["principal_fingerprint"])
            and int(known["scope_lifecycle_epoch"])
            == int(current_token["scope_lifecycle_epoch"])
            and int(known["acl_version"]) == int(current_token["acl_version"])
            and str(known["focus_digest"]) == str(current_token["focus_digest"])
        )
        visible_unchanged = (
            identity_and_focus_current
            and bool(coverage["complete"])
            and normalized_continuation is None
            and str(known["visible_object_digest"])
            == str(current_token["visible_object_digest"])
        )
        total_items = len(relevant_items) if bool(coverage["complete"]) else 0
        page_end = min(total_items, page_offset + page_size)
        response_items: Sequence[Mapping[str, Any]] = (
            ()
            if visible_unchanged or not bool(coverage["complete"])
            else relevant_items[page_offset:page_end]
        )
        prior_prefix_digest = (
            str(normalized_continuation["consumed_prefix_digest"])
            if normalized_continuation is not None and not continuation_reset
            else PUBLIC_WORK_EMPTY_PREFIX_DIGEST
        )
        prefix_digest = (
            public_work_consumed_prefix_digest(
                prior_prefix_digest,
                page_offset,
                response_items,
            )
            if response_items
            else prior_prefix_digest
        )
        next_continuation: dict[str, Any] | None = None
        if (
            not visible_unchanged
            and bool(coverage["complete"])
            and page_end < total_items
        ):
            next_continuation = {
                "schema": PUBLIC_WORK_CONTINUATION_SCHEMA,
                "snapshot_digest": str(current_token["visible_object_digest"]),
                "next_offset": page_end,
                "consumed_prefix_digest": prefix_digest,
                "page_size": page_size,
                "total_items": total_items,
                "max_total_items": max_total_items,
                "result_extent": result_extent,
                "seal": _assist_continuation_seal(
                    self._assist_continuation_secret,
                    token=current_token,
                    snapshot_digest=str(
                        current_token["visible_object_digest"]
                    ),
                    next_offset=page_end,
                    consumed_prefix_digest=prefix_digest,
                    page_size=page_size,
                    total_items=total_items,
                    max_total_items=max_total_items,
                    result_extent=result_extent,
                ),
            }
        response_coverage = {
            "complete": bool(coverage["complete"]),
            "reasons": list(coverage["reasons"]),
            "page_offset": page_offset,
            "total_items": total_items,
            "consumed_prefix_digest": (
                "" if visible_unchanged or not bool(coverage["complete"])
                else prefix_digest
            ),
            "next_continuation": next_continuation,
            "continuation_reset": continuation_reset,
        }
        response_context = dict(context)
        response_context.pop("relevant_work_items", None)
        response_context["status"] = str(context.get("status", "partial"))
        return self._assist_delta_response(
            status=("not_modified" if visible_unchanged else "changed"),
            token=current_token,
            principal=principal,
            project=project,
            scope=scope,
            relevant_items=response_items,
            focus_closure=focus_closure,
            coverage=response_coverage,
            context=response_context,
            query_closure=(
                {} if visible_unchanged else query_closure
            ),
        )

    def _assist_priority_entry_query_closure(
        self,
        *,
        principal: AuthenticatedPrincipal,
        project_id: str,
        page_size: int,
    ) -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        dict[str, list[str]],
        dict[str, Any],
        dict[str, Any],
    ]:
        """Prove the global priority-entry conclusion without reading all Notes.

        The Catalog and formal Work Package states are the authority for the
        dependency graph.  Exact content is still read later for the selected
        entry Work Brief; this proof only replaces Agent-side enumeration of
        every Work Package when the requested answer is a graph aggregate.
        """

        with self.store.transaction() as db:
            state_row = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            if state_row is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_project_state_missing"
                )
            state = _row_dict(state_row)
            catalog = json.loads(str(state["catalog_json"]))
            state_rows = db.execute(
                """SELECT work_package_id, status
                   FROM work_package_state
                   WHERE project_id=?""",
                (project_id,),
            ).fetchall()

        packages = [
            dict(item)
            for item in catalog.get("work_packages", [])
            if isinstance(item, Mapping)
        ]
        package_by_id = {
            str(item.get("work_package_id", "")): item
            for item in packages
            if str(item.get("work_package_id", ""))
        }
        status_by_id = {
            str(row["work_package_id"]): str(row["status"])
            for row in state_rows
        }
        missing_state_ids = sorted(
            set(package_by_id).difference(status_by_id)
        )
        formal_status_counts: dict[str, int] = {}
        for work_package_id in sorted(package_by_id):
            status = status_by_id.get(work_package_id, "missing")
            formal_status_counts[status] = (
                formal_status_counts.get(status, 0) + 1
            )

        active_package_ids = [
            work_package_id
            for work_package_id, item in sorted(package_by_id.items())
            if status_by_id.get(work_package_id) != "done"
            and str(item.get("business_lifecycle", "planned"))
            not in _TERMINAL_CATALOG_LIFECYCLES
        ]

        def declared_dependencies(work_package_id: str) -> list[str]:
            return sorted(
                {
                    str(value)
                    for value in package_by_id[work_package_id].get(
                        "dependency_work_package_ids", []
                    )
                    if str(value)
                }
            )

        def blocking_dependencies(work_package_id: str) -> list[str]:
            return [
                dependency_id
                for dependency_id in declared_dependencies(work_package_id)
                if status_by_id.get(dependency_id) != "done"
            ]

        dependency_root_ids = sorted(
            work_package_id
            for work_package_id in active_package_ids
            if not blocking_dependencies(work_package_id)
        )
        coverage_complete = not missing_state_ids
        unique_entry_id = (
            dependency_root_ids[0]
            if coverage_complete and len(dependency_root_ids) == 1
            else ""
        )
        selected_ids = [unique_entry_id] if unique_entry_id else []
        contexts: list[dict[str, Any]] = []
        relevant_items: list[dict[str, Any]] = []
        for work_package_id in selected_ids:
            current = self.context(
                principal,
                project_id,
                limit=1,
                filters={"work_package_id": work_package_id},
            )
            contexts.append(current)
            relevant_items.extend(
                dict(item)
                for item in current.get("relevant_work_items", [])
                if isinstance(item, Mapping)
                and str(item.get("work_package_id", ""))
                == work_package_id
            )
        if contexts:
            context = contexts[-1]
        else:
            context = self.context(
                principal,
                project_id,
                query="",
                limit=1,
            )
        if (
            int(context.get("catalog_revision", -1))
            != int(catalog["catalog_revision"])
            or int(context.get("query_view_generation", -1))
            != int(state["query_view_generation"])
        ):
            raise PublicProjectWorkStaleError(
                "assist_public_work_priority_entry_snapshot_changed"
            )

        compact_by_id = {
            str(item.get("work_package_id", "")): dict(
                item.get("compact", {})
            )
            for item in relevant_items
            if isinstance(item.get("compact"), Mapping)
        }
        unique_entry: dict[str, Any] = {}
        direct_successors: list[dict[str, Any]] = []
        if unique_entry_id:
            entry = package_by_id[unique_entry_id]
            entry_compact = compact_by_id.get(unique_entry_id, {})
            delivery = entry_compact.get("delivery_state", {})
            delivery = (
                dict(delivery) if isinstance(delivery, Mapping) else {}
            )
            unique_entry = {
                "work_package_id": unique_entry_id,
                "title": str(entry.get("title", "")),
                "status": status_by_id.get(unique_entry_id, "missing"),
                "goal_summary": str(entry.get("goal_and_boundary", "")),
                "declared_dependency_ids": declared_dependencies(
                    unique_entry_id
                ),
                "current_blocking_dependency_ids": blocking_dependencies(
                    unique_entry_id
                ),
                "verification_status": str(
                    delivery.get("verification_status", "missing")
                ),
            }
            for successor_id, successor in sorted(package_by_id.items()):
                declared = declared_dependencies(successor_id)
                if unique_entry_id not in declared:
                    continue
                successor_document = self.projection.read_document(
                    generation=int(state["query_view_generation"]),
                    project_id=project_id,
                    object_kind="work_package",
                    feature_id=str(successor.get("feature_id", "")),
                    work_package_id=successor_id,
                )
                successor_compact = successor_document.get("compact", {})
                successor_compact = (
                    dict(successor_compact)
                    if isinstance(successor_compact, Mapping)
                    else {}
                )
                successor_delivery = successor_compact.get(
                    "delivery_state", {}
                )
                successor_delivery = (
                    dict(successor_delivery)
                    if isinstance(successor_delivery, Mapping)
                    else {}
                )
                successor_blocked_reason_types = {
                    str(value)
                    for value in successor_delivery.get(
                        "blocked_reason_types", []
                    )
                    if str(value)
                }
                has_reported_blocker = (
                    "reported_blocker" in successor_blocked_reason_types
                )
                current_blocking = blocking_dependencies(successor_id)
                remaining = [
                    dependency_id
                    for dependency_id in current_blocking
                    if dependency_id != unique_entry_id
                ]
                successor_status = status_by_id.get(
                    successor_id, "missing"
                )
                successor_lifecycle = str(
                    successor.get("business_lifecycle", "planned")
                )
                if successor_lifecycle in _TERMINAL_CATALOG_LIFECYCLES:
                    actionability_after_entry = "terminal_lifecycle"
                elif successor_status == "done":
                    actionability_after_entry = "already_done"
                elif successor_lifecycle == "paused":
                    actionability_after_entry = "paused"
                elif remaining:
                    actionability_after_entry = "remaining_dependencies"
                elif has_reported_blocker:
                    actionability_after_entry = "reported_blocker"
                else:
                    actionability_after_entry = "actionable"
                direct_successors.append(
                    {
                        "work_package_id": successor_id,
                        "title": str(successor.get("title", "")),
                        "status": successor_status,
                        "business_lifecycle": successor_lifecycle,
                        "declared_dependency_ids": declared,
                        "current_blocking_dependency_ids": current_blocking,
                        "remaining_blocking_dependency_ids_after_entry": (
                            remaining
                        ),
                        "has_reported_blocker": has_reported_blocker,
                        "dependency_gate_cleared_after_entry": not remaining,
                        "becomes_actionable_after_entry": (
                            actionability_after_entry == "actionable"
                        ),
                        "actionability_after_entry": (
                            actionability_after_entry
                        ),
                    }
                )

        reasons: list[str] = []
        if missing_state_ids:
            reasons.append("work_package_state_missing")
        if coverage_complete and len(dependency_root_ids) != 1:
            reasons.append("dependency_root_not_unique")
        proof: dict[str, Any] = {
            "schema": PUBLIC_WORK_QUERY_CLOSURE_SCHEMA,
            "analysis_kind": "priority_entry",
            "coverage_complete": coverage_complete,
            "answer_ready": bool(unique_entry),
            "catalog_revision": int(catalog["catalog_revision"]),
            "query_view_generation": int(state["query_view_generation"]),
            "total_work_packages": len(packages),
            "unfinished_work_packages": len(active_package_ids),
            "formal_status_counts": dict(
                sorted(formal_status_counts.items())
            ),
            "dependency_root_count": len(dependency_root_ids),
            "dependency_root_ids": dependency_root_ids,
            "unique_entry": unique_entry,
            "direct_successors": direct_successors,
            "must_not_claim": [
                "answer_ready 只证明当前只读优先级问题已闭合",
                "不能据此声称任一 Work Package 已实现或完成验证",
                "dependency_gate_cleared_after_entry 只表示该依赖门会解除，不代表后继工作可立即推进",
            ],
            "reasons": reasons,
        }
        proof["proof_digest"] = sha256_text(_canonical_json(proof))
        return (
            context,
            relevant_items[:page_size],
            {
                "workstream_ids": [],
                "work_package_ids": [],
                "feature_ids": [],
                "dependency_work_package_ids": [],
            },
            {
                "complete": coverage_complete,
                "reasons": (
                    []
                    if coverage_complete
                    else ["priority_entry_state_missing"]
                ),
            },
            proof,
        )

    def _assist_work_view_token_base(
        self,
        *,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        scope: GovernedScopeRecord,
        state: Mapping[str, Any],
        query: str,
        max_total_items: int,
        result_extent: str,
        focus: Mapping[str, tuple[str, ...]],
        analysis_kind: str,
    ) -> dict[str, Any]:
        catalog = json.loads(str(state["catalog_json"]))
        return {
            "schema": WORK_VIEW_TOKEN_SCHEMA,
            "project_id": project.project_id,
            "principal_fingerprint": _assist_principal_fingerprint(
                principal,
                project_role=self._project_role(principal, project),
            ),
            "scope_lifecycle_epoch": int(scope.lifecycle_epoch),
            "acl_version": int(scope.acl_version),
            "catalog_revision": int(catalog["catalog_revision"]),
            "source_generation": int(state["source_generation"]),
            "query_view_generation": int(state["query_view_generation"]),
            "focus_digest": public_work_focus_digest(
                query=query,
                max_total_items=max_total_items,
                result_extent=result_extent,
                focus=focus,
                analysis_kind=analysis_kind,
            ),
        }

    def _assist_work_view_token_from_context(
        self,
        *,
        principal: AuthenticatedPrincipal,
        context: Mapping[str, Any],
        query: str,
        max_total_items: int,
        result_extent: str,
        focus: Mapping[str, tuple[str, ...]],
        visible_items: Sequence[Mapping[str, Any]],
        coverage_complete: bool,
        analysis_kind: str,
        query_closure: Mapping[str, Any],
    ) -> dict[str, Any]:
        project = context.get("project", {})
        if not isinstance(project, Mapping):
            raise PublicProjectWorkConflictError(
                "assist_public_project_work_delta_project_missing"
            )
        return {
            "schema": WORK_VIEW_TOKEN_SCHEMA,
            "project_id": str(project["project_id"]),
            "principal_fingerprint": _assist_principal_fingerprint(
                principal,
                project_role=str(project.get("role", "reader")),
            ),
            "scope_lifecycle_epoch": int(project["lifecycle_epoch"]),
            "acl_version": int(project["acl_version"]),
            "catalog_revision": int(context["catalog_revision"]),
            "source_generation": int(context["source_generation"]),
            "query_view_generation": int(context["query_view_generation"]),
            "focus_digest": public_work_focus_digest(
                query=query,
                max_total_items=max_total_items,
                result_extent=result_extent,
                focus=focus,
                coverage_complete=coverage_complete,
                analysis_kind=analysis_kind,
            ),
            "visible_object_digest": sha256_text(
                _canonical_json(
                    (
                        {
                            "schema": "public_work_exhaustive_snapshot.v1",
                            "project_id": str(project["project_id"]),
                            "principal_fingerprint": _assist_principal_fingerprint(
                                principal,
                                project_role=str(project.get("role", "reader")),
                            ),
                            "scope_lifecycle_epoch": int(project["lifecycle_epoch"]),
                            "acl_version": int(project["acl_version"]),
                            "catalog_revision": int(context["catalog_revision"]),
                            "source_generation": int(context["source_generation"]),
                            "query_view_generation": int(context["query_view_generation"]),
                            "focus_digest": public_work_focus_digest(
                                query=query,
                                max_total_items=max_total_items,
                                result_extent=result_extent,
                                focus=focus,
                                coverage_complete=coverage_complete,
                                analysis_kind=analysis_kind,
                            ),
                            "query_summary": dict(
                                context.get("query_summary", {})
                                if isinstance(context.get("query_summary"), Mapping)
                                else {}
                            ),
                            "matched_total": int(
                                dict(context.get("page", {})).get("matched_total", 0)
                                if isinstance(context.get("page"), Mapping)
                                else 0
                            ),
                        }
                        if result_extent == "exhaustive"
                        else {
                            "items": [dict(item) for item in visible_items],
                            "query_closure": dict(query_closure),
                        }
                    )
                )
            ),
        }

    def _assist_materialize_focus(
        self,
        *,
        principal: AuthenticatedPrincipal,
        project_id: str,
        query: str,
        limit: int,
        focus: Mapping[str, tuple[str, ...]],
    ) -> tuple[
        dict[str, Any],
        list[dict[str, Any]],
        dict[str, list[str]],
        dict[str, Any],
    ]:
        coverage_reasons: set[str] = set()
        if not any(focus.values()):
            context = self.context(
                principal,
                project_id,
                query=query,
                limit=limit,
            )
            candidates = [
                dict(item)
                for item in context.get("relevant_work_items", [])
                if isinstance(item, Mapping)
            ]
            return (
                context,
                candidates,
                {
                    "workstream_ids": [],
                    "work_package_ids": [],
                    "feature_ids": [],
                    "dependency_work_package_ids": [],
                },
                {
                    "complete": not coverage_reasons,
                    "reasons": sorted(coverage_reasons),
                },
            )

        contexts: list[dict[str, Any]] = []
        direct_workstreams: list[dict[str, Any]] = []
        direct_features: list[dict[str, Any]] = []
        direct_work_packages: list[dict[str, Any]] = []
        expanded_features: list[dict[str, Any]] = []
        expanded_work_packages: list[dict[str, Any]] = []
        parent_workstreams: list[dict[str, Any]] = []
        dependency_work_packages: list[dict[str, Any]] = []
        resolved_workstream_ids: list[str] = []
        def matching_items(
            source: Mapping[str, Any],
            *,
            object_kind: str,
            workstream_id: str = "",
            feature_id: str = "",
            work_package_id: str = "",
        ) -> list[dict[str, Any]]:
            result: list[dict[str, Any]] = []
            for raw in source.get("relevant_work_items", []):
                if not isinstance(raw, Mapping):
                    continue
                item = dict(raw)
                if str(item.get("object_kind", "")) != object_kind:
                    continue
                if workstream_id and str(item.get("workstream_id", "")) != workstream_id:
                    continue
                if feature_id and str(item.get("feature_id", "")) != feature_id:
                    continue
                if work_package_id and str(item.get("work_package_id", "")) != work_package_id:
                    continue
                result.append(item)
            return result

        def append_unique(
            target: list[dict[str, Any]],
            values: Sequence[Mapping[str, Any]],
        ) -> None:
            target_keys = {
                (
                    str(existing.get("object_kind", "")),
                    str(
                        existing.get("workstream_id", "")
                        if str(existing.get("object_kind", "")) == "workstream"
                        else existing.get("feature_id", "")
                    ),
                    str(existing.get("work_package_id", "")),
                )
                for existing in target
            }
            for raw in values:
                item = dict(raw)
                key = (
                    str(item.get("object_kind", "")),
                    str(
                        item.get("workstream_id", "")
                        if str(item.get("object_kind", "")) == "workstream"
                        else item.get("feature_id", "")
                    ),
                    str(item.get("work_package_id", "")),
                )
                if key in target_keys:
                    continue
                target_keys.add(key)
                target.append(item)

        for workstream_id in focus["workstream_ids"]:
            current = self.context(
                principal,
                project_id,
                limit=50,
                filters={"workstream_id": workstream_id},
            )
            contexts.append(current)
            if len(current.get("relevant_work_items", [])) >= 50:
                coverage_reasons.add("focus_expansion_limit")
            if any(
                isinstance(item, Mapping)
                and str(item.get("workstream_id", "")) == workstream_id
                for item in current.get("relevant_work_items", [])
            ):
                resolved_workstream_ids.append(workstream_id)
            append_unique(
                direct_workstreams,
                matching_items(
                    current,
                    object_kind="workstream",
                    workstream_id=workstream_id,
                ),
            )
            append_unique(
                expanded_features,
                matching_items(
                    current,
                    object_kind="feature",
                    workstream_id=workstream_id,
                ),
            )
            append_unique(
                expanded_work_packages,
                matching_items(
                    current,
                    object_kind="work_package",
                    workstream_id=workstream_id,
                ),
            )

        for feature_id in focus["feature_ids"]:
            current = self.context(
                principal,
                project_id,
                limit=50,
                filters={"feature_id": feature_id},
            )
            contexts.append(current)
            if len(current.get("relevant_work_items", [])) >= 50:
                coverage_reasons.add("focus_expansion_limit")
            feature_values = matching_items(
                current,
                object_kind="feature",
                feature_id=feature_id,
            )
            append_unique(direct_features, feature_values)
            append_unique(
                expanded_work_packages,
                matching_items(
                    current,
                    object_kind="work_package",
                    feature_id=feature_id,
                ),
            )
            for feature in feature_values:
                parent_id = str(feature.get("workstream_id", ""))
                if not parent_id:
                    continue
                resolved_workstream_ids.append(parent_id)
                parent = self.context(
                    principal,
                    project_id,
                    limit=1,
                    filters={"workstream_id": parent_id},
                )
                contexts.append(parent)
                append_unique(
                    parent_workstreams,
                    matching_items(
                        parent,
                        object_kind="workstream",
                        workstream_id=parent_id,
                    ),
                )

        for work_package_id in focus["work_package_ids"]:
            current = self.context(
                principal,
                project_id,
                limit=1,
                filters={"work_package_id": work_package_id},
            )
            contexts.append(current)
            package_values = matching_items(
                current,
                object_kind="work_package",
                work_package_id=work_package_id,
            )
            append_unique(direct_work_packages, package_values)

        primary_packages = (
            *direct_work_packages,
            *expanded_work_packages,
        )
        parent_feature_ids = tuple(
            dict.fromkeys(
                str(item.get("feature_id", ""))
                for item in primary_packages
                if str(item.get("feature_id", ""))
            )
        )
        for feature_id in parent_feature_ids:
            current = self.context(
                principal,
                project_id,
                limit=50,
                filters={"feature_id": feature_id},
            )
            contexts.append(current)
            if len(current.get("relevant_work_items", [])) >= 50:
                coverage_reasons.add("focus_expansion_limit")
            feature_values = matching_items(
                current, object_kind="feature", feature_id=feature_id
            )
            append_unique(expanded_features, feature_values)
            for feature in feature_values:
                parent_id = str(feature.get("workstream_id", ""))
                if not parent_id:
                    continue
                resolved_workstream_ids.append(parent_id)
                parent = self.context(
                    principal,
                    project_id,
                    limit=1,
                    filters={"workstream_id": parent_id},
                )
                contexts.append(parent)
                append_unique(
                    parent_workstreams,
                    matching_items(
                        parent,
                        object_kind="workstream",
                        workstream_id=parent_id,
                    ),
                )

        dependency_ids = tuple(
            dict.fromkeys(
                str(dependency_id)
                for item in primary_packages
                for dependency_id in item.get("dependencies", [])
                if isinstance(dependency_id, str) and dependency_id
            )
        )
        for work_package_id in dependency_ids:
            current = self.context(
                principal,
                project_id,
                limit=1,
                filters={"work_package_id": work_package_id},
            )
            contexts.append(current)
            append_unique(
                dependency_work_packages,
                matching_items(
                    current,
                    object_kind="work_package",
                    work_package_id=work_package_id,
                ),
            )

        if not contexts:
            contexts.append(self.context(principal, project_id, query="", limit=1))
        context = contexts[-1]
        generation = int(context["query_view_generation"])
        catalog_revision = int(context["catalog_revision"])
        visible: list[dict[str, Any]] = []
        visible_dependencies: set[str] = set()
        visible_keys: set[tuple[str, str, str]] = set()
        ordered = (
            *((item, False) for item in direct_workstreams),
            *((item, False) for item in direct_features),
            *((item, False) for item in direct_work_packages),
            *((item, False) for item in parent_workstreams),
            *((item, False) for item in expanded_features),
            *((item, False) for item in expanded_work_packages),
            *((item, True) for item in dependency_work_packages),
        )
        for item, is_dependency in ordered:
            key = (
                str(item.get("object_kind", "")),
                str(
                    item.get("workstream_id", "")
                    if str(item.get("object_kind", "")) == "workstream"
                    else item.get("feature_id", "")
                ),
                str(item.get("work_package_id", "")),
            )
            if key in visible_keys:
                continue
            selector = item.get("exact_selector", {})
            if not isinstance(selector, Mapping):
                continue
            if (
                int(selector.get("query_view_generation", -1)) != generation
                or int(selector.get("catalog_revision", -1)) != catalog_revision
            ):
                continue
            if len(visible) >= 256:
                coverage_reasons.add("focus_expansion_limit")
                break
            visible_keys.add(key)
            visible.append(item)
            if is_dependency:
                visible_dependencies.add(str(item.get("work_package_id", "")))
        focus_closure = {
            "workstream_ids": list(
                dict.fromkeys(
                    (
                        *resolved_workstream_ids,
                        *(
                            str(item["workstream_id"])
                            for item in visible
                            if str(item.get("object_kind", ""))
                            == "workstream"
                            and str(item.get("workstream_id", ""))
                        ),
                    )
                )
            ),
            "work_package_ids": list(
                dict.fromkeys(
                    str(item["work_package_id"])
                    for item in visible
                    if str(item.get("object_kind", "")) == "work_package"
                    and str(item.get("work_package_id", ""))
                    not in visible_dependencies
                )
            ),
            "feature_ids": list(
                dict.fromkeys(
                    str(item["feature_id"])
                    for item in visible
                    if str(item.get("object_kind", "")) == "feature"
                    and str(item.get("feature_id", ""))
                )
            ),
            "dependency_work_package_ids": [
                str(item["work_package_id"])
                for item in visible
                if str(item.get("work_package_id", ""))
                in visible_dependencies
            ],
        }
        if (
            not set(focus["workstream_ids"]).issubset(
                focus_closure["workstream_ids"]
            )
            or not set(focus["feature_ids"]).issubset(
                focus_closure["feature_ids"]
            )
            or not set(focus["work_package_ids"]).issubset(
                focus_closure["work_package_ids"]
            )
        ):
            coverage_reasons.add("focus_target_unresolved")
        return (
            context,
            visible,
            focus_closure,
            {
                "complete": not coverage_reasons,
                "reasons": sorted(coverage_reasons),
            },
        )

    def _assist_delta_response(
        self,
        *,
        status: str,
        token: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        scope: GovernedScopeRecord,
        relevant_items: Sequence[Mapping[str, Any]],
        focus_closure: Mapping[str, Any],
        coverage: Mapping[str, Any],
        context: Mapping[str, Any] | None = None,
        query_closure: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        projection_pending = int(token["query_view_generation"]) < int(
            token["source_generation"]
        )
        context_value = (
            dict(context)
            if context is not None
            else {
                "status": "partial" if projection_pending else "ok",
                "project": {
                    "project_id": project.project_id,
                    "display_name": project.display_name,
                    "role": self._project_role(principal, project),
                    "governed_scope_ref": scope.scope_ref,
                    "acl_version": int(scope.acl_version),
                    "lifecycle_epoch": int(scope.lifecycle_epoch),
                },
                "catalog_revision": int(token["catalog_revision"]),
                "source_generation": int(token["source_generation"]),
                "query_view_generation": int(token["query_view_generation"]),
            }
        )
        return {
            "schema_version": ASSIST_PUBLIC_PROJECT_WORK_DELTA_RESPONSE_SCHEMA,
            "status": status,
            "freshness": "pending" if projection_pending else "current",
            "reason": "projection_pending" if projection_pending else "",
            "work_view_token": dict(token),
            "context": context_value,
            "relevant_work_items": [dict(item) for item in relevant_items],
            "focus_closure": dict(focus_closure),
            "coverage": dict(coverage),
            "query_closure": dict(query_closure or {}),
            "pending": {
                "projection": projection_pending,
                "source_generation": int(token["source_generation"]),
                "query_view_generation": int(token["query_view_generation"]),
            },
        }

    def apply_catalog_transaction(
        self,
        principal: AuthenticatedPrincipal,
        transaction: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            value = validate_public_project_work_catalog_transaction(
                transaction
            )
            project, scope = self._authorize_project(
                principal,
                str(value["project_id"]),
                action="manage_project_work_catalog",
                expected_scope_ref=str(value["governed_scope_ref"]),
                expected_acl_version=int(value["expected_acl_version"]),
                expected_lifecycle_epoch=int(
                    value["observed_scope_lifecycle_epoch"]
                ),
            )
            self._ensure_project_state(project, scope)
            return self._apply_catalog_transaction_locked(
                principal, project, value
            )

    def submit_contribution_command(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            value = validate_public_project_work_contribution_command(command)
            project, scope = self._authorize_project(
                principal,
                str(value["project_id"]),
                action="contribute_project_work",
                expected_scope_ref=str(value["governed_scope_ref"]),
                expected_acl_version=int(value["expected_acl_version"]),
                expected_lifecycle_epoch=int(
                    value["observed_scope_lifecycle_epoch"]
                ),
            )
            self._ensure_project_state(project, scope)
            observation = self._contribution_command_observation(value)
            return self._submit_contribution(
                principal,
                project,
                observation,
                background=False,
                application_command=value,
            )

    def submit_verification_command(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            value = validate_public_project_work_verification_command(command)
            project, scope = self._authorize_project(
                principal,
                str(value["project_id"]),
                action="verify_project_work",
                expected_scope_ref=str(value["governed_scope_ref"]),
                expected_acl_version=int(value["expected_acl_version"]),
                expected_lifecycle_epoch=int(
                    value["observed_scope_lifecycle_epoch"]
                ),
            )
            self._ensure_project_state(project, scope)
            observation = self._verification_command_observation(value)
            return self._submit_verification(
                principal,
                project,
                observation,
                application_command=value,
            )

    def set_participation_command(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            value = validate_public_project_work_participation_command(command)
            project, scope = self._authorize_project(
                principal,
                str(value["project_id"]),
                action="manage_progress_participation",
                expected_scope_ref=str(value["governed_scope_ref"]),
                expected_acl_version=int(value["expected_acl_version"]),
                expected_lifecycle_epoch=int(
                    value["observed_scope_lifecycle_epoch"]
                ),
            )
            self._ensure_project_state(project, scope)
            return self._set_participation_command_locked(
                principal, project, scope, value
            )

    @staticmethod
    def _contribution_command_observation(
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        occurred_at = now_iso()
        observation: dict[str, Any] = {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "work_package_contribution",
            "observation_id": str(command["command_id"]),
            "payload_hash": "",
            "project_id": str(command["project_id"]),
            "governed_scope_ref": str(command["governed_scope_ref"]),
            "expected_acl_version": int(command["expected_acl_version"]),
            "observed_scope_lifecycle_epoch": int(
                command["observed_scope_lifecycle_epoch"]
            ),
            "catalog_revision": int(command["catalog_revision"]),
            "target_selector": _json_clone(command["target_selector"]),
            "contributor_role": str(command["contributor_role"]),
            "observed_stage": str(command["observed_stage"]),
            "understanding_delta": str(command["understanding_delta"]),
            "approach_delta": str(command["approach_delta"]),
            "execution_plan_delta": str(command["execution_plan_delta"]),
            "progress_delta": str(command["progress_delta"]),
            "blocker_delta": str(command["blocker_delta"]),
            "next_action_delta": str(command["next_action_delta"]),
            "completion_claim": bool(command["completion_claim"]),
            "verification_claim": str(command["verification_claim"]),
            "evidence_refs": _json_clone(command["evidence_refs"]),
            "source": {
                "source_kind": "authenticated_mcp",
                "source_id": f"mcp-command:{command['command_id']}",
                "source_revision": str(command["command_id"]),
                "source_hash": str(command["payload_hash"]),
                "occurred_at": occurred_at,
                "risk_flags": [],
            },
        }
        observation["payload_hash"] = public_project_work_payload_hash(
            observation
        )
        return validate_public_project_work_observation(observation)

    def _verification_command_observation(
        self,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        occurred_at = now_iso()
        action = str(command["attestation_action"])
        if action == "withdraw":
            with closing(self.store.connect()) as db:
                prior = db.execute(
                    """SELECT delivery_subject_json
                       FROM verification_attestations
                       WHERE attestation_id=? AND project_id=?""",
                    (
                        str(command["supersedes_attestation_id"]),
                        str(command["project_id"]),
                    ),
                ).fetchone()
            if prior is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_superseded_attestation_not_found"
                )
            delivery_subject = json.loads(
                str(prior["delivery_subject_json"])
            )
        else:
            delivery_subject = {
                **_json_clone(command["delivery_subject"]),
                "observed_at": occurred_at,
            }
        observation: dict[str, Any] = {
            "observation_schema": PUBLIC_PROJECT_WORK_OBSERVATION_SCHEMA,
            "observation_kind": "verification_attestation",
            "observation_id": str(command["command_id"]),
            "payload_hash": "",
            "project_id": str(command["project_id"]),
            "governed_scope_ref": str(command["governed_scope_ref"]),
            "expected_acl_version": int(command["expected_acl_version"]),
            "observed_scope_lifecycle_epoch": int(
                command["observed_scope_lifecycle_epoch"]
            ),
            "catalog_revision": int(command["catalog_revision"]),
            "expected_verification_revision": int(
                command["expected_verification_revision"]
            ),
            "target_selector": _json_clone(command["target_selector"]),
            "attestation_action": action,
            "supersedes_attestation_id": str(
                command["supersedes_attestation_id"]
            ),
            "check_results": _json_clone(command["check_results"]),
            "delivery_subject_selector": delivery_subject,
            "result_source": {
                "source_kind": "authenticated_mcp_attestation",
                "source_ref": (
                    str(command["result_source_ref"])
                    if action == "attest"
                    else f"withdraw-command:{command['command_id']}"
                ),
            },
            "occurred_at": occurred_at,
        }
        observation["payload_hash"] = public_project_work_payload_hash(
            observation
        )
        return validate_public_project_work_observation(observation)

    def _submit_internal_observation(
        self,
        principal: AuthenticatedPrincipal,
        observation: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            value = validate_public_project_work_observation(observation)
            _assert_ingress_timestamps_not_future(value)
            kind = str(value["observation_kind"])
            if kind not in {
                "work_package_contribution",
                "verification_attestation",
            }:
                raise PublicProjectWorkContractError(
                    "public_project_work_internal_observation_kind_invalid"
                )
            if (
                kind == "work_package_contribution"
                and str(value["source"]["source_kind"])
                != "authenticated_mcp"
            ):
                raise PublicProjectWorkAuthorizationError(
                    "public_project_work_foreground_authenticated_mcp_required"
                )
            action = {
                "work_package_contribution": "contribute_project_work",
                "verification_attestation": "verify_project_work",
            }[kind]
            project, scope = self._authorize_project(
                principal,
                str(value["project_id"]),
                action=action,
                expected_scope_ref=str(value["governed_scope_ref"]),
                expected_acl_version=int(value["expected_acl_version"]),
                expected_lifecycle_epoch=int(
                    value["observed_scope_lifecycle_epoch"]
                ),
            )
            self._ensure_project_state(project, scope)
            if kind == "work_package_contribution":
                return self._submit_contribution(
                    principal, project, value, background=False
                )
            return self._submit_verification(principal, project, value)

    def _set_participation_command_locked(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        scope: GovernedScopeRecord,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        command_id = str(command["command_id"])
        payload_hash = str(command["payload_hash"])
        with self.store.transaction() as db:
            duplicate = self._observation_receipt_locked(
                db,
                command_id,
                payload_hash,
                principal_user_id=principal.user_id,
            )
            if duplicate is not None:
                return {**duplicate, "idempotent": True}
            current = db.execute(
                """SELECT * FROM participation_grants
                   WHERE project_id=? AND principal_user_id=?""",
                (project.project_id, principal.user_id),
            ).fetchone()
            current_revision = int(current["grant_revision"] if current else 0)
            expected_revision = int(command["expected_grant_revision"])
            if expected_revision != current_revision:
                raise PublicProjectWorkConflictError(
                    "public_project_work_participation_revision_conflict:"
                    f"{expected_revision}:{current_revision}"
                )
            current_mode = (
                str(current["participation_mode"])
                if current is not None
                else "explicit_only"
            )
            current_attention_modes = (
                sorted(json.loads(str(current["allowed_attention_modes_json"])))
                if current is not None
                else []
            )
            target_mode = str(command["participation_mode"])
            target_attention_modes = sorted(command["allowed_attention_modes"])
            changed = (
                current_mode != target_mode
                or current_attention_modes != target_attention_modes
                or (
                    current is not None
                    and (
                        int(current["scope_acl_version"]) != int(scope.acl_version)
                        or int(current["scope_lifecycle_epoch"])
                        != int(scope.lifecycle_epoch)
                    )
                )
            )
            completed_at = now_iso()
            next_revision = current_revision
            if changed:
                next_revision += 1
                db.execute(
                    """INSERT INTO participation_grants(
                           project_id, principal_user_id, participation_mode,
                           allowed_attention_modes_json, grant_revision,
                           scope_acl_version, scope_lifecycle_epoch
                       ) VALUES(?,?,?,?,?,?,?)
                       ON CONFLICT(project_id,principal_user_id) DO UPDATE SET
                           participation_mode=excluded.participation_mode,
                           allowed_attention_modes_json=excluded.allowed_attention_modes_json,
                           grant_revision=excluded.grant_revision,
                           scope_acl_version=excluded.scope_acl_version,
                           scope_lifecycle_epoch=excluded.scope_lifecycle_epoch""",
                    (
                        project.project_id,
                        principal.user_id,
                        target_mode,
                        _canonical_json(target_attention_modes),
                        next_revision,
                        int(scope.acl_version),
                        int(scope.lifecycle_epoch),
                    ),
                )
            business_result = {
                "participation_mode": target_mode,
                "allowed_attention_modes": target_attention_modes,
                "grant_revision": next_revision,
                "granted_by_current_user": True,
                "updated_at": completed_at,
            }
            receipt = self._application_receipt(
                project,
                command,
                business_result,
                status="committed" if changed else "no_op",
                base_revision=current_revision,
                committed_revision=next_revision,
                projection_pending=False,
            )
            self._record_terminal_receipt_locked(
                db,
                receipt_id=command_id,
                payload_hash=payload_hash,
                principal=principal,
                receipt=receipt,
            )
            return receipt

    def submit_catalog_proposal(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            return self._submit_catalog_proposal_locked(
                principal, proposal
            )

    def _submit_catalog_proposal_locked(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
    ) -> dict[str, Any]:
        value = validate_work_catalog_proposal(proposal)
        _assert_ingress_timestamps_not_future(value)
        if str(value["source"]["source_kind"]) == "authenticated_mcp":
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_background_source_cannot_claim_mcp"
            )
        proposal_kind = str(value["proposal_kind"])
        member_proposal = proposal_kind in {
            "member_scope_change",
            "member_new_work_package",
        }
        project, scope = self._authorize_project(
            principal,
            str(value["project_id"]),
            action=(
                "contribute_project_work"
                if member_proposal
                else "manage_project_work_catalog"
            ),
            expected_scope_ref=str(value["governed_scope_ref"]),
            expected_acl_version=int(value["expected_acl_version"]),
            expected_lifecycle_epoch=int(
                value["observed_scope_lifecycle_epoch"]
            ),
        )
        if member_proposal and self._is_maintainer(principal, project):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_member_proposal_requires_member"
            )
        self._ensure_project_state(project, scope)
        with self.store.transaction() as db:
            state = self._project_state_locked(db, project.project_id)
            if not member_proposal:
                self._authorize_active_background_participation_locked(
                    db,
                    principal.user_id,
                    project,
                )
            current_revision = int(state["catalog_revision"])
            self._refresh_proposal_states_locked(db, state)
            existing = db.execute(
                """SELECT payload_hash, state, actor_user_id
                   FROM catalog_proposals
                   WHERE proposal_id=?""",
                (value["proposal_id"],),
            ).fetchone()
            if existing is not None:
                if str(existing["payload_hash"]) != value["payload_hash"]:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_proposal_payload_conflict"
                    )
                if str(existing["actor_user_id"]) != principal.user_id:
                    raise PublicProjectWorkAuthorizationError(
                        "public_project_work_proposal_actor_mismatch"
                    )
                return {
                    "status": "accepted",
                    "proposal_id": value["proposal_id"],
                    "project_id": project.project_id,
                    "payload_hash": value["payload_hash"],
                    "proposal_state": str(existing["state"]),
                    "idempotent": True,
                }
            base_revision = int(value["base_catalog_revision"])
            expires_epoch = _timestamp_epoch(str(value["expires_at"]))
            current_epoch = time.time()
            if (
                expires_epoch
                > current_epoch + PUBLIC_PROJECT_WORK_PROPOSAL_TTL_SECONDS
            ):
                raise PublicProjectWorkConflictError(
                    "public_project_work_proposal_expiry_out_of_range"
                )
            base_row = db.execute(
                """SELECT catalog_json FROM catalog_revisions
                   WHERE project_id=? AND catalog_revision=?""",
                (project.project_id, base_revision),
            ).fetchone()
            if base_row is None or base_revision > current_revision:
                raise PublicProjectWorkStaleError(
                    "public_project_work_proposal_catalog_stale"
                )
            current_catalog = json.loads(str(state["catalog_json"]))
            candidate_proposal = {
                "proposal_kind": proposal_kind,
                "origin_selector_json": _canonical_json(
                    value["origin_work_package_selector"]
                ),
                "target_json": _canonical_json(value["target"]),
                "base_catalog_revision": base_revision,
            }
            if not self._proposal_target_safe_locked(
                db,
                project.project_id,
                candidate_proposal,
                current_catalog=current_catalog,
            ):
                raise PublicProjectWorkStaleError(
                    "public_project_work_proposal_target_stale"
                )
            resultant_no_op = _catalog_proposal_patch_is_no_op(
                current_catalog,
                value["target"],
                value["patch"],
            )
            if member_proposal:
                if expires_epoch <= current_epoch:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_member_proposal_expired"
                    )
                origin = dict(value["origin_work_package_selector"])
                self._authorize_background_attention_locked(
                    db,
                    principal.user_id,
                    project,
                    current_catalog,
                    str(origin["feature_id"]),
                    str(origin["work_package_id"]),
                    "contribute",
                )
                if proposal_kind == "member_new_work_package" and any(
                    str(item.get("work_package_id", ""))
                    == str(value["target"]["work_package_id"])
                    for item in current_catalog.get("work_packages", [])
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_member_proposed_package_exists"
                    )
                proposal_state = (
                    "no_op" if resultant_no_op else "pending"
                )
            else:
                if expires_epoch <= current_epoch:
                    return {
                        "status": "rejected",
                        "proposal_id": value["proposal_id"],
                        "project_id": project.project_id,
                        "payload_hash": value["payload_hash"],
                        "proposal_state": "expired",
                        "does_not_create_catalog_revision": True,
                    }
                proposal_state = (
                    "no_op" if resultant_no_op else "pending"
                )
            timestamp = now_iso()
            db.execute(
                """INSERT INTO catalog_proposals(
                       proposal_id, payload_hash, project_id, actor_user_id,
                       actor_project_role, base_catalog_revision, proposal_kind,
                       origin_selector_json, target_json, patch_json,
                       explicitness, source_json, state, expires_at,
                       created_at, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    value["proposal_id"],
                    value["payload_hash"],
                    project.project_id,
                    principal.user_id,
                    self._project_role(principal, project),
                    base_revision,
                    value["proposal_kind"],
                    _canonical_json(value["origin_work_package_selector"]),
                    _canonical_json(value["target"]),
                    _canonical_json(value["patch"]),
                    value["explicitness"],
                    _canonical_json(value["source"]),
                    proposal_state,
                    value["expires_at"],
                    timestamp,
                    timestamp,
                ),
            )
            if proposal_state == "pending" and value["missing_fact"]:
                self._upsert_clarification_locked(
                    db,
                    project.project_id,
                    value["target"],
                    str(value["missing_fact"]),
                    str(value["expires_at"]),
                    source_proposal_id=str(value["proposal_id"]),
                )
        return {
            "status": "accepted",
            "proposal_id": value["proposal_id"],
            "project_id": project.project_id,
            "payload_hash": value["payload_hash"],
            "proposal_state": proposal_state,
            "does_not_create_catalog_revision": True,
        }

    def submit_work_package_contribution(
        self,
        principal: AuthenticatedPrincipal,
        observation: Mapping[str, Any],
    ) -> dict[str, Any]:
        with self.scope_directory.store.lock():
            return self._submit_work_package_contribution_locked(
                principal, observation
            )

    def _submit_work_package_contribution_locked(
        self,
        principal: AuthenticatedPrincipal,
        observation: Mapping[str, Any],
    ) -> dict[str, Any]:
        value = validate_public_project_work_observation(observation)
        _assert_ingress_timestamps_not_future(value)
        if value["observation_kind"] != "work_package_contribution":
            raise PublicProjectWorkContractError(
                "public_project_work_background_contribution_kind_required"
            )
        if str(value["source"]["source_kind"]) == "authenticated_mcp":
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_background_source_cannot_claim_mcp"
            )
        project, scope = self._authorize_project(
            principal,
            str(value["project_id"]),
            action="contribute_project_work",
            expected_scope_ref=str(value["governed_scope_ref"]),
            expected_acl_version=int(value["expected_acl_version"]),
            expected_lifecycle_epoch=int(
                value["observed_scope_lifecycle_epoch"]
            ),
        )
        self._ensure_project_state(project, scope)
        return self._submit_contribution(
            principal, project, value, background=True
        )

    def process_pending(self, limit: int = 20) -> dict[str, Any]:
        claimed = self._claim_merge_units(limit=max(1, min(int(limit), 100)))
        completed = 0
        retryable = 0
        superseded = 0
        suspended = 0
        for item in claimed:
            try:
                result = self._process_merge_unit(item)
                if result.get("status") == "superseded":
                    superseded += 1
                elif result.get("status") == "suspended":
                    suspended += 1
                else:
                    completed += 1
            except Exception as exc:
                _LOGGER.exception(
                    "public project work merge became retryable "
                    "(merge_unit_id=%s, error_type=%s)",
                    str(item["merge_unit_id"]),
                    type(exc).__name__,
                )
                self._mark_merge_retryable(
                    str(item["merge_unit_id"]),
                    str(item["lease_token"]),
                )
                retryable += 1
        try:
            projected = self._process_projection_once()
        except Exception as exc:
            _LOGGER.exception(
                "public project work projection became retryable "
                "(error_type=%s)",
                type(exc).__name__,
            )
            with closing(self.store.connect()) as db:
                generations = db.execute(
                    """SELECT COALESCE(MAX(source_generation),0)
                                  AS source_generation,
                              COALESCE(MAX(query_view_generation),0)
                                  AS query_view_generation
                       FROM project_state"""
                ).fetchone()
            projected = {
                "status": "retryable",
                "source_generation": int(generations["source_generation"]),
                "query_view_generation": int(
                    generations["query_view_generation"]
                ),
            }
        return {
            "status": (
                "partial"
                if retryable or projected["status"] == "retryable"
                else "ok"
            ),
            "merge_units": {
                "claimed": len(claimed),
                "completed": completed,
                "retryable": retryable,
                "superseded": superseded,
                "suspended": suspended,
            },
            "projection": projected,
        }

    # Narrow background port used by the plugin-side Progress runtime.
    def fetch_background_snapshot(
        self,
        principal: AuthenticatedPrincipal,
        project_id: str,
    ) -> dict[str, Any]:
        project, scope = self._authorize_project(
            principal, project_id, action="read_project_work"
        )
        self._ensure_project_state(project, scope)
        catalog = self.store.current_catalog(project_id) or _empty_catalog(project_id)
        participation = self._participation_status(principal.user_id, project_id)
        try:
            ranked_attention_items = self._attention_items(
                principal.user_id, project, catalog
            )
        except PublicProjectWorkAttentionOverflowError:
            result = {
                "schema_version": (
                    "public_project_work_background_snapshot.v1"
                ),
                "project": {
                    "status": "attention_overflow",
                    "reason": (
                        "relevant_attention_items_exceed_product_limit"
                    ),
                },
                "participation": {
                    "project_id": "",
                    "principal_user_id": principal.user_id,
                    "participation_mode": "disabled",
                    "allowed_attention_modes": [],
                    "grant_revision": 0,
                    "background_enabled": False,
                    "scope_binding_current": False,
                },
                "attention_items": [],
                "catalog_candidates": [],
                "pending_clarifications": [],
                "catalog_pointer": None,
            }
        else:
            attention_items, catalog_candidates = (
                _background_catalog_candidates(
                    catalog, ranked_attention_items
                )
            )
            result = {
                "schema_version": (
                    "public_project_work_background_snapshot.v1"
                ),
                "project": {
                    "project_id": project.project_id,
                    "governed_scope_ref": scope.scope_ref,
                    "acl_version": scope.acl_version,
                    "lifecycle_epoch": scope.lifecycle_epoch,
                    "role": self._project_role(principal, project),
                },
                "participation": participation,
                "attention_items": attention_items,
                "catalog_candidates": catalog_candidates,
                "pending_clarifications": (
                    self._visible_pending_clarifications(
                        principal, project
                    )
                ),
                "catalog_pointer": {
                    "catalog_revision": int(catalog["catalog_revision"]),
                    "governed_scope_ref": scope.scope_ref,
                    "acl_version": scope.acl_version,
                    "lifecycle_epoch": scope.lifecycle_epoch,
                },
            }
        _, post_scope = self._authorize_project(
            principal,
            project_id,
            action="read_project_work",
            expected_scope_ref=scope.scope_ref,
            expected_acl_version=int(scope.acl_version),
            expected_lifecycle_epoch=int(scope.lifecycle_epoch),
        )
        if self._scope_read_fingerprint(
            scope
        ) != self._scope_read_fingerprint(post_scope):
            raise PublicProjectWorkStaleError(
                "public_project_work_background_snapshot_scope_changed"
            )
        return result

    def get_submission_receipt(
        self,
        principal: AuthenticatedPrincipal,
        project_id: str,
        submission_id: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        if re.fullmatch(r"sha256:[0-9a-f]{64}", payload_hash) is None:
            raise PublicProjectWorkContractError(
                "public_project_work_receipt_payload_hash_invalid"
            )
        with self.scope_directory.store.lock():
            return self._get_submission_receipt_locked(
                principal,
                project_id,
                submission_id,
                payload_hash,
            )

    def _get_submission_receipt_locked(
        self,
        principal: AuthenticatedPrincipal,
        project_id: str,
        submission_id: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        project, _scope = self._authorize_project(
            principal, project_id, action="read_project_work"
        )
        receipt = self.store.terminal_receipt(
            submission_id, payload_hash=payload_hash
        )
        if receipt is None:
            with closing(self.store.connect()) as db:
                proposal = db.execute(
                    """SELECT payload_hash, project_id, actor_user_id, state
                       FROM catalog_proposals WHERE proposal_id=?""",
                    (submission_id,),
                ).fetchone()
            if proposal is not None:
                if str(proposal["payload_hash"]) != payload_hash:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_terminal_receipt_payload_conflict"
                    )
                receipt = {
                    "status": "accepted",
                    "proposal_id": submission_id,
                    "project_id": str(proposal["project_id"]),
                    "payload_hash": str(proposal["payload_hash"]),
                    "proposal_state": str(proposal["state"]),
                    "principal_user_id": str(proposal["actor_user_id"]),
                }
        if receipt is None or receipt.get("project_id") != project_id:
            return {"status": "not_found", "submission_id": submission_id}
        if (
            receipt.get("principal_user_id")
            and receipt.get("principal_user_id") != principal.user_id
            and not self._is_maintainer(principal, project)
        ):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_receipt_not_visible"
            )
        return {"status": "terminal", "terminal_receipt": receipt}

    def _authorize_project(
        self,
        principal: AuthenticatedPrincipal,
        project_id: str,
        *,
        action: str,
        expected_scope_ref: str = "",
        expected_acl_version: int | None = None,
        expected_lifecycle_epoch: int | None = None,
    ) -> tuple[ProjectRecord, GovernedScopeRecord]:
        if (
            not principal.user_id
            or not principal.endpoint_id
            or not principal.team_id
        ):
            raise PublicProjectWorkAuthorizationError(
                "authenticated_principal_required"
            )
        project = self._require_project(project_id)
        if project.governance_state != "public":
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_public_project_required"
            )
        if project.status != "active":
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_project_inactive"
            )
        scope_ref = GovernedScopeProjector.project_scope_ref(project_id)
        if expected_scope_ref and expected_scope_ref != scope_ref:
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_scope_mismatch"
            )
        scope = self.scope_directory.get_governed_scope(scope_ref)
        if scope is None or scope.subject_id != project_id:
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_scope_not_projected"
            )
        acl_version = (
            scope.acl_version
            if expected_acl_version is None
            else int(expected_acl_version)
        )
        lifecycle_epoch = (
            scope.lifecycle_epoch
            if expected_lifecycle_epoch is None
            else int(expected_lifecycle_epoch)
        )
        operation = "read" if action in {
            "read_project_work",
            "manage_progress_participation",
        } else "propose"
        try:
            scope = self.scope_directory.authorize_governed_scope(
                principal,
                scope_ref,
                operation,
                acl_version,
                lifecycle_epoch,
            )
        except (GovernanceAuthorizationError, GovernanceConflictError) as exc:
            if isinstance(exc, GovernanceConflictError):
                raise PublicProjectWorkStaleError(str(exc)) from exc
            raise PublicProjectWorkAuthorizationError(str(exc)) from exc
        if action == "manage_project_work_catalog" and not self._is_maintainer(
            principal, project
        ):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_maintainer_required"
            )
        if action in {"contribute_project_work", "verify_project_work"} and (
            principal.user_id not in set(project.member_user_ids)
            and not self._is_maintainer(principal, project)
        ):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_member_required"
            )
        return project, scope

    def _require_project(self, project_id: str) -> ProjectRecord:
        validated_project_id = validate_public_project_work_project_id(
            project_id
        )
        project = self.project_provider(validated_project_id)
        if project is None:
            raise FileNotFoundError("public_project_work_project_not_found")
        return project

    @staticmethod
    def _is_maintainer(
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
    ) -> bool:
        return (
            project.created_by == principal.user_id
            or any(
                item.user_id == principal.user_id
                for item in project.maintainers
            )
        )

    def _project_role(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
    ) -> str:
        if self._is_maintainer(principal, project):
            return "maintainer"
        if principal.user_id in set(project.member_user_ids):
            return "member"
        return "reader"

    def _ensure_project_state(
        self,
        project: ProjectRecord,
        scope: GovernedScopeRecord,
    ) -> None:
        incoming_access_principals = sorted(
            {
                str(item).strip()
                for item in scope.access_principals
                if str(item).strip()
            }
        )
        with self.store.transaction() as db:
            current = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (project.project_id,),
            ).fetchone()
            if current is None:
                generation = self._next_source_generation_locked(db)
                initial_catalog = _empty_catalog(project.project_id)
                db.execute(
                    """INSERT INTO project_state(
                           project_id, governed_scope_ref, scope_acl_version,
                           scope_lifecycle_epoch, access_principals_json,
                           catalog_revision, catalog_json, source_generation,
                           query_view_generation
                       ) VALUES(?,?,?,?,?,?,?,?,?)""",
                    (
                        project.project_id,
                        scope.scope_ref,
                        scope.acl_version,
                        scope.lifecycle_epoch,
                        _canonical_json(incoming_access_principals),
                        0,
                        _canonical_json(initial_catalog),
                        generation,
                        0,
                    ),
                )
                db.execute(
                    """INSERT INTO catalog_revisions(
                           project_id, catalog_revision, catalog_json
                       ) VALUES(?,?,?)""",
                    (
                        project.project_id,
                        0,
                        _canonical_json(initial_catalog),
                    ),
                )
                self._enqueue_projection_locked(db, generation)
                return
            current_scope_ref = str(current["governed_scope_ref"])
            if current_scope_ref != scope.scope_ref:
                raise PublicProjectWorkConflictError(
                    "public_project_work_scope_ref_conflict"
                )
            current_acl_version = int(current["scope_acl_version"])
            current_lifecycle_epoch = int(current["scope_lifecycle_epoch"])
            incoming_acl_version = int(scope.acl_version)
            incoming_lifecycle_epoch = int(scope.lifecycle_epoch)
            if (
                incoming_acl_version < current_acl_version
                or incoming_lifecycle_epoch < current_lifecycle_epoch
            ):
                raise PublicProjectWorkStaleError(
                    "public_project_work_scope_fence_stale"
                )
            current_access_principals = sorted(
                {
                    str(item).strip()
                    for item in json.loads(
                        str(current["access_principals_json"])
                    )
                    if str(item).strip()
                }
            )
            if (
                incoming_acl_version == current_acl_version
                and incoming_access_principals != current_access_principals
            ):
                raise PublicProjectWorkConflictError(
                    "public_project_work_scope_acl_material_conflict"
                )
            changed = (
                current_acl_version != incoming_acl_version
                or current_lifecycle_epoch != incoming_lifecycle_epoch
                or current_access_principals != incoming_access_principals
            )
            db.execute(
                """UPDATE merge_units SET state='pending', lease_token='',
                       lease_expires_at_epoch=0
                   WHERE project_id=? AND state='suspended'""",
                (project.project_id,),
            )
            if changed:
                generation = self._next_source_generation_locked(db)
                db.execute(
                    """UPDATE project_state SET governed_scope_ref=?,
                           scope_acl_version=?, scope_lifecycle_epoch=?,
                           access_principals_json=?, source_generation=?
                       WHERE project_id=?""",
                    (
                        scope.scope_ref,
                        incoming_acl_version,
                        incoming_lifecycle_epoch,
                        _canonical_json(incoming_access_principals),
                        generation,
                        project.project_id,
                    ),
                )
                self._enqueue_projection_locked(db, generation)
            catalog = json.loads(str(current["catalog_json"]))
            catalog_package_keys = {
                (
                    str(work_package["feature_id"]),
                    str(work_package["work_package_id"]),
                )
                for work_package in catalog.get("work_packages", [])
            }
            if changed:
                packages_to_reconcile = set(catalog_package_keys)
            else:
                # A merge that lost authority before touching Generated is
                # safe to supersede, but its accepted input still needs a new
                # merge if the same binding later becomes active.  Restrict
                # the idempotent recheck to those affected packages so normal
                # reads do not rescan the entire Catalog.
                packages_to_reconcile = {
                    (
                        str(row["feature_id"]),
                        str(row["work_package_id"]),
                    )
                    for row in db.execute(
                        """SELECT DISTINCT feature_id, work_package_id
                           FROM merge_units WHERE project_id=?
                             AND state='superseded'
                             AND generated_commit_started=0""",
                        (project.project_id,),
                    ).fetchall()
                }.intersection(catalog_package_keys)
            for feature_id, work_package_id in sorted(
                packages_to_reconcile
            ):
                self._ensure_merge_unit_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )

    def _apply_catalog_transaction_locked(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        transaction: Mapping[str, Any],
    ) -> dict[str, Any]:
        command_id = str(transaction["command_id"])
        payload_hash = str(transaction["payload_hash"])
        with self.store.transaction() as db:
            duplicate = self._observation_receipt_locked(
                db,
                command_id,
                payload_hash,
                principal_user_id=principal.user_id,
            )
            if duplicate is not None:
                return {**duplicate, "idempotent": True}
            state = self._project_state_locked(db, project.project_id)
            current_revision = int(state["catalog_revision"])
            expected_revision = int(transaction["expected_catalog_revision"])
            if current_revision != expected_revision:
                raise PublicProjectWorkConflictError(
                    "public_project_work_catalog_revision_conflict:"
                    f"{expected_revision}:{current_revision}"
                )
            current_catalog = json.loads(str(state["catalog_json"]))
            next_catalog = _json_clone(current_catalog)
            affected_packages: set[tuple[str, str]] = set()
            accepted_proposals: list[sqlite3.Row] = []

            for proposal_id in transaction["proposal_acceptance_ids"]:
                proposal = db.execute(
                    """SELECT * FROM catalog_proposals
                       WHERE proposal_id=? AND project_id=?""",
                    (str(proposal_id), project.project_id),
                ).fetchone()
                if proposal is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_proposal_not_found:"
                        + str(proposal_id)
                    )
                if str(proposal["state"]) != "pending":
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_proposal_not_pending:"
                        + str(proposal_id)
                    )
                if _timestamp_epoch(str(proposal["expires_at"])) <= time.time():
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_proposal_expired:"
                        + str(proposal_id)
                    )
                if not self._proposal_target_safe_locked(
                    db,
                    project.project_id,
                    proposal,
                    current_catalog=current_catalog,
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_proposal_target_stale:"
                        + str(proposal_id)
                    )
                target = json.loads(str(proposal["target_json"]))
                patch = json.loads(str(proposal["patch_json"]))
                application_defaults = (
                    self._proposal_application_defaults_locked(
                        db,
                        project,
                        current_catalog,
                        proposal,
                    )
                )
                next_catalog, affected = self._apply_catalog_patch_material(
                    project,
                    next_catalog,
                    target,
                    patch,
                    application_defaults=application_defaults,
                )
                affected_packages.update(affected)
                accepted_proposals.append(proposal)

            mappings: list[dict[str, Any]] = []
            for change in transaction["changes"]:
                target = change["target"]
                next_catalog, affected = self._apply_catalog_patch_material(
                    project,
                    next_catalog,
                    target,
                    change["patch"],
                )
                affected_packages.update(affected)
                if str(change["client_ref"]):
                    mappings.append(
                        {
                            "client_ref": str(change["client_ref"]),
                            "object_kind": str(target["target_kind"]),
                            "workstream_id": str(target["workstream_id"]),
                            "feature_id": str(target["feature_id"]),
                            "work_package_id": str(target["work_package_id"]),
                        }
                    )

            self._validate_complete_catalog(project, next_catalog)
            catalog_changed = _catalog_semantic_material(
                next_catalog
            ) != _catalog_semantic_material(current_catalog)
            decision_count = len(accepted_proposals) + len(
                transaction["proposal_rejections"]
            )
            committed_revision = current_revision + (1 if catalog_changed else 0)
            completed_at = now_iso()
            if bool(transaction["dry_run"]):
                preview_result = {
                    "catalog_changed": catalog_changed,
                    "proposed_catalog_revision": committed_revision,
                    "change_count": len(transaction["changes"]),
                    "accepted_proposal_ids": [
                        str(row["proposal_id"]) for row in accepted_proposals
                    ],
                    "rejected_proposal_ids": [
                        str(item["proposal_id"])
                        for item in transaction["proposal_rejections"]
                    ],
                    "dry_run": True,
                }
                return self._application_receipt(
                    project,
                    transaction,
                    preview_result,
                    status="no_op",
                    base_revision=current_revision,
                    committed_revision=current_revision,
                    projection_pending=False,
                    object_mappings=self._catalog_receipt_mappings(
                        state, committed_revision, mappings
                    ),
                    allowed_next_actions=["confirm_catalog_transaction"],
                )

            self._ensure_catalog_state_rows_locked(
                db,
                project.project_id,
                next_catalog,
            )
            generation = int(state["source_generation"])
            if catalog_changed:
                next_catalog.update(
                    {
                        "catalog_revision": committed_revision,
                        "updated_at": completed_at,
                    }
                )
                generation = self._next_source_generation_locked(db)
                db.execute(
                    """INSERT INTO catalog_revisions(
                           project_id, catalog_revision, catalog_json
                       ) VALUES(?,?,?)""",
                    (
                        project.project_id,
                        committed_revision,
                        _canonical_json(next_catalog),
                    ),
                )
                db.execute(
                    """UPDATE project_state SET catalog_revision=?,
                           catalog_json=?, source_generation=?
                       WHERE project_id=?""",
                    (
                        committed_revision,
                        _canonical_json(next_catalog),
                        generation,
                        project.project_id,
                    ),
                )

            for proposal in accepted_proposals:
                proposal_id = str(proposal["proposal_id"])
                db.execute(
                    """UPDATE catalog_proposals SET state='resolved',
                           updated_at=? WHERE proposal_id=? AND state='pending'""",
                    (completed_at, proposal_id),
                )
                db.execute(
                    """UPDATE pending_clarifications SET state='resolved',
                           updated_at=? WHERE source_proposal_id=?
                           AND state='pending'""",
                    (completed_at, proposal_id),
                )
            for rejection in transaction["proposal_rejections"]:
                proposal_id = str(rejection["proposal_id"])
                proposal = db.execute(
                    """SELECT state FROM catalog_proposals
                       WHERE proposal_id=? AND project_id=?""",
                    (proposal_id, project.project_id),
                ).fetchone()
                if proposal is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_proposal_not_found:"
                        + proposal_id
                    )
                if str(proposal["state"]) != "pending":
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_proposal_not_pending:"
                        + proposal_id
                    )
                db.execute(
                    """UPDATE catalog_proposals SET state='rejected',
                           updated_at=? WHERE proposal_id=? AND state='pending'""",
                    (completed_at, proposal_id),
                )
                db.execute(
                    """UPDATE pending_clarifications SET state='rejected',
                           updated_at=? WHERE source_proposal_id=?
                           AND state='pending'""",
                    (completed_at, proposal_id),
                )

            merge_unit_ids: list[str] = []
            if catalog_changed:
                refreshed_state = self._project_state_locked(db, project.project_id)
                self._refresh_proposal_states_locked(db, refreshed_state)
                affected_packages.update(
                    self._recalculate_project_work_package_statuses_locked(
                        db, project.project_id, next_catalog
                    )
                )
                for feature_id, work_package_id in sorted(affected_packages):
                    merge_id = self._ensure_merge_unit_locked(
                        db,
                        project.project_id,
                        feature_id,
                        work_package_id,
                    )
                    if merge_id:
                        merge_unit_ids.append(merge_id)
                self._enqueue_projection_locked(db, generation)
            business_result = {
                "catalog_changed": catalog_changed,
                "catalog_revision": committed_revision,
                "change_count": len(transaction["changes"]),
                "proposal_decision_count": decision_count,
                "accepted_proposal_ids": [
                    str(row["proposal_id"]) for row in accepted_proposals
                ],
                "rejected_proposal_ids": [
                    str(item["proposal_id"])
                    for item in transaction["proposal_rejections"]
                ],
                "merge_unit_ids": merge_unit_ids,
            }
            receipt = self._application_receipt(
                project,
                transaction,
                business_result,
                status=(
                    "committed"
                    if catalog_changed or decision_count
                    else "no_op"
                ),
                base_revision=current_revision,
                committed_revision=committed_revision,
                projection_pending=bool(catalog_changed),
                object_mappings=self._catalog_receipt_mappings(
                    state, committed_revision, mappings
                ),
            )
            self._record_terminal_receipt_locked(
                db,
                receipt_id=command_id,
                payload_hash=payload_hash,
                principal=principal,
                receipt=receipt,
            )
            return receipt

    def _proposal_application_defaults_locked(
        self,
        db: sqlite3.Connection,
        project: ProjectRecord,
        current_catalog: Mapping[str, Any],
        proposal: sqlite3.Row,
    ) -> dict[str, Any]:
        if str(proposal["proposal_kind"]) != "member_new_work_package":
            return {}
        origin = json.loads(str(proposal["origin_selector_json"]))
        origin_work_package = _find_catalog_item(
            current_catalog.get("work_packages", []),
            "work_package_id",
            str(origin["work_package_id"]),
            feature_id=str(origin["feature_id"]),
        )
        if origin_work_package is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_member_proposal_origin_missing"
            )
        defaults: dict[str, Any] = {
            "primary_owner_user_id": str(proposal["actor_user_id"]),
            "tester_user_ids": list(
                origin_work_package.get("tester_user_ids", [])
            ),
            "acceptance_owner_user_ids": list(
                origin_work_package.get("acceptance_owner_user_ids", [])
            ),
            "stages": _json_clone(origin_work_package.get("stages", [])),
            "current_stage_id": str(
                origin_work_package.get("current_stage_id", "")
            ),
        }
        if isinstance(origin_work_package.get("verification_policy"), Mapping):
            defaults["verification_policy"] = _json_clone(
                origin_work_package["verification_policy"]
            )
        return defaults

    @staticmethod
    def _catalog_receipt_mappings(
        state: sqlite3.Row,
        catalog_revision: int,
        mappings: Sequence[Mapping[str, Any]],
    ) -> list[dict[str, Any]]:
        result: list[dict[str, Any]] = []
        for mapping in mappings:
            item = _json_clone(mapping)
            if str(item["object_kind"]) in {"feature", "work_package"}:
                item["submission_target_selector"] = {
                    "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
                    "project_id": str(state["project_id"]),
                    "governed_scope_ref": str(state["governed_scope_ref"]),
                    "acl_version": int(state["scope_acl_version"]),
                    "lifecycle_epoch": int(state["scope_lifecycle_epoch"]),
                    "catalog_revision": int(catalog_revision),
                    "feature_id": str(item["feature_id"]),
                    "work_package_id": str(item["work_package_id"]),
                }
            result.append(item)
        return result

    def _submit_contribution(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        value: Mapping[str, Any],
        *,
        background: bool,
        application_command: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        observation_id = str(value["observation_id"])
        payload_hash = str(value["payload_hash"])
        receipt_id = (
            str(application_command["command_id"])
            if application_command is not None
            else observation_id
        )
        receipt_payload_hash = (
            str(application_command["payload_hash"])
            if application_command is not None
            else payload_hash
        )
        target = dict(value["target_selector"])
        feature_id = str(target["feature_id"])
        work_package_id = str(target["work_package_id"])
        with self.store.transaction() as db:
            duplicate = self._observation_receipt_locked(
                db,
                receipt_id,
                receipt_payload_hash,
                principal_user_id=principal.user_id,
            )
            if duplicate is not None:
                return {**duplicate, "idempotent": True}
            state = self._project_state_locked(db, project.project_id)
            catalog = self._validate_target_selector_locked(
                state, value, target
            )
            work_package = _find_catalog_item(
                catalog["work_packages"],
                "work_package_id",
                work_package_id,
                feature_id=feature_id,
            )
            if work_package is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_not_in_catalog"
                )
            self._assert_work_target_writable(
                catalog,
                feature_id=feature_id,
                work_package_id=work_package_id,
            )
            roles = self._catalog_roles_for_user(
                principal.user_id, project, catalog, work_package
            )
            claimed_role = str(value["contributor_role"])
            if claimed_role not in roles:
                raise PublicProjectWorkAuthorizationError(
                    "public_project_work_contributor_role_not_authorized"
                )
            if claimed_role in {"tester", "acceptance_owner"} and not (
                _is_verification_only_contribution(value)
            ):
                raise PublicProjectWorkContractError(
                    "public_project_work_verification_only_contribution_required"
                )
            if background:
                attention_mode = (
                    "verify"
                    if claimed_role
                    in {"tester", "acceptance_owner"}
                    and _is_verification_only_contribution(value)
                    else "contribute"
                )
                self._authorize_background_attention_locked(
                    db,
                    principal.user_id,
                    project,
                    catalog,
                    feature_id,
                    work_package_id,
                    attention_mode,
                )
            source = dict(value["source"])
            source_identity = (
                project.project_id,
                feature_id,
                work_package_id,
                principal.user_id,
                claimed_role,
                str(source["source_kind"]),
                str(source["source_id"]),
                str(source["source_revision"]),
            )
            same_source_revision = db.execute(
                """SELECT * FROM contributions
                   WHERE project_id=? AND feature_id=? AND work_package_id=?
                     AND contributor_user_id=? AND contributor_role=?
                     AND source_kind=? AND source_id=? AND source_revision=?""",
                source_identity,
            ).fetchone()
            if same_source_revision is not None:
                if str(same_source_revision["source_hash"]) != str(
                    source["source_hash"]
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_revision_hash_conflict"
                    )
                stored_contribution = json.loads(
                    str(same_source_revision["contribution_json"])
                )
                if _contribution_source_material(
                    stored_contribution
                ) != _contribution_source_material(value):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_source_revision_payload_conflict"
                    )
                receipt = {
                    "status": "accepted",
                    "submission_id": observation_id,
                    "observation_id": observation_id,
                    "observation_kind": "work_package_contribution",
                    "payload_hash": payload_hash,
                    "project_id": project.project_id,
                    "feature_id": feature_id,
                    "work_package_id": work_package_id,
                    "catalog_revision": int(state["catalog_revision"]),
                    "contribution_id": str(
                        same_source_revision["contribution_id"]
                    ),
                    "ledger_revision": int(
                        same_source_revision["contribution_seq"]
                    ),
                    "work_package_status": str(
                        self._work_package_state_locked(
                            db, project.project_id, feature_id, work_package_id
                        )["status"]
                    ),
                    "principal_user_id": principal.user_id,
                    "background": bool(background),
                    "attention_mode": (
                        attention_mode if background else "explicit"
                    ),
                    "idempotent_source_revision": True,
                    "completed_at": now_iso(),
                }
                if application_command is not None:
                    receipt = self._application_receipt(
                        project,
                        application_command,
                        receipt,
                        projection_pending=False,
                    )
                self._record_terminal_receipt_locked(
                    db,
                    receipt_id=receipt_id,
                    payload_hash=receipt_payload_hash,
                    principal=principal,
                    receipt=receipt,
                )
                return receipt
            source_occurred_at_epoch = _timestamp_epoch(
                str(source["occurred_at"])
            )
            note_heads_before = tuple(
                str(row["contribution_id"])
                for row in self._current_note_contributions_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
            )
            delivery_heads_before = tuple(
                str(row["contribution_id"])
                for row in self._current_delivery_contributions_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
            )
            previous = db.execute(
                """SELECT contribution_id, source_occurred_at_epoch
                   FROM contributions
                   WHERE project_id=? AND feature_id=? AND work_package_id=?
                     AND contributor_user_id=? AND contributor_role=?
                     AND source_kind=? AND source_id=?
                   ORDER BY source_occurred_at_epoch DESC,
                            contribution_seq DESC LIMIT 1""",
                source_identity[:-1],
            ).fetchone()
            supersedes = (
                str(previous["contribution_id"])
                if previous is not None
                and source_occurred_at_epoch
                >= float(previous["source_occurred_at_epoch"])
                else ""
            )
            accepted_at = now_iso()
            db.execute(
                """INSERT INTO contributions(
                       contribution_id, payload_hash, project_id, feature_id,
                       work_package_id, contributor_user_id,
                       contributor_role, source_kind, source_id,
                       source_revision, source_hash,
                       source_occurred_at_epoch,
                       supersedes_contribution_id, contribution_json,
                       accepted_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    observation_id,
                    payload_hash,
                    project.project_id,
                    feature_id,
                    work_package_id,
                    principal.user_id,
                    claimed_role,
                    source["source_kind"],
                    source["source_id"],
                    source["source_revision"],
                    source["source_hash"],
                    source_occurred_at_epoch,
                    supersedes,
                    _canonical_json(value),
                    accepted_at,
                ),
            )
            ledger_revision = int(
                db.execute("SELECT last_insert_rowid()").fetchone()[0]
            )
            note_heads_after = tuple(
                str(row["contribution_id"])
                for row in self._current_note_contributions_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
            )
            delivery_heads_after = tuple(
                str(row["contribution_id"])
                for row in self._current_delivery_contributions_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
            )
            note_input_changed = note_heads_after != note_heads_before
            delivery_input_changed = (
                delivery_heads_after != delivery_heads_before
            )
            changed_packages: set[tuple[str, str]] = set()
            merge_unit_id = ""
            if note_input_changed or delivery_input_changed:
                if delivery_input_changed:
                    db.execute(
                        """UPDATE work_package_state
                           SET contribution_high_watermark=?, updated_at=?
                           WHERE project_id=? AND feature_id=?
                             AND work_package_id=?""",
                        (
                            ledger_revision,
                            accepted_at,
                            project.project_id,
                            feature_id,
                            work_package_id,
                        ),
                    )
                    changed_packages = (
                        self._recalculate_project_work_package_statuses_locked(
                            db, project.project_id, catalog
                        )
                    )
                else:
                    db.execute(
                        """UPDATE work_package_state SET updated_at=?
                           WHERE project_id=? AND feature_id=?
                             AND work_package_id=?""",
                        (
                            accepted_at,
                            project.project_id,
                            feature_id,
                            work_package_id,
                        ),
                    )
                generation = self._next_source_generation_locked(db)
                db.execute(
                    """UPDATE project_state SET source_generation=?
                       WHERE project_id=?""",
                    (generation, project.project_id),
                )
                self._enqueue_projection_locked(db, generation)
                merge_unit_id = self._ensure_merge_unit_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
                for changed_feature_id, changed_work_package_id in sorted(
                    changed_packages.difference(
                        {(feature_id, work_package_id)}
                    )
                ):
                    self._ensure_merge_unit_locked(
                        db,
                        project.project_id,
                        changed_feature_id,
                        changed_work_package_id,
                    )
            work_package_status = str(
                self._work_package_state_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )["status"]
            )
            receipt = {
                "status": "accepted",
                "submission_id": observation_id,
                "observation_id": observation_id,
                "observation_kind": "work_package_contribution",
                "payload_hash": payload_hash,
                "project_id": project.project_id,
                "feature_id": feature_id,
                "work_package_id": work_package_id,
                "catalog_revision": int(state["catalog_revision"]),
                "contribution_id": observation_id,
                "ledger_revision": ledger_revision,
                "supersedes_contribution_id": supersedes,
                "work_package_status": work_package_status,
                "background": bool(background),
                "attention_mode": (
                    attention_mode if background else "explicit"
                ),
                "principal_user_id": principal.user_id,
                "completed_at": accepted_at,
            }
            if merge_unit_id:
                receipt["merge_unit_id"] = merge_unit_id
            if application_command is not None:
                receipt = self._application_receipt(
                    project,
                    application_command,
                    receipt,
                    projection_pending=bool(merge_unit_id),
                )
            self._record_terminal_receipt_locked(
                db,
                receipt_id=receipt_id,
                payload_hash=receipt_payload_hash,
                principal=principal,
                receipt=receipt,
            )
        return receipt

    def _submit_verification(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        value: Mapping[str, Any],
        *,
        application_command: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        observation_id = str(value["observation_id"])
        payload_hash = str(value["payload_hash"])
        receipt_id = (
            str(application_command["command_id"])
            if application_command is not None
            else observation_id
        )
        receipt_payload_hash = (
            str(application_command["payload_hash"])
            if application_command is not None
            else payload_hash
        )
        target = dict(value["target_selector"])
        feature_id = str(target["feature_id"])
        work_package_id = str(target["work_package_id"])
        target_kind = "work_package" if work_package_id else "feature"
        with self.store.transaction() as db:
            duplicate = self._observation_receipt_locked(
                db,
                receipt_id,
                receipt_payload_hash,
                principal_user_id=principal.user_id,
            )
            if duplicate is not None:
                return {**duplicate, "idempotent": True}
            state = self._project_state_locked(db, project.project_id)
            catalog = self._validate_target_selector_locked(
                state, value, target
            )
            feature_input_digest = ""
            all_required_done = False
            current_verification_state: dict[str, Any] = {}
            work_state: sqlite3.Row | None = None
            feature_state: sqlite3.Row | None = None
            package_entries: list[dict[str, Any]] = []
            if target_kind == "work_package":
                work_package = _find_catalog_item(
                    catalog["work_packages"],
                    "work_package_id",
                    work_package_id,
                    feature_id=feature_id,
                )
                if work_package is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_package_not_in_catalog"
                    )
                self._assert_work_target_writable(
                    catalog,
                    feature_id=feature_id,
                    work_package_id=work_package_id,
                )
                policy = work_package.get("verification_policy")
                if not isinstance(policy, Mapping):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_verification_policy_missing"
                    )
                roles = self._catalog_roles_for_user(
                    principal.user_id, project, catalog, work_package
                )
                work_state = self._work_package_state_locked(
                    db, project.project_id, feature_id, work_package_id
                )
                current_verification_state = json.loads(
                    str(work_state["verification_state_json"])
                )
                current_revision = int(work_state["verification_revision"])
            else:
                feature = _find_catalog_item(
                    catalog["features"], "feature_id", feature_id
                )
                if feature is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_feature_not_in_catalog"
                    )
                self._assert_work_target_writable(
                    catalog,
                    feature_id=feature_id,
                    work_package_id="",
                )
                policy = feature.get("verification_policy")
                if (
                    not isinstance(policy, Mapping)
                    or str(policy.get("aggregation_mode", ""))
                    != "additional_required_checks"
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_feature_attestation_not_required"
                    )
                roles = self._catalog_feature_roles_for_user(
                    principal.user_id, project, catalog, feature
                )
                feature_state = self._feature_verification_state_locked(
                    db, project.project_id, feature_id
                )
                current_verification_state = json.loads(
                    str(feature_state["verification_state_json"])
                )
                current_revision = int(
                    feature_state["verification_revision"]
                )
                package_entries = self._feature_package_entries_locked(
                    db,
                    catalog,
                    project.project_id,
                    feature_id,
                )
                if int(state["query_view_generation"]) < int(
                    state["source_generation"]
                ):
                    raise PublicProjectWorkStaleError(
                        "public_project_work_feature_projection_not_current"
                    )
                dependency_feature_statuses: dict[str, str] = {}
                for dependency_feature_id in feature.get(
                    "dependency_feature_ids", []
                ):
                    dependency_row = db.execute(
                        """SELECT progress_json FROM feature_progress_current
                           WHERE project_id=? AND feature_id=?""",
                        (project.project_id, dependency_feature_id),
                    ).fetchone()
                    if dependency_row is None:
                        raise PublicProjectWorkStaleError(
                            "public_project_work_dependency_projection_missing"
                        )
                    dependency_progress = json.loads(
                        str(dependency_row["progress_json"])
                    )
                    dependency_feature_statuses[
                        str(dependency_feature_id)
                    ] = str(dependency_progress["overall_status"])
                feature_input_digest = sha256_text(
                    _canonical_json(
                        _feature_delivery_input_material(
                            project_id=project.project_id,
                            feature=feature,
                            packages=package_entries,
                            dependency_feature_statuses=(
                                dependency_feature_statuses
                            ),
                        )
                    )
                )
                required_entries = [
                    entry
                    for entry in package_entries
                    if bool(entry["catalog"].get("required", True))
                ]
                all_required_done = (
                    bool(required_entries)
                    and all(
                        _formal_work_package_done(entry)
                        for entry in required_entries
                    )
                    and all(
                        status == "done"
                        for status in dependency_feature_statuses.values()
                    )
                )
            owners = set(policy.get("verification_owner_user_ids", []))
            required_role = str(policy.get("verification_role", ""))
            if principal.user_id not in owners and (
                not required_role or required_role not in roles
            ):
                raise PublicProjectWorkAuthorizationError(
                    "public_project_work_verification_role_not_authorized"
                )
            result_source = dict(value["result_source"])
            if str(result_source["source_kind"]) not in set(
                policy.get("authorized_result_sources", [])
            ):
                raise PublicProjectWorkAuthorizationError(
                    "public_project_work_verification_source_not_authorized"
                )
            expected_revision = int(value["expected_verification_revision"])
            if expected_revision != current_revision:
                raise PublicProjectWorkConflictError(
                    "public_project_work_verification_revision_conflict:"
                    f"{expected_revision}:{current_revision}"
                )
            action = str(value["attestation_action"])
            if action == "attest" and target_kind == "work_package":
                development = self._development_status_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
                if development != "ready_for_verification":
                    raise PublicProjectWorkConflictError(
                        "public_project_work_package_not_ready_for_verification"
                    )
            supplied_supersedes = str(value["supersedes_attestation_id"])
            supersedes = supplied_supersedes
            current_attestation_id = str(
                current_verification_state.get("attestation_id", "")
            )
            if supplied_supersedes:
                prior = db.execute(
                    """SELECT * FROM verification_attestations
                       WHERE attestation_id=? AND project_id=?
                         AND feature_id=? AND work_package_id=?""",
                    (
                        supplied_supersedes,
                        project.project_id,
                        feature_id,
                        work_package_id,
                    ),
                ).fetchone()
                if prior is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_superseded_attestation_not_found"
                    )
                if supplied_supersedes != current_attestation_id:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_superseded_attestation_not_current"
                    )
                if action == "withdraw" and str(
                    prior["attestor_user_id"]
                ) != principal.user_id:
                    raise PublicProjectWorkAuthorizationError(
                        "public_project_work_attestation_owner_mismatch"
                    )
                if action == "withdraw" and json.loads(
                    str(prior["delivery_subject_json"])
                ) != value["delivery_subject_selector"]:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_withdrawal_delivery_subject_mismatch"
                    )
            elif action == "attest":
                supersedes = current_attestation_id
            if action == "withdraw" and not supplied_supersedes:
                raise PublicProjectWorkConflictError(
                    "public_project_work_withdrawal_target_required"
                )
            required_checks = {
                str(item["check_id"])
                for item in policy.get("required_checks", [])
            }
            check_results = list(value["check_results"])
            if action == "attest":
                supplied_checks = {
                    str(item["check_id"]) for item in check_results
                }
                if supplied_checks != required_checks:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_required_checks_incomplete"
                    )
                subject = dict(value["delivery_subject_selector"])
                subject_policy = dict(policy["delivery_subject_policy"])
                if str(subject["subject_kind"]) not in set(
                    subject_policy["allowed_subject_kinds"]
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_delivery_subject_not_allowed"
                    )
                if subject_policy["require_subject_digest"] and not str(
                    subject["subject_digest"]
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_delivery_subject_digest_required"
                    )
                if target_kind == "work_package":
                    dependency_ids = [
                        str(dependency_id)
                        for dependency_id in work_package.get(
                            "dependency_work_package_ids", []
                        )
                    ]
                    if dependency_ids:
                        placeholders = ",".join(
                            "?" for _ in dependency_ids
                        )
                        dependency_rows = db.execute(
                            f"""SELECT work_package_id, status
                                FROM work_package_state
                                WHERE project_id=? AND work_package_id
                                      IN ({placeholders})""",
                            (project.project_id, *dependency_ids),
                        ).fetchall()
                        dependency_statuses = {
                            str(row["work_package_id"]): str(row["status"])
                            for row in dependency_rows
                        }
                        if any(
                            dependency_statuses.get(dependency_id)
                            != "done"
                            for dependency_id in dependency_ids
                        ):
                            raise PublicProjectWorkConflictError(
                                "public_project_work_package_dependencies_not_done"
                            )
                if target_kind == "feature" and not all_required_done:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_feature_not_ready_for_verification"
                    )
            next_revision = current_revision + 1
            all_passed = bool(check_results) and all(
                str(item["result"]) == "passed" for item in check_results
            )
            any_failed = any(
                str(item["result"]) == "failed" for item in check_results
            )
            if action == "withdraw":
                verification_status = "withdrawn"
                if target_kind == "work_package":
                    resulting_status = self._development_status_locked(
                        db,
                        project.project_id,
                        feature_id,
                        work_package_id,
                    )
                else:
                    resulting_status = (
                        "ready_for_verification"
                        if all_required_done
                        else _feature_underlying_status(package_entries)
                    )
            elif any_failed:
                verification_status = "failed"
                resulting_status = "verification_failed"
            elif all_passed:
                verification_status = "passed"
                resulting_status = "done"
            else:
                raise PublicProjectWorkConflictError(
                    "public_project_work_attestation_result_invalid"
                )
            resulting_state = {
                "target_kind": target_kind,
                "verification_revision": next_revision,
                "verification_status": verification_status,
                "attestation_id": observation_id,
                "attestor_user_id": principal.user_id,
                "attestation_action": action,
                "supersedes_attestation_id": supersedes,
                "check_results": _json_clone(check_results),
                "delivery_subject_selector": _json_clone(
                    value["delivery_subject_selector"]
                ),
                "result_source": _json_clone(result_source),
                "occurred_at": str(value["occurred_at"]),
                "verification_policy_basis": (
                    _verification_policy_basis(policy)
                ),
            }
            if target_kind == "work_package":
                assert work_state is not None
                resulting_state.update(
                    {
                        "work_package_status": resulting_status,
                        "covered_contribution_high_watermark": int(
                            work_state["contribution_high_watermark"]
                        ),
                        "covered_work_package_delivery_digest": (
                            sha256_text(
                                _canonical_json(
                                    _work_package_delivery_material(
                                        work_package
                                    )
                                )
                            )
                        ),
                    }
                )
            else:
                resulting_state.update(
                    {
                        "feature_status": resulting_status,
                        "covered_input_note_revision_set_digest": (
                            feature_input_digest
                        ),
                    }
                )
            accepted_at = now_iso()
            db.execute(
                """INSERT INTO verification_attestations(
                       attestation_id, payload_hash, project_id, feature_id,
                       work_package_id, verification_revision,
                       attestor_user_id, delivery_subject_json,
                       resulting_state_json
                   ) VALUES(?,?,?,?,?,?,?,?,?)""",
                (
                    observation_id,
                    payload_hash,
                    project.project_id,
                    feature_id,
                    work_package_id,
                    next_revision,
                    principal.user_id,
                    _canonical_json(value["delivery_subject_selector"]),
                    _canonical_json(resulting_state),
                ),
            )
            if target_kind == "work_package":
                db.execute(
                    """UPDATE work_package_state SET verification_revision=?,
                           verification_state_json=?, status=?, updated_at=?
                       WHERE project_id=? AND feature_id=? AND work_package_id=?""",
                    (
                        next_revision,
                        _canonical_json(resulting_state),
                        resulting_status,
                        accepted_at,
                        project.project_id,
                        feature_id,
                        work_package_id,
                    ),
                )
                changed_packages = (
                    self._recalculate_project_work_package_statuses_locked(
                        db,
                        project.project_id,
                        catalog,
                        changed_dependency_work_package_ids=(
                            work_package_id,
                        ),
                    )
                )
                resulting_status = str(
                    self._work_package_state_locked(
                        db,
                        project.project_id,
                        feature_id,
                        work_package_id,
                    )["status"]
                )
                resulting_state["work_package_status"] = resulting_status
                db.execute(
                    """UPDATE verification_attestations
                       SET resulting_state_json=? WHERE attestation_id=?""",
                    (_canonical_json(resulting_state), observation_id),
                )
                db.execute(
                    """UPDATE work_package_state
                       SET verification_state_json=?
                       WHERE project_id=? AND feature_id=?
                         AND work_package_id=?""",
                    (
                        _canonical_json(resulting_state),
                        project.project_id,
                        feature_id,
                        work_package_id,
                    ),
                )
                generation = self._next_source_generation_locked(db)
                db.execute(
                    """UPDATE project_state SET source_generation=?
                       WHERE project_id=?""",
                    (generation, project.project_id),
                )
                self._enqueue_projection_locked(db, generation)
                merge_unit_id = self._ensure_merge_unit_locked(
                    db,
                    project.project_id,
                    feature_id,
                    work_package_id,
                )
                for (
                    changed_feature_id,
                    changed_work_package_id,
                ) in sorted(
                    changed_packages.difference(
                        {(feature_id, work_package_id)}
                    )
                ):
                    self._ensure_merge_unit_locked(
                        db,
                        project.project_id,
                        changed_feature_id,
                        changed_work_package_id,
                    )
            else:
                db.execute(
                    """UPDATE feature_verification_state
                       SET verification_revision=?, verification_state_json=?
                       WHERE project_id=? AND feature_id=?""",
                    (
                        next_revision,
                        _canonical_json(resulting_state),
                        project.project_id,
                        feature_id,
                    ),
                )
                generation = self._next_source_generation_locked(db)
                db.execute(
                    """UPDATE project_state SET source_generation=?
                       WHERE project_id=?""",
                    (generation, project.project_id),
                )
                self._enqueue_projection_locked(db, generation)
                merge_unit_id = ""
            receipt = {
                "status": "accepted",
                "submission_id": observation_id,
                "observation_id": observation_id,
                "observation_kind": "verification_attestation",
                "target_kind": target_kind,
                "project_id": project.project_id,
                "feature_id": feature_id,
                "work_package_id": work_package_id,
                "catalog_revision": int(state["catalog_revision"]),
                "attestation_id": observation_id,
                "verification_revision": next_revision,
                "verification_status": verification_status,
                "merge_unit_id": merge_unit_id,
                "principal_user_id": principal.user_id,
                "completed_at": accepted_at,
            }
            receipt[
                "work_package_status"
                if target_kind == "work_package"
                else "feature_status"
            ] = resulting_status
            if application_command is not None:
                receipt = self._application_receipt(
                    project,
                    application_command,
                    receipt,
                    projection_pending=bool(merge_unit_id),
                )
            self._record_terminal_receipt_locked(
                db,
                receipt_id=receipt_id,
                payload_hash=receipt_payload_hash,
                principal=principal,
                receipt=receipt,
            )
        return receipt

    def _read_selected_context(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
        scope: GovernedScopeRecord,
        selector: Mapping[str, Any],
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
    ) -> dict[str, Any]:
        if (
            str(selector["governed_scope_ref"]) != scope.scope_ref
            or int(selector["acl_version"]) != int(scope.acl_version)
            or int(selector["lifecycle_epoch"])
            != int(scope.lifecycle_epoch)
        ):
            raise PublicProjectWorkStaleError(
                "public_project_work_selector_scope_stale"
            )
        _, document = self._current_formal_selector_document(
            project.project_id, selector
        )
        read_material = dict(document["read_material"])
        kind = str(selector["object_kind"])
        if kind == "catalog":
            with closing(self.store.connect()) as db:
                row = db.execute(
                    """SELECT catalog_json FROM catalog_revisions
                       WHERE project_id=? AND catalog_revision=?""",
                    (
                        project.project_id,
                        int(read_material["catalog_revision"]),
                    ),
                ).fetchone()
            if row is None:
                raise PublicProjectWorkStaleError(
                    "public_project_work_catalog_revision_missing"
                )
            catalog = json.loads(str(row["catalog_json"]))
            result = {
                "status": "readable_now",
                "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                "object_kind": "catalog",
                "project_id": project.project_id,
                "catalog_revision": int(catalog["catalog_revision"]),
                "exact_selector": _json_clone(selector),
                "content": _select_catalog_content(
                    catalog,
                    operation=operation,
                    query=query,
                    start_line=start_line,
                    line_count=line_count,
                ),
            }
        elif kind == "feature":
            progress = dict(read_material["progress"])
            progress["catalog_revision"] = int(
                selector["catalog_revision"]
            )
            result = {
                "status": "readable_now",
                "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                "object_kind": "feature",
                "project_id": project.project_id,
                "feature_id": selector["feature_id"],
                "catalog_revision": int(selector["catalog_revision"]),
                "feature_progress_revision": int(
                    selector["feature_progress_revision"]
                ),
                "exact_selector": _json_clone(selector),
                "content": progress,
            }
        elif not bool(read_material["note_available"]):
            work_package = dict(
                read_material["catalog_material"]["work_package"]
            )
            synthetic_state = dict(read_material["synthetic_state"])
            if (
                str(work_package.get("feature_id", ""))
                != str(selector["feature_id"])
                or str(work_package.get("work_package_id", ""))
                != str(selector["work_package_id"])
            ):
                raise PublicProjectWorkStaleError(
                    "public_project_work_package_material_invalid"
                )
            content = {
                "operation": "summary",
                "catalog_revision": int(selector["catalog_revision"]),
                "work_package": _json_clone(work_package),
                "work_package_state": {
                    "note_available": False,
                    "status": str(synthetic_state["status"]),
                    "review_state": str(synthetic_state["review_state"]),
                    "conflict_fields": _json_clone(
                        synthetic_state["conflict_fields"]
                    ),
                    "verification_state": _json_clone(
                        synthetic_state["verification_state"]
                    ),
                    "updated_at": str(synthetic_state["updated_at"]),
                },
            }
            result = {
                "status": "readable_now",
                "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                "object_kind": "work_package",
                "project_id": project.project_id,
                "feature_id": selector["feature_id"],
                "work_package_id": selector["work_package_id"],
                "catalog_revision": int(selector["catalog_revision"]),
                "work_package_status": str(synthetic_state["status"]),
                "exact_selector": _json_clone(selector),
                "content": content,
            }
        else:
            note = self._read_selected_note(
                principal, selector, read_material
            )
            content = str(note["content"])
            result = {
                **{
                    key: item
                    for key, item in note.items()
                    if key != "content"
                },
                "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                "object_kind": "work_package",
                "project_id": project.project_id,
                "feature_id": selector["feature_id"],
                "work_package_id": selector["work_package_id"],
                "catalog_revision": int(selector["catalog_revision"]),
                "work_package_status": str(
                    read_material["note_status"]
                ),
                "exact_selector": _json_clone(selector),
                "content": _select_note_content(
                    content,
                    operation=operation,
                    query=query,
                    start_line=start_line,
                    line_count=line_count,
                ),
            }

        _, post_scope = self._authorize_project(
            principal,
            project.project_id,
            action="read_project_work",
            expected_scope_ref=str(selector["governed_scope_ref"]),
            expected_acl_version=int(selector["acl_version"]),
            expected_lifecycle_epoch=int(selector["lifecycle_epoch"]),
        )
        if self._scope_read_fingerprint(scope) != self._scope_read_fingerprint(
            post_scope
        ):
            raise PublicProjectWorkStaleError(
                "public_project_work_selector_scope_changed"
            )
        self._current_formal_selector_document(
            project.project_id, selector
        )
        if kind == "work_package" and bool(
            read_material["note_available"]
        ):
            self._read_selected_note(principal, selector, read_material)
        if kind != "catalog":
            result.update(
                _submission_control_for_selector(
                    selector=selector,
                    verification_revision=int(
                        read_material["verification_revision"]
                    ),
                )
            )
        return result

    def _current_formal_selector_document(
        self,
        project_id: str,
        selector: Mapping[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            row = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
            if row is None:
                raise PublicProjectWorkStaleError(
                    "public_project_work_selector_project_state_missing"
                )
            state = _row_dict(row)
            generation = int(state["query_view_generation"])
            if (
                generation < 1
                or int(selector["query_view_generation"]) > generation
            ):
                raise PublicProjectWorkStaleError(
                    "public_project_work_selector_stale"
                )
            document = self.projection.read_document(
                generation=generation,
                project_id=project_id,
                object_kind=str(selector["object_kind"]),
                feature_id=str(selector["feature_id"]),
                work_package_id=str(selector["work_package_id"]),
            )
        current_selector = dict(document["selector"])
        if int(current_selector["query_view_generation"]) != generation:
            raise PublicProjectWorkConflictError(
                "public_project_work_formal_selector_generation_invalid"
            )
        ignored_fields = {"query_view_generation"}
        if str(selector["object_kind"]) != "catalog":
            ignored_fields.add("catalog_revision")
        provided_material = {
            key: item
            for key, item in selector.items()
            if key not in ignored_fields
        }
        current_material = {
            key: item
            for key, item in current_selector.items()
            if key not in ignored_fields
        }
        if provided_material != current_material:
            raise PublicProjectWorkStaleError(
                "public_project_work_selector_stale"
            )
        return state, document

    def _read_selected_note(
        self,
        principal: AuthenticatedPrincipal,
        selector: Mapping[str, Any],
        read_material: Mapping[str, Any],
    ) -> dict[str, Any]:
        try:
            return self.generated_repository.read_project_collective_revision(
                principal,
                canonical_resource_id=str(
                    selector["note_canonical_resource_id"]
                ),
                exact_revision=int(selector["note_revision"]),
                expected_content_hash=str(selector["note_content_hash"]),
                scope_ref=str(selector["governed_scope_ref"]),
                grant_id=str(read_material["note_grant_id"]),
            )
        except (GeneratedAssetConflictError, FileNotFoundError) as exc:
            raise PublicProjectWorkStaleError(str(exc)) from exc

    @staticmethod
    def _scope_read_fingerprint(
        scope: GovernedScopeRecord,
    ) -> tuple[str, int, int]:
        return (
            scope.scope_ref,
            int(scope.acl_version),
            int(scope.lifecycle_epoch),
        )

    def _selector_for_document(
        self,
        project_id: str,
        scope: GovernedScopeRecord,
        generation: int,
        document: Mapping[str, Any],
    ) -> dict[str, Any]:
        selector = validate_public_project_work_selector(
            document["selector"], expected_project_id=project_id
        )
        compact = dict(document["compact"])
        read_material = dict(document["read_material"])
        if (
            int(selector["query_view_generation"]) != int(generation)
            or str(selector["governed_scope_ref"]) != scope.scope_ref
            or int(selector["acl_version"]) != int(scope.acl_version)
            or int(selector["lifecycle_epoch"])
            != int(scope.lifecycle_epoch)
            or str(selector["object_kind"])
            != str(document["object_kind"])
            or str(selector["feature_id"])
            != str(document.get("feature_id", ""))
            or str(selector["work_package_id"])
            != str(document.get("work_package_id", ""))
            or int(selector["catalog_revision"])
            != int(compact["catalog_revision"])
            or (
                str(selector["object_kind"]) == "feature"
                and int(selector["feature_progress_revision"])
                != int(compact["feature_progress_revision"])
            )
            or (
                str(selector["object_kind"]) == "work_package"
                and int(selector["note_revision"])
                != int(compact["note_revision"])
            )
            or str(selector["object_read_digest"])
            != sha256_text(_canonical_json(read_material))
        ):
            raise PublicProjectWorkStaleError(
                "public_project_work_query_generation_stale"
            )
        return selector

    def _refresh_proposal_states(self, project_id: str) -> None:
        with self.store.transaction() as db:
            state = self._project_state_locked(db, project_id)
            self._refresh_proposal_states_locked(db, state)

    def _refresh_proposal_states_locked(
        self,
        db: sqlite3.Connection,
        state: sqlite3.Row,
    ) -> None:
        project_id = str(state["project_id"])
        current_catalog = json.loads(str(state["catalog_json"]))
        timestamp = now_iso()
        current_epoch = time.time()
        proposals = db.execute(
            """SELECT *
               FROM catalog_proposals WHERE project_id=? AND state='pending'""",
            (project_id,),
        ).fetchall()
        for proposal in proposals:
            next_state = ""
            if _timestamp_epoch(str(proposal["expires_at"])) <= current_epoch:
                next_state = "expired"
            elif _catalog_proposal_patch_is_no_op(
                current_catalog,
                json.loads(str(proposal["target_json"])),
                json.loads(str(proposal["patch_json"])),
            ):
                next_state = "no_op"
            elif not self._proposal_target_safe_locked(
                db,
                project_id,
                proposal,
                current_catalog=current_catalog,
            ):
                next_state = "superseded"
            if not next_state:
                continue
            proposal_id = str(proposal["proposal_id"])
            db.execute(
                """UPDATE catalog_proposals SET state=?, updated_at=?
                   WHERE proposal_id=? AND state='pending'""",
                (next_state, timestamp, proposal_id),
            )
            db.execute(
                """UPDATE pending_clarifications SET state=?, updated_at=?
                   WHERE source_proposal_id=? AND state='pending'""",
                (next_state, timestamp, proposal_id),
            )
        clarifications = db.execute(
            """SELECT clarification_id, expires_at
               FROM pending_clarifications
               WHERE project_id=? AND state='pending'""",
            (project_id,),
        ).fetchall()
        for clarification in clarifications:
            if (
                _timestamp_epoch(str(clarification["expires_at"]))
                > current_epoch
            ):
                continue
            db.execute(
                """UPDATE pending_clarifications SET state='expired',
                       updated_at=? WHERE clarification_id=?
                       AND state='pending'""",
                (timestamp, clarification["clarification_id"]),
            )

    @staticmethod
    def _proposal_target_safe_locked(
        db: sqlite3.Connection,
        project_id: str,
        proposal: Mapping[str, Any] | sqlite3.Row,
        *,
        current_catalog: Mapping[str, Any],
    ) -> bool:
        base_revision = int(proposal["base_catalog_revision"])
        base_row = db.execute(
            """SELECT catalog_json FROM catalog_revisions
               WHERE project_id=? AND catalog_revision=?""",
            (project_id, base_revision),
        ).fetchone()
        if base_row is None:
            return False
        base_catalog = json.loads(str(base_row["catalog_json"]))
        target = json.loads(str(proposal["target_json"]))
        proposal_kind = str(proposal["proposal_kind"])

        def item_for(
            catalog: Mapping[str, Any], selector: Mapping[str, Any]
        ) -> Mapping[str, Any] | None:
            kind = str(selector["target_kind"])
            if kind == "workstream":
                return _find_catalog_item(
                    catalog.get("workstreams", []),
                    "workstream_id",
                    str(selector["workstream_id"]),
                )
            if kind == "feature":
                return _find_catalog_item(
                    catalog.get("features", []),
                    "feature_id",
                    str(selector["feature_id"]),
                )
            return _find_catalog_item(
                catalog.get("work_packages", []),
                "work_package_id",
                str(selector["work_package_id"]),
                feature_id=str(selector["feature_id"]),
            )

        base_target = item_for(base_catalog, target)
        current_target = item_for(current_catalog, target)
        if base_target != current_target:
            return False
        if proposal_kind == "member_new_work_package" and (
            base_target is not None or current_target is not None
        ):
            return False
        if proposal_kind == "member_scope_change" and base_target is None:
            return False

        if proposal_kind in {
            "member_scope_change",
            "member_new_work_package",
        }:
            origin = json.loads(str(proposal["origin_selector_json"]))
            origin_target = {
                "target_kind": "work_package",
                "feature_id": str(origin["feature_id"]),
                "work_package_id": str(origin["work_package_id"]),
            }
            base_origin = item_for(base_catalog, origin_target)
            current_origin = item_for(current_catalog, origin_target)
            if base_origin is None or base_origin != current_origin:
                return False
            if proposal_kind == "member_scope_change" and (
                str(target["feature_id"]) != str(origin["feature_id"])
                or str(target["work_package_id"])
                != str(origin["work_package_id"])
            ):
                return False

        kind = str(target["target_kind"])
        if kind == "work_package":
            feature_id = str(target["feature_id"])
            base_parent = _find_catalog_item(
                base_catalog.get("features", []), "feature_id", feature_id
            )
            current_parent = _find_catalog_item(
                current_catalog.get("features", []), "feature_id", feature_id
            )
            if _catalog_parent_anchor(base_parent) != _catalog_parent_anchor(
                current_parent
            ):
                return False
        elif kind == "feature":
            workstream_id = str(target.get("workstream_id", ""))
            if workstream_id:
                base_parent = _find_catalog_item(
                    base_catalog.get("workstreams", []),
                    "workstream_id",
                    workstream_id,
                )
                current_parent = _find_catalog_item(
                    current_catalog.get("workstreams", []),
                    "workstream_id",
                    workstream_id,
                )
                if _catalog_parent_anchor(
                    base_parent
                ) != _catalog_parent_anchor(current_parent):
                    return False
        return True

    def _visible_pending_proposals(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
    ) -> list[dict[str, Any]]:
        self._refresh_proposal_states(project.project_id)
        with closing(self.store.connect()) as db:
            if self._is_maintainer(principal, project):
                rows = db.execute(
                    """SELECT * FROM catalog_proposals WHERE project_id=?
                       AND state='pending' ORDER BY created_at DESC LIMIT 50""",
                    (project.project_id,),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT * FROM catalog_proposals WHERE project_id=?
                       AND actor_user_id=? AND state='pending'
                       ORDER BY created_at DESC LIMIT 50""",
                    (project.project_id, principal.user_id),
                ).fetchall()
        return [
            {
                "proposal_id": str(row["proposal_id"]),
                "proposal_kind": str(row["proposal_kind"]),
                "origin_work_package_selector": json.loads(
                    str(row["origin_selector_json"])
                ),
                "actor_user_id": str(row["actor_user_id"]),
                "actor_project_role": str(row["actor_project_role"]),
                "base_catalog_revision": int(row["base_catalog_revision"]),
                "target": json.loads(str(row["target_json"])),
                "patch": json.loads(str(row["patch_json"])),
                "explicitness": str(row["explicitness"]),
                "source": json.loads(str(row["source_json"])),
                "expires_at": str(row["expires_at"]),
                "created_at": str(row["created_at"]),
            }
            for row in rows
        ]

    def _visible_pending_clarifications(
        self,
        principal: AuthenticatedPrincipal,
        project: ProjectRecord,
    ) -> list[dict[str, Any]]:
        if not self._is_maintainer(principal, project):
            return []
        self._refresh_proposal_states(project.project_id)
        with closing(self.store.connect()) as db:
            rows = db.execute(
                """SELECT * FROM pending_clarifications WHERE project_id=?
                   AND state='pending' ORDER BY updated_at DESC LIMIT 20""",
                (project.project_id,),
            ).fetchall()
        return [
            {
                "clarification_id": str(row["clarification_id"]),
                "target": json.loads(str(row["target_json"])),
                "question": str(row["question"]),
                "source_proposal_id": str(row["source_proposal_id"]),
                "expires_at": str(row["expires_at"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]

    def _participation_status(
        self,
        principal_user_id: str,
        project_id: str,
    ) -> dict[str, Any]:
        with closing(self.store.connect()) as db:
            row = db.execute(
                """SELECT * FROM participation_grants
                   WHERE project_id=? AND principal_user_id=?""",
                (project_id, principal_user_id),
            ).fetchone()
            project_state = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (project_id,),
            ).fetchone()
        if row is None:
            return {
                "project_id": project_id,
                "principal_user_id": principal_user_id,
                "participation_mode": "explicit_only",
                "allowed_attention_modes": [],
                "grant_revision": 0,
                "background_enabled": False,
                "scope_binding_current": True,
            }
        scope_current = bool(
            project_state
            and int(row["scope_acl_version"])
            == int(project_state["scope_acl_version"])
            and int(row["scope_lifecycle_epoch"])
            == int(project_state["scope_lifecycle_epoch"])
        )
        mode = str(row["participation_mode"])
        return {
            "project_id": project_id,
            "principal_user_id": principal_user_id,
            "participation_mode": mode,
            "allowed_attention_modes": json.loads(
                str(row["allowed_attention_modes_json"])
            ),
            "grant_revision": int(row["grant_revision"]),
            "background_enabled": mode == "background_contribution"
            and scope_current,
            "scope_binding_current": scope_current,
        }

    def _attention_items(
        self,
        principal_user_id: str,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        state = self.store.current_project_state(project.project_id)
        if state is None:
            return items
        with closing(self.store.connect()) as db:
            status_rows = db.execute(
                """SELECT feature_id, work_package_id, status, updated_at
                   FROM work_package_state WHERE project_id=?""",
                (project.project_id,),
            ).fetchall()
        state_by_package = {
            (str(row["feature_id"]), str(row["work_package_id"])): {
                "status": str(row["status"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in status_rows
        }
        for work_package in catalog.get("work_packages", []):
            roles = self._catalog_roles_for_user(
                principal_user_id, project, catalog, work_package
            )
            direct_roles = roles.difference({"maintainer"})
            if not direct_roles:
                continue
            lifecycle = str(
                work_package.get("business_lifecycle", "planned")
            )
            work_package_state = state_by_package.get(
                (
                    str(work_package["feature_id"]),
                    str(work_package["work_package_id"]),
                ),
                {"status": "not_started", "updated_at": ""},
            )
            work_package_status = str(work_package_state["status"])
            modes: set[str] = set()
            if roles.intersection(
                {
                    "primary_owner",
                    "contributor",
                    "reviewer",
                    "coordinator",
                    "maintainer",
                }
            ):
                modes.add("contribute")
            policy = work_package.get("verification_policy")
            if isinstance(policy, Mapping):
                if principal_user_id in set(
                    policy.get("verification_owner_user_ids", [])
                ) or str(policy.get("verification_role", "")) in roles:
                    modes.add("verify")
            if not modes:
                continue
            if work_package_status == "done" or lifecycle in {
                "cancelled",
                "superseded",
                "archived",
            }:
                attention_state = "cold"
            elif lifecycle == "paused":
                attention_state = "warm"
            else:
                attention_state = "hot"
            feature = _find_catalog_item(
                catalog.get("features", []),
                "feature_id",
                str(work_package["feature_id"]),
            ) or {}
            parent_lifecycle = str(
                feature.get("business_lifecycle", "planned")
            )
            if parent_lifecycle in {
                "cancelled",
                "superseded",
                "archived",
            }:
                attention_state = "cold"
            elif parent_lifecycle == "paused" and attention_state == "hot":
                attention_state = "warm"
            workstream = _find_catalog_item(
                catalog.get("workstreams", []),
                "workstream_id",
                str(feature.get("workstream_id", "")),
            ) or {}
            workstream_lifecycle = str(
                workstream.get("business_lifecycle", "planned")
            )
            if workstream_lifecycle in {
                "cancelled",
                "superseded",
                "archived",
            }:
                attention_state = "cold"
            elif (
                workstream_lifecycle == "paused"
                and attention_state == "hot"
            ):
                attention_state = "warm"
            items.append(
                {
                    "project_id": project.project_id,
                    "workstream_id": str(feature.get("workstream_id", "")),
                    "feature_id": str(work_package["feature_id"]),
                    "work_package_id": str(
                        work_package["work_package_id"]
                    ),
                    "title": str(work_package.get("title", "")),
                    "aliases": list(work_package.get("aliases", [])),
                    "roles": sorted(roles),
                    "planned_stage_ids": [
                        str(stage["stage_id"])
                        for stage in work_package.get("stages", [])
                    ],
                    "bound_document_refs": _json_clone(
                        work_package.get(
                            "bound_development_document_refs", []
                        )
                    ),
                    "attention_state": attention_state,
                    "attention_modes": sorted(modes),
                    "business_lifecycle": lifecycle,
                    "catalog_revision": int(catalog["catalog_revision"]),
                    "target_selector": {
                        "selector_version": (
                            PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION
                        ),
                        "project_id": project.project_id,
                        "governed_scope_ref": str(
                            state["governed_scope_ref"]
                        ),
                        "acl_version": int(state["scope_acl_version"]),
                        "lifecycle_epoch": int(
                            state["scope_lifecycle_epoch"]
                        ),
                        "catalog_revision": int(
                            catalog["catalog_revision"]
                        ),
                        "feature_id": str(work_package["feature_id"]),
                        "work_package_id": str(
                            work_package["work_package_id"]
                        ),
                    },
                    "_direct_role_priority": (
                        0 if roles.difference({"maintainer"}) else 1
                    ),
                    "_status_priority": {
                        "verification_failed": 0,
                        "blocked": 1,
                        "ready_for_verification": 2,
                        "in_progress": 3,
                        "not_started": 4,
                        "done": 5,
                    }.get(work_package_status, 6),
                    "_updated_at": str(
                        work_package_state["updated_at"]
                        or work_package.get("updated_at", "")
                    ),
                }
            )
        items.sort(
            key=lambda item: (
                str(item["_updated_at"]),
                str(item["feature_id"]),
                str(item["work_package_id"]),
            ),
            reverse=True,
        )
        attention_priority = {"hot": 0, "warm": 1, "cold": 2}
        items.sort(
            key=lambda item: (
                attention_priority[str(item["attention_state"])],
                int(item["_direct_role_priority"]),
                int(item["_status_priority"]),
            )
        )
        if len(items) > 500:
            raise PublicProjectWorkAttentionOverflowError(
                "public_project_work_attention_set_exceeds_limit"
            )
        return [
            {
                key: value
                for key, value in item.items()
                if not str(key).startswith("_")
            }
            for item in items
        ]

    def _upsert_clarification_locked(
        self,
        db: sqlite3.Connection,
        project_id: str,
        target: Mapping[str, Any],
        question: str,
        expires_at: str,
        *,
        source_proposal_id: str,
    ) -> str:
        target_key = _catalog_target_key(target)
        identity = sha256_text(
            _canonical_json(
                {
                    "project_id": project_id,
                    "target_key": target_key,
                    "question": question,
                }
            )
        ).split(":", 1)[1][:32]
        clarification_id = f"pwpclar-{identity}"
        timestamp = now_iso()
        db.execute(
            """INSERT INTO pending_clarifications(
                   clarification_id, project_id, target_key, target_json,
                   question, source_proposal_id, state, expires_at,
                   updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?)
               ON CONFLICT(clarification_id) DO UPDATE SET
                   source_proposal_id=excluded.source_proposal_id,
                   state='pending', expires_at=excluded.expires_at,
                   updated_at=excluded.updated_at""",
            (
                clarification_id,
                project_id,
                target_key,
                _canonical_json(target),
                question,
                source_proposal_id,
                "pending",
                expires_at,
                timestamp,
            ),
        )
        return clarification_id

    def _next_source_generation_locked(
        self, db: sqlite3.Connection
    ) -> int:
        db.execute(
            "INSERT OR IGNORE INTO control_meta(key,value) VALUES('source_generation','0')"
        )
        current = int(
            db.execute(
                "SELECT value FROM control_meta WHERE key='source_generation'"
            ).fetchone()["value"]
        )
        generation = current + 1
        db.execute(
            "UPDATE control_meta SET value=? WHERE key='source_generation'",
            (str(generation),),
        )
        return generation

    @staticmethod
    def _enqueue_projection_locked(
        db: sqlite3.Connection, generation: int
    ) -> None:
        db.execute(
            """INSERT OR IGNORE INTO projection_jobs(
                   source_generation, state, lease_token,
                   lease_expires_at_epoch
               ) VALUES(?,?,?,?)""",
            (int(generation), "pending", "", 0.0),
        )

    def _claim_merge_units(self, limit: int) -> list[dict[str, Any]]:
        claimed: list[dict[str, Any]] = []
        current_epoch = time.time()
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT * FROM merge_units
                   WHERE state IN ('pending','retryable')
                      OR (state='leased' AND lease_expires_at_epoch<=?)
                   ORDER BY created_at, merge_unit_id LIMIT ?""",
                (current_epoch, max(1, min(int(limit), 100))),
            ).fetchall()
            for row in rows:
                token = uuid.uuid4().hex
                updated = db.execute(
                    """UPDATE merge_units SET state='leased', lease_token=?,
                           lease_expires_at_epoch=? WHERE merge_unit_id=? AND
                           (state IN ('pending','retryable') OR
                            (state='leased' AND lease_expires_at_epoch<=?))""",
                    (
                        token,
                        current_epoch + PUBLIC_PROJECT_WORK_MERGE_LEASE_SECONDS,
                        row["merge_unit_id"],
                        current_epoch,
                    ),
                )
                if updated.rowcount:
                    claimed.append(
                        {
                            **_row_dict(row),
                            "state": "leased",
                            "lease_token": token,
                            "lease_expires_at_epoch": current_epoch
                            + PUBLIC_PROJECT_WORK_MERGE_LEASE_SECONDS,
                        }
                    )
        return claimed

    def _process_merge_unit(self, item: Mapping[str, Any]) -> dict[str, Any]:
        merge = dict(item)
        merge_unit_id = str(merge["merge_unit_id"])
        input_digest = str(merge["input_revision_set_digest"])
        existing = self.store.terminal_receipt(
            merge_unit_id, payload_hash=input_digest
        )
        if existing is not None:
            return existing
        authority_result = self._reconcile_merge_authority(merge)
        if authority_result is not None:
            return authority_result
        snapshot = self._load_merge_snapshot(merge)
        self._mark_generated_commit_started(merge)
        merge["generated_commit_started"] = 1
        manifest_fields = dict(snapshot["manifest_fields"])
        generated_receipt = (
            self.generated_repository.commit_project_collective_revision(
                merge_unit_id=merge_unit_id,
                input_revision_set_digest=input_digest,
                canonical_resource_id=str(merge["canonical_resource_id"]),
                project_id=str(merge["project_id"]),
                feature_id=str(merge["feature_id"]),
                work_package_id=str(merge["work_package_id"]),
                catalog_revision=int(merge["catalog_revision"]),
                governed_scope_ref=str(merge["governed_scope_ref"]),
                scope_acl_version=int(merge["scope_acl_version"]),
                scope_lifecycle_epoch=int(
                    merge["scope_lifecycle_epoch"]
                ),
                access_principals=json.loads(
                    str(merge["access_principals_json"])
                ),
                expected_canonical_revision=int(
                    merge["generated_base_note_revision"]
                ),
                expected_canonical_content_hash=str(
                    merge["generated_base_note_content_hash"]
                ),
                content=str(snapshot["content"]),
                manifest_fields=manifest_fields,
                receipt_context={
                    "work_package_status": str(
                        merge["frozen_work_package_status"]
                    ),
                    "verification_revision": int(
                        merge["verification_revision"]
                    ),
                    "contribution_high_watermark": int(
                        merge["contribution_high_watermark"]
                    ),
                    "note_review_state": str(
                        manifest_fields["review_state"]
                    ),
                    "note_conflict_fields": [
                        str(value)
                        for value in manifest_fields["conflict_fields"]
                    ],
                },
            )
        )
        return self._finalize_merge_unit(merge, generated_receipt, snapshot)

    def _merge_authority_locked(
        self, item: Mapping[str, Any]
    ) -> tuple[
        ProjectRecord | None,
        GovernedScopeRecord | None,
        dict[str, Any] | None,
        str,
    ]:
        try:
            project = self._require_project(str(item["project_id"]))
        except FileNotFoundError:
            return None, None, None, "project_not_found"
        if project.governance_state != "public" or project.status != "active":
            return project, None, None, "project_not_active"
        scope = self.scope_directory.get_governed_scope(
            GovernedScopeProjector.project_scope_ref(project.project_id)
        )
        if (
            scope is None
            or scope.scope_type != "project"
            or scope.subject_id != project.project_id
        ):
            return project, scope, None, "scope_not_projected"
        if scope.lifecycle_status != "active":
            return project, scope, None, "scope_not_active"
        self._ensure_project_state(project, scope)
        with closing(self.store.connect()) as db:
            row = db.execute(
                "SELECT * FROM project_state WHERE project_id=?",
                (item["project_id"],),
            ).fetchone()
        if row is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_merge_project_state_missing"
            )
        return project, scope, _row_dict(row), ""

    @staticmethod
    def _merge_binding_matches(
        binding: Mapping[str, Any], item: Mapping[str, Any]
    ) -> bool:
        return (
            str(binding["governed_scope_ref"])
            == str(item["governed_scope_ref"])
            and int(binding["scope_acl_version"])
            == int(item["scope_acl_version"])
            and int(binding["scope_lifecycle_epoch"])
            == int(item["scope_lifecycle_epoch"])
            and str(binding["access_principals_json"])
            == str(item["access_principals_json"])
        )

    def _park_merge_without_authority(
        self, item: Mapping[str, Any], reason: str
    ) -> dict[str, Any]:
        target_state = (
            "suspended"
            if bool(int(item["generated_commit_started"]))
            else "superseded"
        )
        with self.store.transaction() as db:
            updated = db.execute(
                """UPDATE merge_units SET state=?, lease_token='',
                       lease_expires_at_epoch=0
                   WHERE merge_unit_id=? AND state='leased'
                     AND lease_token=?""",
                (
                    target_state,
                    item["merge_unit_id"],
                    item["lease_token"],
                ),
            )
        if not updated.rowcount:
            raise PublicProjectWorkConflictError(
                "public_project_work_merge_lease_lost"
            )
        return {
            "status": target_state,
            "merge_unit_id": str(item["merge_unit_id"]),
            "replacement_merge_unit_id": "",
            "reason": reason,
        }

    def _reconcile_merge_authority(
        self, item: Mapping[str, Any]
    ) -> dict[str, Any] | None:
        with self.scope_directory.store.lock():
            _project, _scope, current, reason = (
                self._merge_authority_locked(item)
            )
            if reason:
                return self._park_merge_without_authority(item, reason)
            assert current is not None
            if self._merge_binding_matches(current, item):
                return None
            current_binding = dict(current)

        recovered_base: dict[str, Any] | None = None
        if bool(int(item["generated_commit_started"])):
            recovered_base = (
                self.generated_repository.recover_project_collective_generated_base(
                    merge_unit_id=str(item["merge_unit_id"]),
                    input_revision_set_digest=str(
                        item["input_revision_set_digest"]
                    ),
                    canonical_resource_id=str(item["canonical_resource_id"]),
                    project_id=str(item["project_id"]),
                    feature_id=str(item["feature_id"]),
                    work_package_id=str(item["work_package_id"]),
                    expected_catalog_revision=int(item["catalog_revision"]),
                    expected_previous_revision=int(
                        item["generated_base_note_revision"]
                    ),
                    expected_previous_content_hash=str(
                        item["generated_base_note_content_hash"]
                    ),
                    committed_scope_ref=str(item["governed_scope_ref"]),
                    committed_scope_acl_version=int(
                        item["scope_acl_version"]
                    ),
                    committed_scope_lifecycle_epoch=int(
                        item["scope_lifecycle_epoch"]
                    ),
                    committed_access_principals=json.loads(
                        str(item["access_principals_json"])
                    ),
                    current_scope_ref=str(
                        current_binding["governed_scope_ref"]
                    ),
                    current_scope_acl_version=int(
                        current_binding["scope_acl_version"]
                    ),
                    current_scope_lifecycle_epoch=int(
                        current_binding["scope_lifecycle_epoch"]
                    ),
                    current_access_principals=json.loads(
                        str(current_binding["access_principals_json"])
                    ),
                )
            )

        with self.scope_directory.store.lock():
            _project, _scope, confirmed, reason = (
                self._merge_authority_locked(item)
            )
            if reason:
                return self._park_merge_without_authority(item, reason)
            assert confirmed is not None
            if not self._merge_binding_matches(confirmed, current_binding):
                raise PublicProjectWorkStaleError(
                    "public_project_work_merge_scope_changed_during_recovery"
                )
            if self._merge_binding_matches(confirmed, item):
                return None
            with self.store.transaction() as db:
                row = db.execute(
                    "SELECT * FROM merge_units WHERE merge_unit_id=?",
                    (item["merge_unit_id"],),
                ).fetchone()
                if (
                    row is None
                    or str(row["state"]) != "leased"
                    or str(row["lease_token"]) != str(item["lease_token"])
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_merge_lease_lost"
                    )
                db.execute(
                    """UPDATE merge_units SET state='superseded',
                           lease_token='', lease_expires_at_epoch=0
                       WHERE merge_unit_id=?""",
                    (item["merge_unit_id"],),
                )
                replacement = self._ensure_merge_unit_locked(
                    db,
                    str(item["project_id"]),
                    str(item["feature_id"]),
                    str(item["work_package_id"]),
                    generated_base_note_revision=(
                        int(recovered_base["generated_base_note_revision"])
                        if recovered_base is not None
                        else None
                    ),
                    generated_base_note_content_hash=(
                        str(
                            recovered_base[
                                "generated_base_note_content_hash"
                            ]
                        )
                        if recovered_base is not None
                        else None
                    ),
                )
        return {
            "status": "superseded",
            "merge_unit_id": str(item["merge_unit_id"]),
            "replacement_merge_unit_id": replacement,
            "reason": "scope_binding_advanced",
        }

    def _mark_generated_commit_started(
        self, item: Mapping[str, Any]
    ) -> None:
        with self.store.transaction() as db:
            updated = db.execute(
                """UPDATE merge_units SET generated_commit_started=1
                   WHERE merge_unit_id=? AND state='leased'
                     AND lease_token=?""",
                (item["merge_unit_id"], item["lease_token"]),
            )
        if not updated.rowcount:
            raise PublicProjectWorkConflictError(
                "public_project_work_merge_lease_lost"
            )

    def _mark_merge_retryable(
        self,
        merge_unit_id: str,
        lease_token: str,
    ) -> None:
        with self.store.transaction() as db:
            db.execute(
                """UPDATE merge_units SET state='retryable', lease_token='',
                       lease_expires_at_epoch=0
                   WHERE merge_unit_id=? AND state='leased' AND lease_token=?""",
                (merge_unit_id, lease_token),
            )

    def _reconcile_projection_files(self) -> dict[str, Any]:
        with self.store.transaction() as db:
            rows = db.execute(
                """SELECT DISTINCT query_view_generation
                   FROM project_state
                   WHERE query_view_generation>0"""
            ).fetchall()
            retained_generations = {
                int(row["query_view_generation"]) for row in rows
            }
            official_generation = max(retained_generations, default=0)
            return self.projection.reconcile(
                official_generation=official_generation,
                retained_generations=retained_generations,
            )

    def _ensure_projection_index_current(self, generation: int) -> None:
        generation = int(generation)
        if generation < 1:
            return
        try:
            self.projection.generation_state(generation)
            return
        except Exception:
            pass
        lock_path = self.projection.root / "projection-format-rebuild.lock"
        with process_file_lock(lock_path, timeout=30.0):
            try:
                self.projection.generation_state(generation)
                return
            except Exception:
                self.projection.generation_db_path(generation).unlink(
                    missing_ok=True
                )
            snapshot = self._build_projection_snapshot(generation)
            index_state, staged_db = self.projection.build(
                generation, snapshot["documents"]
            )
            self.projection.install_generation(index_state, staged_db)

    def _reconcile_projection_files_best_effort(self) -> None:
        try:
            self._reconcile_projection_files()
        except Exception:
            return

    def _process_projection_once(self) -> dict[str, Any]:
        current_epoch = time.time()
        claim_result: dict[str, Any] | None = None
        with self.store.transaction() as db:
            row = db.execute(
                """SELECT * FROM projection_jobs
                   WHERE state IN ('pending','retryable')
                      OR (state='leased' AND lease_expires_at_epoch<=?)
                   ORDER BY source_generation DESC LIMIT 1""",
                (current_epoch,),
            ).fetchone()
            if row is None:
                generation_row = db.execute(
                    """SELECT COALESCE(MAX(source_generation),0) AS source_generation,
                              COALESCE(MAX(query_view_generation),0)
                                  AS query_view_generation
                       FROM project_state"""
                ).fetchone()
                leased = int(
                    db.execute(
                        """SELECT COUNT(*) FROM projection_jobs
                           WHERE state='leased'"""
                    ).fetchone()[0]
                )
                source_generation = int(
                    generation_row["source_generation"]
                )
                query_view_generation = int(
                    generation_row["query_view_generation"]
                )
                if leased or query_view_generation < source_generation:
                    claim_result = {
                        "status": "pending",
                        "source_generation": source_generation,
                        "query_view_generation": query_view_generation,
                        "leased_workers": leased,
                    }
                else:
                    claim_result = {"status": "idle"}
            else:
                generation = int(row["source_generation"])
                lease_token = uuid.uuid4().hex
                updated = db.execute(
                    """UPDATE projection_jobs SET state='leased', lease_token=?,
                           lease_expires_at_epoch=? WHERE source_generation=? AND
                           (state IN ('pending','retryable') OR
                            (state='leased' AND lease_expires_at_epoch<=?))""",
                    (
                        lease_token,
                        current_epoch
                        + PUBLIC_PROJECT_WORK_PROJECTION_LEASE_SECONDS,
                        generation,
                        current_epoch,
                    ),
                )
                if not updated.rowcount:
                    claim_result = {"status": "idle"}
        if claim_result is not None:
            self._reconcile_projection_files_best_effort()
            return claim_result
        try:
            projection = self._build_projection_snapshot(generation)
            index_state, staged_db = self.projection.build(
                generation, projection["documents"]
            )
            with self.store.transaction() as db:
                lease = db.execute(
                    "SELECT * FROM projection_jobs WHERE source_generation=?",
                    (generation,),
                ).fetchone()
                if (
                    lease is None
                    or str(lease["state"]) != "leased"
                    or str(lease["lease_token"]) != lease_token
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_projection_lease_lost"
                    )
                committed_generation = int(
                    db.execute(
                        """SELECT COALESCE(MAX(query_view_generation),0)
                                  AS query_view_generation
                           FROM project_state"""
                    ).fetchone()["query_view_generation"]
                )
                if generation < committed_generation:
                    raise PublicProjectWorkStaleError(
                        "public_project_work_projection_generation_regression"
                    )
                index_state = self.projection.install_generation(
                    index_state, staged_db
                )
                for feature in projection["features"]:
                    db.execute(
                        """INSERT INTO feature_progress_current(
                               project_id, feature_id,
                               feature_progress_revision, catalog_revision,
                               input_note_revision_set_digest, progress_json,
                               source_generation
                           ) VALUES(?,?,?,?,?,?,?)
                           ON CONFLICT(project_id,feature_id) DO UPDATE SET
                               feature_progress_revision=excluded.feature_progress_revision,
                               catalog_revision=excluded.catalog_revision,
                               input_note_revision_set_digest=excluded.input_note_revision_set_digest,
                               progress_json=excluded.progress_json,
                               source_generation=excluded.source_generation
                           WHERE excluded.source_generation
                                 >= feature_progress_current.source_generation""",
                        (
                            feature["project_id"],
                            feature["feature_id"],
                            feature["feature_progress_revision"],
                            feature["catalog_revision"],
                            feature["input_note_revision_set_digest"],
                            _canonical_json(feature["progress"]),
                            generation,
                        ),
                    )
                db.execute(
                    """UPDATE project_state SET query_view_generation=?
                       WHERE source_generation<=?
                         AND query_view_generation<?""",
                    (generation, generation, generation),
                )
                db.execute(
                    "DELETE FROM projection_jobs WHERE source_generation<=?",
                    (generation,),
                )
            self._reconcile_projection_files_best_effort()
            return {
                "status": "committed",
                "query_view_generation": generation,
                "document_count": int(index_state["document_count"]),
                "generation_digest": str(index_state["generation_digest"]),
            }
        except Exception:
            if "staged_db" in locals():
                staged_db.unlink(missing_ok=True)
                generation_root = staged_db.parent
                if generation_root.is_dir() and not any(
                    generation_root.iterdir()
                ):
                    generation_root.rmdir()
                generation_parent = generation_root.parent
                if generation_parent.is_dir() and not any(
                    generation_parent.iterdir()
                ):
                    generation_parent.rmdir()
            with self.store.transaction() as db:
                db.execute(
                    """UPDATE projection_jobs SET state='retryable',
                           lease_token='', lease_expires_at_epoch=0
                       WHERE source_generation=?
                           AND lease_token=?""",
                    (generation, lease_token),
                )
            raise

    @staticmethod
    def _project_state_locked(
        db: sqlite3.Connection, project_id: str
    ) -> sqlite3.Row:
        row = db.execute(
            "SELECT * FROM project_state WHERE project_id=?", (project_id,)
        ).fetchone()
        if row is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_project_state_missing"
            )
        return row

    @staticmethod
    def _work_package_state_locked(
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
    ) -> sqlite3.Row:
        row = db.execute(
            """SELECT * FROM work_package_state WHERE project_id=?
               AND feature_id=? AND work_package_id=?""",
            (project_id, feature_id, work_package_id),
        ).fetchone()
        if row is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_package_state_missing"
            )
        return row

    @staticmethod
    def _feature_verification_state_locked(
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
    ) -> sqlite3.Row:
        row = db.execute(
            """SELECT * FROM feature_verification_state
               WHERE project_id=? AND feature_id=?""",
            (project_id, feature_id),
        ).fetchone()
        if row is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_feature_verification_state_missing"
            )
        return row

    @staticmethod
    def _application_receipt(
        project: ProjectRecord,
        command: Mapping[str, Any],
        business_result: Mapping[str, Any],
        *,
        projection_pending: bool,
        status: str | None = None,
        base_revision: int | None = None,
        committed_revision: int | None = None,
        object_mappings: Sequence[Mapping[str, Any]] = (),
        pending_clarifications: Sequence[Mapping[str, Any]] = (),
        field_errors: Sequence[Mapping[str, Any]] = (),
        allowed_next_actions: Sequence[str] = ("query_project_work",),
    ) -> dict[str, Any]:
        raw_status = str(business_result.get("status", "committed"))
        normalized_status = status or (
            "no_op" if raw_status in {"no_change", "no_op"} else "committed"
        )
        if base_revision is None:
            if "expected_catalog_revision" in command:
                base_revision = int(command["expected_catalog_revision"])
            elif "expected_verification_revision" in command:
                base_revision = int(command["expected_verification_revision"])
            elif "expected_grant_revision" in command:
                base_revision = int(command["expected_grant_revision"])
            else:
                base_revision = int(command.get("catalog_revision", 0))
        if committed_revision is None:
            if "ledger_revision" in business_result:
                committed_revision = int(business_result["ledger_revision"])
            elif "verification_revision" in business_result:
                committed_revision = int(
                    business_result["verification_revision"]
                )
            elif "grant_revision" in business_result:
                committed_revision = int(business_result["grant_revision"])
            else:
                committed_revision = int(
                    business_result.get("catalog_revision", base_revision)
                )
        return {
            "receipt_schema": PUBLIC_PROJECT_WORK_APPLICATION_RECEIPT_SCHEMA,
            "status": normalized_status,
            "command_id": str(command["command_id"]),
            "payload_digest": str(command["payload_hash"]),
            "project": {
                "project_id": project.project_id,
                "display_name": project.display_name,
            },
            "base_revision": int(base_revision),
            "committed_revision": int(committed_revision),
            "normalized_business_result": _json_clone(business_result),
            "created_or_updated_object_mappings": [
                _json_clone(item) for item in object_mappings
            ],
            "pending_clarifications": [
                _json_clone(item) for item in pending_clarifications
            ],
            "field_errors": [_json_clone(item) for item in field_errors],
            "projection_status": (
                "pending" if projection_pending else "ready"
            ),
            "allowed_next_actions": [str(item) for item in allowed_next_actions],
            "completed_at": str(
                business_result.get("completed_at", now_iso())
            ),
        }

    @staticmethod
    def _observation_receipt_locked(
        db: sqlite3.Connection,
        observation_id: str,
        payload_hash: str,
        *,
        principal_user_id: str,
    ) -> dict[str, Any] | None:
        row = db.execute(
            """SELECT payload_hash, principal_user_id, receipt_json
               FROM terminal_receipts
               WHERE receipt_id=?""",
            (observation_id,),
        ).fetchone()
        if row is None:
            return None
        if str(row["principal_user_id"]) != principal_user_id:
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_observation_actor_mismatch"
            )
        if str(row["payload_hash"]) != payload_hash:
            raise PublicProjectWorkConflictError(
                "public_project_work_observation_payload_conflict"
            )
        return json.loads(str(row["receipt_json"]))

    @staticmethod
    def _record_observation_and_receipt_locked(
        db: sqlite3.Connection,
        observation: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
        receipt: Mapping[str, Any],
    ) -> None:
        PublicProjectWorkService._record_terminal_receipt_locked(
            db,
            receipt_id=str(observation["observation_id"]),
            payload_hash=str(observation["payload_hash"]),
            principal=principal,
            receipt=receipt,
        )

    @staticmethod
    def _record_terminal_receipt_locked(
        db: sqlite3.Connection,
        *,
        receipt_id: str,
        payload_hash: str,
        principal: AuthenticatedPrincipal,
        receipt: Mapping[str, Any],
    ) -> None:
        db.execute(
            """INSERT INTO terminal_receipts(
                   receipt_id, payload_hash, principal_user_id, receipt_json
               ) VALUES(?,?,?,?)""",
            (
                receipt_id,
                payload_hash,
                principal.user_id,
                _canonical_json(receipt),
            ),
        )

    def _validate_target_selector_locked(
        self,
        state: sqlite3.Row,
        observation: Mapping[str, Any],
        target: Mapping[str, Any],
    ) -> dict[str, Any]:
        expected = {
            "project_id": str(state["project_id"]),
            "governed_scope_ref": str(state["governed_scope_ref"]),
            "acl_version": int(state["scope_acl_version"]),
            "lifecycle_epoch": int(state["scope_lifecycle_epoch"]),
            "catalog_revision": int(state["catalog_revision"]),
        }
        if (
            str(observation["project_id"]) != expected["project_id"]
            or int(observation["catalog_revision"])
            != expected["catalog_revision"]
            or any(target[field] != item for field, item in expected.items())
        ):
            raise PublicProjectWorkStaleError(
                "public_project_work_target_selector_stale"
            )
        return json.loads(str(state["catalog_json"]))

    def _apply_catalog_patch_material(
        self,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
        target: Mapping[str, Any],
        patch: Mapping[str, Any],
        *,
        application_defaults: Mapping[str, Any] | None = None,
    ) -> tuple[dict[str, Any], set[tuple[str, str]]]:
        result = _json_clone(catalog)
        kind = str(target["target_kind"])
        collection_name = {
            "workstream": "workstreams",
            "feature": "features",
            "work_package": "work_packages",
        }[kind]
        id_field = {
            "workstream": "workstream_id",
            "feature": "feature_id",
            "work_package": "work_package_id",
        }[kind]
        identity = str(target[id_field])
        collection = list(result.get(collection_name, []))
        existing_index = next(
            (
                index
                for index, item in enumerate(collection)
                if str(item.get(id_field, "")) == identity
                and (
                    kind != "work_package"
                    or str(item.get("feature_id", ""))
                    == str(target["feature_id"])
                )
            ),
            None,
        )
        if patch["change_kind"] == "patch" and existing_index is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_catalog_patch_target_missing"
            )
        if existing_index is None:
            item = _new_catalog_item(kind, target)
            item.update(_json_clone(application_defaults or {}))
        else:
            item = _json_clone(collection[existing_index])
        fields = _json_clone(patch["set_fields"])
        if kind == "feature":
            target_workstream = str(target.get("workstream_id", ""))
            supplied_workstream = str(fields.get("workstream_id", ""))
            if target_workstream and supplied_workstream and (
                target_workstream != supplied_workstream
            ):
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_workstream_conflict"
                )
            if target_workstream and "workstream_id" not in fields:
                fields["workstream_id"] = target_workstream
        item.update(fields)
        item[id_field] = identity
        if kind == "work_package":
            item["feature_id"] = str(target["feature_id"])
        item["updated_at"] = now_iso()
        if existing_index is None:
            collection.append(item)
        else:
            collection[existing_index] = item
        collection.sort(
            key=lambda value: (
                str(value.get("feature_id", "")),
                str(value.get(id_field, "")),
            )
        )
        result[collection_name] = collection
        affected: set[tuple[str, str]] = set()
        if kind == "work_package":
            affected.add(
                (str(item["feature_id"]), str(item["work_package_id"]))
            )
        elif kind == "feature":
            affected.update(
                (
                    str(value["feature_id"]),
                    str(value["work_package_id"]),
                )
                for value in result.get("work_packages", [])
                if str(value["feature_id"]) == identity
            )
        return result, affected

    def _validate_complete_catalog(
        self,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
    ) -> None:
        for feature in catalog.get("features", []):
            if str(feature["feature_id"]) in {
                str(value)
                for value in feature.get("dependency_feature_ids", [])
            }:
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_self_dependency"
                )
        for work_package in catalog.get("work_packages", []):
            if str(work_package["work_package_id"]) in {
                str(value)
                for value in work_package.get(
                    "dependency_work_package_ids", []
                )
            }:
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_self_dependency"
                )
        for kind, collection_name in (
            ("workstream", "workstreams"),
            ("feature", "features"),
            ("work_package", "work_packages"),
        ):
            for item in catalog.get(collection_name, []):
                self._validate_catalog_item(project, catalog, kind, item)
        self._validate_resultant_catalog(catalog)

    @staticmethod
    def _ensure_catalog_state_rows_locked(
        db: sqlite3.Connection,
        project_id: str,
        catalog: Mapping[str, Any],
    ) -> None:
        for feature in catalog.get("features", []):
            db.execute(
                """INSERT OR IGNORE INTO feature_verification_state(
                       project_id, feature_id, verification_revision,
                       verification_state_json
                   ) VALUES(?,?,0,'{}')""",
                (project_id, str(feature["feature_id"])),
            )
        for work_package in catalog.get("work_packages", []):
            feature_id = str(work_package["feature_id"])
            work_package_id = str(work_package["work_package_id"])
            existing = db.execute(
                """SELECT canonical_resource_id FROM work_package_state
                   WHERE project_id=? AND feature_id=? AND work_package_id=?""",
                (project_id, feature_id, work_package_id),
            ).fetchone()
            if existing is not None:
                continue
            canonical_resource_id = (
                "pwpnote-"
                + sha256_text(
                    f"{project_id}\n{feature_id}\n{work_package_id}"
                )[7:39]
            )
            db.execute(
                """INSERT INTO work_package_state(
                       project_id, feature_id, work_package_id,
                       canonical_resource_id, note_revision,
                       note_content_hash, note_grant_id,
                       note_verification_revision,
                       note_contribution_high_watermark,
                       contribution_high_watermark, verification_revision,
                       verification_state_json, status, note_status,
                       note_review_state, note_conflict_fields_json,
                       last_input_revision_set_digest, updated_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    project_id,
                    feature_id,
                    work_package_id,
                    canonical_resource_id,
                    0,
                    "",
                    "",
                    0,
                    0,
                    0,
                    0,
                    _canonical_json({}),
                    "not_started",
                    "not_started",
                    "current",
                    _canonical_json([]),
                    "",
                    now_iso(),
                ),
            )

    @staticmethod
    def _validate_resultant_catalog(catalog: Mapping[str, Any]) -> None:
        work_package_feature_ids = {
            str(item.get("feature_id", ""))
            for item in catalog.get("work_packages", [])
        }
        for feature in catalog.get("features", []):
            feature_id = str(feature.get("feature_id", ""))
            if not str(feature.get("goal_and_boundary", "")).strip():
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_goal_and_boundary_required"
                )
            if (
                str(feature.get("business_lifecycle", "planned")) == "active"
                and not str(
                    feature.get("primary_owner_user_id", "")
                ).strip()
                and feature_id not in work_package_feature_ids
            ):
                raise PublicProjectWorkConflictError(
                    "public_project_work_active_feature_owner_or_work_package_required"
                )
        for work_package in catalog.get("work_packages", []):
            if not str(
                work_package.get("goal_and_boundary", "")
            ).strip():
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_goal_and_boundary_required"
                )
            if not str(
                work_package.get("primary_owner_user_id", "")
            ).strip():
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_primary_owner_required"
                )

    def _validate_catalog_item(
        self,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
        kind: str,
        item: Mapping[str, Any],
    ) -> None:
        if kind == "feature":
            if not isinstance(item.get("verification_policy"), Mapping):
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_verification_policy_required"
                )
            workstream_id = str(item.get("workstream_id", ""))
            if workstream_id and _find_catalog_item(
                catalog.get("workstreams", []),
                "workstream_id",
                workstream_id,
            ) is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_workstream_missing"
                )
            feature_id = str(item["feature_id"])
            dependency_ids = {
                str(value)
                for value in item.get("dependency_feature_ids", [])
            }
            if feature_id in dependency_ids:
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_self_dependency"
                )
            known_feature_ids = {
                str(value["feature_id"])
                for value in catalog.get("features", [])
            }
            missing_dependency_ids = sorted(
                dependency_ids.difference(known_feature_ids)
            )
            if missing_dependency_ids:
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_dependency_missing:"
                    + ",".join(missing_dependency_ids)
                )
            feature_graph = {
                str(value["feature_id"]): {
                    str(dependency)
                    for dependency in value.get(
                        "dependency_feature_ids", []
                    )
                }
                for value in catalog.get("features", [])
            }
            feature_graph[feature_id] = dependency_ids
            _assert_dependency_graph_acyclic(
                feature_graph,
                "public_project_work_feature_dependency_cycle",
            )
        elif kind == "work_package":
            feature_id = str(item["feature_id"])
            if _find_catalog_item(
                catalog.get("features", []), "feature_id", feature_id
            ) is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_feature_missing"
                )
            work_package_id = str(item["work_package_id"])
            duplicate_features = sorted(
                {
                    str(value["feature_id"])
                    for value in catalog.get("work_packages", [])
                    if str(value["work_package_id"]) == work_package_id
                    and str(value["feature_id"]) != feature_id
                }
            )
            if duplicate_features:
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_id_not_project_unique:"
                    + work_package_id
                )
            dependency_ids = {
                str(value)
                for value in item.get("dependency_work_package_ids", [])
            }
            if work_package_id in dependency_ids:
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_self_dependency"
                )
            known_work_package_ids = {
                str(value["work_package_id"])
                for value in catalog.get("work_packages", [])
            }
            missing_dependency_ids = sorted(
                dependency_ids.difference(known_work_package_ids)
            )
            if missing_dependency_ids:
                raise PublicProjectWorkConflictError(
                    "public_project_work_package_dependency_missing:"
                    + ",".join(missing_dependency_ids)
                )
            work_package_graph = {
                str(value["work_package_id"]): {
                    str(dependency)
                    for dependency in value.get(
                        "dependency_work_package_ids", []
                    )
                }
                for value in catalog.get("work_packages", [])
            }
            work_package_graph[work_package_id] = dependency_ids
            _assert_dependency_graph_acyclic(
                work_package_graph,
                "public_project_work_package_dependency_cycle",
            )
            stage_ids = {
                str(stage["stage_id"]) for stage in item.get("stages", [])
            }
            current_stage = str(item.get("current_stage_id", ""))
            if current_stage and current_stage not in stage_ids:
                raise PublicProjectWorkConflictError(
                    "public_project_work_current_stage_not_in_catalog_stages"
                )
        authorized_users = set(project.member_user_ids) | {
            project.created_by,
            *(maintainer.user_id for maintainer in project.maintainers),
        }
        person_fields = {
            "participant_user_ids",
            "coordinator_user_ids",
            "contributor_user_ids",
            "reviewer_user_ids",
            "tester_user_ids",
            "acceptance_owner_user_ids",
        }
        assigned: set[str] = set()
        for field in person_fields:
            assigned.update(str(value) for value in item.get(field, []))
        if item.get("primary_owner_user_id"):
            assigned.add(str(item["primary_owner_user_id"]))
        policy = item.get("verification_policy")
        if isinstance(policy, Mapping):
            assigned.update(
                str(value)
                for value in policy.get("verification_owner_user_ids", [])
            )
            if kind == "work_package":
                eligible_verifiers = {
                    str(value)
                    for field in (
                        "tester_user_ids",
                        "acceptance_owner_user_ids",
                    )
                    for value in item.get(field, [])
                }
                explicit_owners = {
                    str(value)
                    for value in policy.get(
                        "verification_owner_user_ids", []
                    )
                }
                if explicit_owners.difference(eligible_verifiers):
                    raise PublicProjectWorkAuthorizationError(
                        "public_project_work_verification_owner_not_assigned"
                    )
                required_role = str(
                    policy.get("verification_role", "")
                )
                role_field = {
                    "tester": "tester_user_ids",
                    "acceptance_owner": "acceptance_owner_user_ids",
                }.get(required_role, "")
                if role_field and not item.get(role_field):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_verification_role_unassigned"
                    )
        if assigned.difference(authorized_users):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_catalog_user_outside_project"
            )

    @staticmethod
    def _assert_work_target_writable(
        catalog: Mapping[str, Any],
        *,
        feature_id: str,
        work_package_id: str,
    ) -> None:
        terminal = {"cancelled", "superseded", "archived"}
        feature = _find_catalog_item(
            catalog.get("features", []), "feature_id", feature_id
        )
        if feature is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_feature_not_in_catalog"
            )
        if str(feature.get("business_lifecycle", "planned")) in terminal:
            raise PublicProjectWorkConflictError(
                "public_project_work_feature_terminal"
            )
        workstream_id = str(feature.get("workstream_id", ""))
        if workstream_id:
            workstream = _find_catalog_item(
                catalog.get("workstreams", []),
                "workstream_id",
                workstream_id,
            )
            if workstream is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_feature_workstream_missing"
                )
            if (
                str(workstream.get("business_lifecycle", "planned"))
                in terminal
            ):
                raise PublicProjectWorkConflictError(
                    "public_project_work_workstream_terminal"
                )
        if not work_package_id:
            return
        work_package = _find_catalog_item(
            catalog.get("work_packages", []),
            "work_package_id",
            work_package_id,
            feature_id=feature_id,
        )
        if work_package is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_package_not_in_catalog"
            )
        if (
            str(work_package.get("business_lifecycle", "planned"))
            in terminal
        ):
            raise PublicProjectWorkConflictError(
                "public_project_work_package_terminal"
            )

    def _catalog_roles_for_user(
        self,
        user_id: str,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
        work_package: Mapping[str, Any],
    ) -> set[str]:
        roles: set[str] = set()
        if str(work_package.get("primary_owner_user_id", "")) == user_id:
            roles.add("primary_owner")
        for field, role in (
            ("contributor_user_ids", "contributor"),
            ("reviewer_user_ids", "reviewer"),
            ("tester_user_ids", "tester"),
            ("acceptance_owner_user_ids", "acceptance_owner"),
        ):
            if user_id in set(work_package.get(field, [])):
                roles.add(role)
        feature = _find_catalog_item(
            catalog.get("features", []),
            "feature_id",
            str(work_package["feature_id"]),
        )
        if feature and user_id in set(feature.get("coordinator_user_ids", [])):
            roles.add("coordinator")
        principal = AuthenticatedPrincipal(user_id, "catalog-role-check", "catalog")
        if self._is_maintainer(principal, project):
            roles.add("maintainer")
        return roles

    def _catalog_feature_roles_for_user(
        self,
        user_id: str,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
        feature: Mapping[str, Any],
    ) -> set[str]:
        roles: set[str] = set()
        if str(feature.get("primary_owner_user_id", "")) == user_id:
            roles.add("primary_owner")
        if user_id in set(feature.get("participant_user_ids", [])):
            roles.add("participant")
        if user_id in set(feature.get("coordinator_user_ids", [])):
            roles.add("coordinator")
        policy = feature.get("verification_policy")
        if (
            isinstance(policy, Mapping)
            and user_id
            in set(policy.get("verification_owner_user_ids", []))
        ):
            roles.add(_verification_policy_projected_role(policy))
        feature_id = str(feature["feature_id"])
        for work_package in catalog.get("work_packages", []):
            if str(work_package.get("feature_id", "")) != feature_id:
                continue
            roles.update(
                self._catalog_roles_for_user(
                    user_id, project, catalog, work_package
                )
            )
        principal = AuthenticatedPrincipal(
            user_id, "catalog-feature-role-check", "catalog"
        )
        if self._is_maintainer(principal, project):
            roles.add("maintainer")
        return roles

    def _authorize_background_attention_locked(
        self,
        db: sqlite3.Connection,
        principal_user_id: str,
        project: ProjectRecord,
        catalog: Mapping[str, Any],
        feature_id: str,
        work_package_id: str,
        attention_mode: str,
    ) -> None:
        grant = self._authorize_active_background_participation_locked(
            db,
            principal_user_id,
            project,
        )
        if attention_mode not in set(
            json.loads(str(grant["allowed_attention_modes_json"]))
        ):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_background_participation_required"
            )
        attention = next(
            (
                item
                for item in self._attention_items(
                    principal_user_id, project, catalog
                )
                if item["feature_id"] == feature_id
                and item["work_package_id"] == work_package_id
            ),
            None,
        )
        if (
            attention is None
            or attention["attention_state"] != "hot"
            or attention_mode not in set(attention["attention_modes"])
        ):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_hot_attention_required"
            )

    def _authorize_active_background_participation_locked(
        self,
        db: sqlite3.Connection,
        principal_user_id: str,
        project: ProjectRecord,
    ) -> sqlite3.Row:
        grant = db.execute(
            """SELECT * FROM participation_grants
               WHERE project_id=? AND principal_user_id=?""",
            (project.project_id, principal_user_id),
        ).fetchone()
        state = self._project_state_locked(db, project.project_id)
        if (
            grant is None
            or str(grant["participation_mode"])
            != "background_contribution"
            or int(grant["scope_acl_version"])
            != int(state["scope_acl_version"])
            or int(grant["scope_lifecycle_epoch"])
            != int(state["scope_lifecycle_epoch"])
        ):
            raise PublicProjectWorkAuthorizationError(
                "public_project_work_background_participation_required"
            )
        return grant

    @staticmethod
    def _current_note_contributions_locked(
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        high_watermark: int | None = None,
    ) -> list[sqlite3.Row]:
        """Return every role's current source head at the frozen Note cutoff."""
        maximum = (
            int(high_watermark)
            if high_watermark is not None
            else 9_223_372_036_854_775_807
        )
        rows = db.execute(
            """SELECT * FROM contributions
               WHERE project_id=? AND feature_id=? AND work_package_id=?
                 AND contribution_seq<=?
               ORDER BY source_occurred_at_epoch, contribution_seq""",
            (project_id, feature_id, work_package_id, maximum),
        ).fetchall()
        heads: dict[tuple[str, str, str, str], sqlite3.Row] = {}
        for row in rows:
            heads[
                (
                    str(row["contributor_user_id"]),
                    str(row["contributor_role"]),
                    str(row["source_kind"]),
                    str(row["source_id"]),
                )
            ] = row
        return sorted(
            heads.values(),
            key=lambda row: (
                float(row["source_occurred_at_epoch"]),
                int(row["contribution_seq"]),
            ),
        )

    @staticmethod
    def _current_delivery_contributions_locked(
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        high_watermark: int | None = None,
    ) -> list[sqlite3.Row]:
        """Return each source's latest delivery-bearing developer fact."""
        maximum = (
            int(high_watermark)
            if high_watermark is not None
            else 9_223_372_036_854_775_807
        )
        rows = db.execute(
            """SELECT * FROM contributions
               WHERE project_id=? AND feature_id=? AND work_package_id=?
                 AND contribution_seq<=?
               ORDER BY source_occurred_at_epoch, contribution_seq""",
            (project_id, feature_id, work_package_id, maximum),
        ).fetchall()
        heads: dict[tuple[str, str, str, str], sqlite3.Row] = {}
        for row in rows:
            contribution = json.loads(str(row["contribution_json"]))
            if not _is_delivery_relevant_contribution(
                str(row["contributor_role"]), contribution
            ):
                continue
            heads[
                (
                    str(row["contributor_user_id"]),
                    str(row["contributor_role"]),
                    str(row["source_kind"]),
                    str(row["source_id"]),
                )
            ] = row
        return sorted(
            heads.values(),
            key=lambda row: (
                float(row["source_occurred_at_epoch"]),
                int(row["contribution_seq"]),
            ),
        )

    @staticmethod
    def _current_note_render_contributions_locked(
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        high_watermark: int | None = None,
    ) -> list[sqlite3.Row]:
        """Return the de-duplicated union of Note and delivery source heads."""

        rows_by_id = {
            str(row["contribution_id"]): row
            for row in (
                PublicProjectWorkService._current_note_contributions_locked(
                    db,
                    project_id,
                    feature_id,
                    work_package_id,
                    high_watermark,
                )
                + PublicProjectWorkService._current_delivery_contributions_locked(
                    db,
                    project_id,
                    feature_id,
                    work_package_id,
                    high_watermark,
                )
            )
        }
        return sorted(
            rows_by_id.values(),
            key=lambda row: (
                float(row["source_occurred_at_epoch"]),
                int(row["contribution_seq"]),
            ),
        )

    @staticmethod
    def _current_status_contributions_locked(
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        high_watermark: int | None = None,
    ) -> list[sqlite3.Row]:
        """Return current status heads without making old windows immortal.

        Conversation and foreground MCP updates are sequential status reports
        from one actor/role, even when the transport allocates a new source id
        for each window or command.  Their newest source-time head replaces
        older stage, blocker, next-action and completion facts.  Distinct
        bound documents remain independent because each document can own a
        different delivery slice and blocker.
        """

        delivery_rows = (
            PublicProjectWorkService._current_delivery_contributions_locked(
                db,
                project_id,
                feature_id,
                work_package_id,
                high_watermark,
            )
        )
        heads: dict[tuple[str, str, str, str], sqlite3.Row] = {}
        for row in delivery_rows:
            source_kind = str(row["source_kind"])
            source_channel = (
                ""
                if source_kind in _ACTOR_CURRENT_STATUS_SOURCE_KINDS
                else str(row["source_id"])
            )
            heads[
                (
                    str(row["contributor_user_id"]),
                    str(row["contributor_role"]),
                    source_kind,
                    source_channel,
                )
            ] = row
        return sorted(
            heads.values(),
            key=lambda row: (
                float(row["source_occurred_at_epoch"]),
                int(row["contribution_seq"]),
            ),
        )

    def _development_status_locked(
        self,
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        *,
        high_watermark: int | None = None,
    ) -> str:
        maximum = (
            int(high_watermark)
            if high_watermark is not None
            else 9_223_372_036_854_775_807
        )
        rows = self._current_status_contributions_locked(
            db,
            project_id,
            feature_id,
            work_package_id,
            maximum,
        )
        return _development_status_from_facts(
            [
                json.loads(str(row["contribution_json"]))
                for row in rows
            ]
        )

    @staticmethod
    def _feature_package_entries_locked(
        db: sqlite3.Connection,
        catalog: Mapping[str, Any],
        project_id: str,
        feature_id: str,
    ) -> list[dict[str, Any]]:
        entries: list[dict[str, Any]] = []
        for work_package in catalog.get("work_packages", []):
            if str(work_package.get("feature_id", "")) != feature_id:
                continue
            row = db.execute(
                """SELECT * FROM work_package_state WHERE project_id=?
                   AND feature_id=? AND work_package_id=?""",
                (
                    project_id,
                    feature_id,
                    str(work_package["work_package_id"]),
                ),
            ).fetchone()
            entries.append(
                {
                    "catalog": _json_clone(work_package),
                    "state": _row_dict(row) if row is not None else None,
                }
            )
        return entries

    def _recalculate_work_package_status_locked(
        self,
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        catalog: Mapping[str, Any],
    ) -> str:
        state = self._work_package_state_locked(
            db, project_id, feature_id, work_package_id
        )
        development = self._development_status_locked(
            db, project_id, feature_id, work_package_id
        )
        verification = json.loads(str(state["verification_state_json"]))
        work_package = _find_catalog_item(
            catalog.get("work_packages", []),
            "work_package_id",
            work_package_id,
            feature_id=feature_id,
        )
        current_high_watermark = int(state["contribution_high_watermark"])
        verification_display_state = (
            _work_package_verification_display_state(
                verification,
                work_package=work_package,
                roles_by_user=(
                    _work_package_roles_by_user(catalog, work_package)
                    if work_package is not None
                    else {}
                ),
                development_status=development,
                current_contribution_high_watermark=(
                    current_high_watermark
                ),
            )
        )
        if verification_display_state == "passed":
            status = "done"
        elif verification_display_state == "failed":
            status = "verification_failed"
        else:
            status = development
        if work_package is not None:
            dependency_ids = [
                str(value)
                for value in work_package.get(
                    "dependency_work_package_ids", []
                )
            ]
            if dependency_ids:
                placeholders = ",".join("?" for _ in dependency_ids)
                dependency_rows = db.execute(
                    f"""SELECT work_package_id, status
                        FROM work_package_state
                        WHERE project_id=?
                          AND work_package_id IN ({placeholders})""",
                    (project_id, *dependency_ids),
                ).fetchall()
                dependency_statuses = {
                    str(row["work_package_id"]): str(row["status"])
                    for row in dependency_rows
                }
                if any(
                    dependency_statuses.get(dependency_id) != "done"
                    for dependency_id in dependency_ids
                ):
                    status = "blocked"
        if str(state["status"]) != status:
            db.execute(
                """UPDATE work_package_state SET status=?, updated_at=?
                   WHERE project_id=? AND feature_id=? AND work_package_id=?""",
                (status, now_iso(), project_id, feature_id, work_package_id),
            )
        return status

    def _recalculate_project_work_package_statuses_locked(
        self,
        db: sqlite3.Connection,
        project_id: str,
        catalog: Mapping[str, Any],
        *,
        changed_dependency_work_package_ids: Sequence[str] = (),
    ) -> set[tuple[str, str]]:
        changed: set[tuple[str, str]] = set()
        affected_dependency_ids = {
            str(value)
            for value in changed_dependency_work_package_ids
            if str(value)
        }
        for work_package in _topological_catalog_work_packages(
            catalog.get("work_packages", [])
        ):
            feature_id = str(work_package["feature_id"])
            work_package_id = str(work_package["work_package_id"])
            dependency_input_changed = any(
                str(dependency_id) in affected_dependency_ids
                for dependency_id in work_package.get(
                    "dependency_work_package_ids", []
                )
            )
            before = str(
                self._work_package_state_locked(
                    db, project_id, feature_id, work_package_id
                )["status"]
            )
            after = self._recalculate_work_package_status_locked(
                db,
                project_id,
                feature_id,
                work_package_id,
                catalog,
            )
            if before != after or dependency_input_changed:
                changed.add((feature_id, work_package_id))
                affected_dependency_ids.add(work_package_id)
        return changed

    def _ensure_merge_unit_locked(
        self,
        db: sqlite3.Connection,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        *,
        generated_base_note_revision: int | None = None,
        generated_base_note_content_hash: str | None = None,
    ) -> str:
        active = db.execute(
            """SELECT merge_unit_id FROM merge_units WHERE project_id=?
               AND feature_id=? AND work_package_id=?
               AND state IN ('pending','leased','retryable','suspended')""",
            (project_id, feature_id, work_package_id),
        ).fetchone()
        if active is not None:
            return str(active["merge_unit_id"])
        project_state = self._project_state_locked(db, project_id)
        work_state = self._work_package_state_locked(
            db, project_id, feature_id, work_package_id
        )
        catalog_revision = int(project_state["catalog_revision"])
        delivery_contribution_high_watermark = int(
            work_state["contribution_high_watermark"]
        )
        verification_revision = int(work_state["verification_revision"])
        note_contributions = self._current_note_contributions_locked(
            db,
            project_id,
            feature_id,
            work_package_id,
        )
        delivery_contributions = self._current_delivery_contributions_locked(
            db,
            project_id,
            feature_id,
            work_package_id,
        )
        status_contributions = self._current_status_contributions_locked(
            db,
            project_id,
            feature_id,
            work_package_id,
        )
        contributions = self._current_note_render_contributions_locked(
            db,
            project_id,
            feature_id,
            work_package_id,
        )
        contribution_high_watermark = max(
            [int(row["contribution_seq"]) for row in contributions]
            + [delivery_contribution_high_watermark]
        )
        if not contributions and verification_revision == 0:
            return ""
        verification = None
        if verification_revision:
            verification = db.execute(
                """SELECT attestation_id, payload_hash, resulting_state_json
                   FROM verification_attestations WHERE project_id=?
                   AND feature_id=? AND work_package_id=?
                   AND verification_revision=?""",
                (
                    project_id,
                    feature_id,
                    work_package_id,
                    verification_revision,
                ),
            ).fetchone()
        catalog = json.loads(str(project_state["catalog_json"]))
        work_package = _find_catalog_item(
            catalog.get("work_packages", []),
            "work_package_id",
            work_package_id,
            feature_id=feature_id,
        )
        if work_package is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_package_not_in_catalog"
            )
        _, blocking_dependency_ids = (
            _work_package_dependency_status_locked(
                db,
                project_id=project_id,
                work_package=work_package,
            )
        )
        control_base_revision = int(work_state["note_revision"])
        control_base_hash = str(work_state["note_content_hash"])
        generated_base_revision = (
            control_base_revision
            if generated_base_note_revision is None
            else int(generated_base_note_revision)
        )
        generated_base_hash = (
            control_base_hash
            if generated_base_note_content_hash is None
            else str(generated_base_note_content_hash)
        )
        if bool(generated_base_revision) != bool(generated_base_hash):
            raise PublicProjectWorkConflictError(
                "public_project_work_generated_base_incomplete"
            )
        if generated_base_revision < control_base_revision:
            raise PublicProjectWorkConflictError(
                "public_project_work_generated_base_behind_control"
            )
        if generated_base_hash and re.fullmatch(
            r"sha256:[0-9a-f]{64}", generated_base_hash
        ) is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_generated_base_hash_invalid"
            )
        input_material = {
            "project_id": project_id,
            "feature_id": feature_id,
            "work_package_id": work_package_id,
            "work_package_catalog": _work_package_note_catalog_material(
                work_package
            ),
            "work_package_status": str(work_state["status"]),
            "blocking_dependency_ids": blocking_dependency_ids,
            "contribution_high_watermark": contribution_high_watermark,
            "delivery_contribution_high_watermark": (
                delivery_contribution_high_watermark
            ),
            "note_current_heads": [
                {
                    "contribution_id": str(row["contribution_id"]),
                    "payload_hash": str(row["payload_hash"]),
                    "source_hash": str(row["source_hash"]),
                }
                for row in note_contributions
            ],
            "delivery_current_heads": [
                {
                    "contribution_id": str(row["contribution_id"]),
                    "payload_hash": str(row["payload_hash"]),
                    "source_hash": str(row["source_hash"]),
                }
                for row in delivery_contributions
            ],
            "status_current_heads": [
                {
                    "contribution_id": str(row["contribution_id"]),
                    "payload_hash": str(row["payload_hash"]),
                    "source_hash": str(row["source_hash"]),
                }
                for row in status_contributions
            ],
            "render_contributions": [
                {
                    "contribution_id": str(row["contribution_id"]),
                    "payload_hash": str(row["payload_hash"]),
                    "source_hash": str(row["source_hash"]),
                }
                for row in contributions
            ],
            "verification_revision": verification_revision,
            "verification": (
                {
                    "attestation_id": str(verification["attestation_id"]),
                    "payload_hash": str(verification["payload_hash"]),
                    "resulting_state": json.loads(
                        str(verification["resulting_state_json"])
                    ),
                }
                if verification is not None
                else None
            ),
            "governed_scope_ref": str(
                project_state["governed_scope_ref"]
            ),
            "scope_acl_version": int(project_state["scope_acl_version"]),
            "scope_lifecycle_epoch": int(
                project_state["scope_lifecycle_epoch"]
            ),
            "access_principals": json.loads(
                str(project_state["access_principals_json"])
            ),
        }
        input_digest = sha256_text(_canonical_json(input_material))
        if (
            str(work_state["last_input_revision_set_digest"]) == input_digest
            and int(work_state["note_revision"]) > 0
        ):
            return ""
        merge_unit_id = f"pwpmerge-{uuid.uuid4().hex}"
        timestamp = now_iso()
        try:
            db.execute(
                """INSERT INTO merge_units(
                       merge_unit_id, project_id, feature_id, work_package_id,
                       state, catalog_revision,
                       contribution_high_watermark, verification_revision,
                       control_base_note_revision,
                       control_base_note_content_hash,
                       generated_base_note_revision,
                       generated_base_note_content_hash,
                       generated_commit_started,
                       canonical_resource_id, governed_scope_ref,
                       scope_acl_version, scope_lifecycle_epoch,
                       access_principals_json, frozen_work_package_status,
                       input_revision_set_digest, lease_token,
                       lease_expires_at_epoch, created_at
                   ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    merge_unit_id,
                    project_id,
                    feature_id,
                    work_package_id,
                    "pending",
                    catalog_revision,
                    contribution_high_watermark,
                    verification_revision,
                    control_base_revision,
                    control_base_hash,
                    generated_base_revision,
                    generated_base_hash,
                    0,
                    str(work_state["canonical_resource_id"]),
                    str(project_state["governed_scope_ref"]),
                    int(project_state["scope_acl_version"]),
                    int(project_state["scope_lifecycle_epoch"]),
                    str(project_state["access_principals_json"]),
                    str(work_state["status"]),
                    input_digest,
                    "",
                    0.0,
                    timestamp,
                ),
            )
        except sqlite3.IntegrityError:
            active = db.execute(
                """SELECT merge_unit_id FROM merge_units WHERE project_id=?
                   AND feature_id=? AND work_package_id=?
                   AND state IN ('pending','leased','retryable','suspended')""",
                (project_id, feature_id, work_package_id),
            ).fetchone()
            if active is None:
                raise
            return str(active["merge_unit_id"])
        return merge_unit_id

    def _load_merge_snapshot(
        self, item: Mapping[str, Any]
    ) -> dict[str, Any]:
        with closing(self.store.connect()) as db:
            catalog_row = db.execute(
                """SELECT catalog_json FROM catalog_revisions
                   WHERE project_id=? AND catalog_revision=?""",
                (item["project_id"], int(item["catalog_revision"])),
            ).fetchone()
            if catalog_row is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_frozen_catalog_missing"
                )
            catalog = json.loads(str(catalog_row["catalog_json"]))
            work_package = _find_catalog_item(
                catalog["work_packages"],
                "work_package_id",
                str(item["work_package_id"]),
                feature_id=str(item["feature_id"]),
            )
            if work_package is None:
                raise PublicProjectWorkConflictError(
                    "public_project_work_frozen_package_missing"
                )
            (
                declared_dependency_ids,
                blocking_dependency_ids,
            ) = _work_package_dependency_status_locked(
                db,
                project_id=str(item["project_id"]),
                work_package=work_package,
            )
            rows = self._current_note_render_contributions_locked(
                db,
                str(item["project_id"]),
                str(item["feature_id"]),
                str(item["work_package_id"]),
                int(item["contribution_high_watermark"]),
            )
            delivery_rows = self._current_delivery_contributions_locked(
                db,
                str(item["project_id"]),
                str(item["feature_id"]),
                str(item["work_package_id"]),
                int(item["contribution_high_watermark"]),
            )
            stage_rows = self._current_status_contributions_locked(
                db,
                str(item["project_id"]),
                str(item["feature_id"]),
                str(item["work_package_id"]),
                int(item["contribution_high_watermark"]),
            )
            verification = None
            if int(item["verification_revision"]):
                verification_row = db.execute(
                    """SELECT * FROM verification_attestations
                       WHERE project_id=? AND feature_id=?
                       AND work_package_id=? AND verification_revision=?""",
                    (
                        item["project_id"],
                        item["feature_id"],
                        item["work_package_id"],
                        int(item["verification_revision"]),
                    ),
                ).fetchone()
                if verification_row is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_frozen_verification_missing"
                    )
                verification = json.loads(
                    str(verification_row["resulting_state_json"])
                )
        contributions = [
            {
                "ledger_revision": int(row["contribution_seq"]),
                "contribution_id": str(row["contribution_id"]),
                "contributor_user_id": str(row["contributor_user_id"]),
                "contributor_role": str(row["contributor_role"]),
                "source_kind": str(row["source_kind"]),
                "source_id": str(row["source_id"]),
                "source_revision": str(row["source_revision"]),
                "source_hash": str(row["source_hash"]),
                "supersedes_contribution_id": str(
                    row["supersedes_contribution_id"]
                ),
                "accepted_at": str(row["accepted_at"]),
                "payload": json.loads(str(row["contribution_json"])),
            }
            for row in rows
        ]
        rendered = _render_work_package_note(
            project_id=str(item["project_id"]),
            feature_id=str(item["feature_id"]),
            work_package=work_package,
            catalog_revision=int(item["catalog_revision"]),
            work_package_status=str(item["frozen_work_package_status"]),
            contributions=contributions,
            current_status_contribution_ids={
                str(row["contribution_id"]) for row in stage_rows
            },
            stage_facts=[
                {
                    "contributor_user_id": str(
                        row["contributor_user_id"]
                    ),
                    "contributor_role": str(row["contributor_role"]),
                    "observed_stage": str(
                        json.loads(str(row["contribution_json"])).get(
                            "observed_stage", ""
                        )
                    ).strip(),
                    "blocker_delta": str(
                        json.loads(str(row["contribution_json"])).get(
                            "blocker_delta", ""
                        )
                    ).strip(),
                    "completion_claim": bool(
                        json.loads(str(row["contribution_json"])).get(
                            "completion_claim", False
                        )
                    ),
                }
                for row in stage_rows
            ],
            declared_dependency_ids=declared_dependency_ids,
            blocking_dependency_ids=blocking_dependency_ids,
            verification=verification,
            verification_roles_by_user=_work_package_roles_by_user(
                catalog, work_package
            ),
            delivery_contribution_high_watermark=max(
                [int(row["contribution_seq"]) for row in delivery_rows]
                + [0]
            ),
        )
        return rendered

    def _finalize_merge_unit(
        self,
        item: Mapping[str, Any],
        generated_receipt: Mapping[str, Any],
        snapshot: Mapping[str, Any],
    ) -> dict[str, Any]:
        authority_result = self._reconcile_merge_authority(item)
        if authority_result is not None:
            return authority_result
        manifest_fields = dict(snapshot["manifest_fields"])
        note_review_state = str(manifest_fields["review_state"])
        note_conflict_fields = [
            str(value) for value in manifest_fields["conflict_fields"]
        ]
        if note_review_state not in {"current", "conflict"}:
            raise PublicProjectWorkConflictError(
                "public_project_work_note_review_state_invalid"
            )
        receipt_value = (
            dict(generated_receipt["receipt_payload"])
            if isinstance(generated_receipt.get("receipt_payload"), Mapping)
            else dict(generated_receipt)
        )
        expected_conflict_fields = [
            str(value) for value in note_conflict_fields
        ]
        if (
            str(receipt_value.get("merge_unit_id", ""))
            != str(item["merge_unit_id"])
            or str(receipt_value.get("input_revision_set_digest", ""))
            != str(item["input_revision_set_digest"])
            or str(receipt_value.get("route_scope", ""))
            != PUBLIC_PROJECT_WORK_ROUTE_SCOPE
            or str(receipt_value.get("project_id", ""))
            != str(item["project_id"])
            or str(receipt_value.get("feature_id", ""))
            != str(item["feature_id"])
            or str(receipt_value.get("work_package_id", ""))
            != str(item["work_package_id"])
            or str(receipt_value.get("canonical_resource_id", ""))
            != str(item["canonical_resource_id"])
            or int(receipt_value.get("catalog_revision", 0) or 0)
            != int(item["catalog_revision"])
            or int(receipt_value.get("previous_canonical_revision", -1))
            != int(item["generated_base_note_revision"])
            or str(
                receipt_value.get("previous_canonical_content_hash", "")
            )
            != str(item["generated_base_note_content_hash"])
            or str(receipt_value.get("scope_ref", ""))
            != str(item["governed_scope_ref"])
            or str(receipt_value.get("outcome", "")) != "completed"
            or str(receipt_value.get("work_package_status", ""))
            != str(item["frozen_work_package_status"])
            or int(receipt_value.get("verification_revision", -1))
            != int(item["verification_revision"])
            or int(
                receipt_value.get("contribution_high_watermark", -1)
            )
            != int(item["contribution_high_watermark"])
            or str(receipt_value.get("note_review_state", ""))
            != note_review_state
            or [
                str(value)
                for value in receipt_value.get("note_conflict_fields", [])
            ]
            != expected_conflict_fields
        ):
            raise PublicProjectWorkConflictError(
                "public_project_work_generated_receipt_identity_mismatch"
            )
        note_revision = int(
            receipt_value.get("accepted_canonical_revision", 0) or 0
        )
        note_hash = str(
            receipt_value.get("accepted_canonical_content_hash", "")
        )
        grant_id = str(receipt_value.get("grant_id", ""))
        if (
            note_revision < 1
            or note_revision
            < int(item["generated_base_note_revision"])
            or re.fullmatch(r"sha256:[0-9a-f]{64}", note_hash) is None
            or not grant_id
        ):
            raise PublicProjectWorkConflictError(
                "public_project_work_generated_receipt_incomplete"
            )
        committed_at = now_iso()
        with self.scope_directory.store.lock():
            _project, _scope, current, reason = (
                self._merge_authority_locked(item)
            )
            if reason:
                return self._park_merge_without_authority(item, reason)
            assert current is not None
            if not self._merge_binding_matches(current, item):
                raise PublicProjectWorkStaleError(
                    "public_project_work_merge_scope_changed_before_finalize"
                )
            with self.store.transaction() as db:
                row = db.execute(
                    "SELECT * FROM merge_units WHERE merge_unit_id=?",
                    (item["merge_unit_id"],),
                ).fetchone()
                if row is None:
                    raise PublicProjectWorkConflictError(
                        "public_project_work_merge_unit_missing"
                    )
                if (
                    str(row["state"]) != "leased"
                    or str(row["lease_token"])
                    != str(item["lease_token"])
                    or not int(row["generated_commit_started"])
                    or str(row["input_revision_set_digest"])
                    != str(item["input_revision_set_digest"])
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_merge_lease_lost"
                    )
                project_state = self._project_state_locked(
                    db, str(item["project_id"])
                )
                if not self._merge_binding_matches(project_state, item):
                    raise PublicProjectWorkStaleError(
                        "public_project_work_merge_control_scope_stale"
                    )
                work_state = self._work_package_state_locked(
                    db,
                    str(item["project_id"]),
                    str(item["feature_id"]),
                    str(item["work_package_id"]),
                )
                if (
                    int(work_state["note_revision"])
                    != int(item["control_base_note_revision"])
                    or str(work_state["note_content_hash"])
                    != str(item["control_base_note_content_hash"])
                ):
                    raise PublicProjectWorkConflictError(
                        "public_project_work_note_base_advanced"
                    )
                generation = self._next_source_generation_locked(db)
                receipt = {
                    **receipt_value,
                    "status": "committed",
                    "submission_id": str(item["merge_unit_id"]),
                    "work_package_status": str(
                        item["frozen_work_package_status"]
                    ),
                    "verification_revision": int(
                        item["verification_revision"]
                    ),
                    "contribution_high_watermark": int(
                        item["contribution_high_watermark"]
                    ),
                    "source_generation": generation,
                    "completed_at": str(
                        receipt_value.get("completed_at") or committed_at
                    ),
                }
                db.execute(
                    """INSERT INTO terminal_receipts(
                           receipt_id, payload_hash, principal_user_id,
                           receipt_json
                       ) VALUES(?,?,?,?)""",
                    (
                        item["merge_unit_id"],
                        item["input_revision_set_digest"],
                        "",
                        _canonical_json(receipt),
                    ),
                )
                db.execute(
                    """UPDATE work_package_state SET note_revision=?,
                           note_content_hash=?, note_grant_id=?,
                           note_verification_revision=?,
                           note_contribution_high_watermark=?, note_status=?,
                           note_review_state=?, note_conflict_fields_json=?,
                           last_input_revision_set_digest=?, updated_at=?
                       WHERE project_id=? AND feature_id=?
                         AND work_package_id=?""",
                    (
                        note_revision,
                        note_hash,
                        grant_id,
                        int(item["verification_revision"]),
                        int(item["contribution_high_watermark"]),
                        str(item["frozen_work_package_status"]),
                        note_review_state,
                        _canonical_json(note_conflict_fields),
                        str(item["input_revision_set_digest"]),
                        committed_at,
                        item["project_id"],
                        item["feature_id"],
                        item["work_package_id"],
                    ),
                )
                db.execute(
                    """DELETE FROM merge_units WHERE merge_unit_id=?
                       AND state='leased' AND lease_token=?""",
                    (item["merge_unit_id"], item["lease_token"]),
                )
                db.execute(
                    """UPDATE project_state SET source_generation=?
                       WHERE project_id=?""",
                    (generation, item["project_id"]),
                )
                self._enqueue_projection_locked(db, generation)
                self._ensure_merge_unit_locked(
                    db,
                    str(item["project_id"]),
                    str(item["feature_id"]),
                    str(item["work_package_id"]),
                )
        return receipt

    def _build_projection_snapshot(
        self, generation: int
    ) -> dict[str, Any]:
        with closing(self.store.connect()) as db:
            db.execute("BEGIN")
            project_rows = db.execute(
                "SELECT * FROM project_state ORDER BY project_id"
            ).fetchall()
            work_rows = db.execute(
                "SELECT * FROM work_package_state ORDER BY project_id, feature_id, work_package_id"
            ).fetchall()
            feature_rows = db.execute(
                "SELECT * FROM feature_progress_current"
            ).fetchall()
            feature_verification_rows = db.execute(
                "SELECT * FROM feature_verification_state"
            ).fetchall()
            current_stage_rows: list[sqlite3.Row] = []
            for work_row in work_rows:
                current_stage_rows.extend(
                    self._current_status_contributions_locked(
                        db,
                        str(work_row["project_id"]),
                        str(work_row["feature_id"]),
                        str(work_row["work_package_id"]),
                        int(work_row["contribution_high_watermark"]),
                    )
                )
            active_merge_rows = db.execute(
                """SELECT project_id, feature_id, work_package_id
                   FROM merge_units
                   WHERE state IN ('pending','leased','retryable','suspended')"""
            ).fetchall()
        work_by_key = {
            (
                str(row["project_id"]),
                str(row["feature_id"]),
                str(row["work_package_id"]),
            ): _row_dict(row)
            for row in work_rows
        }
        work_status_by_project_and_id = {
            (str(row["project_id"]), str(row["work_package_id"])): str(
                row["status"]
            )
            for row in work_rows
        }
        feature_current = {
            (str(row["project_id"]), str(row["feature_id"])): _row_dict(row)
            for row in feature_rows
        }
        feature_verification_by_key = {
            (str(row["project_id"]), str(row["feature_id"])): _row_dict(
                row
            )
            for row in feature_verification_rows
        }
        observed_stages_by_package: dict[
            tuple[str, str, str], set[str]
        ] = {}
        status_facts_by_package: dict[
            tuple[str, str, str], list[dict[str, Any]]
        ] = {}
        for row in current_stage_rows:
            payload = json.loads(str(row["contribution_json"]))
            package_key = (
                str(row["project_id"]),
                str(row["feature_id"]),
                str(row["work_package_id"]),
            )
            status_facts_by_package.setdefault(package_key, []).append(
                payload
            )
            observed_stage = str(
                payload.get("observed_stage", "")
            ).strip()
            if observed_stage:
                observed_stages_by_package.setdefault(
                    package_key,
                    set(),
                ).add(observed_stage)
        active_merge_keys = {
            (
                str(row["project_id"]),
                str(row["feature_id"]),
                str(row["work_package_id"]),
            )
            for row in active_merge_rows
        }
        documents: list[dict[str, Any]] = []
        features: list[dict[str, Any]] = []
        for project_row in project_rows:
            project_id = str(project_row["project_id"])
            catalog = json.loads(str(project_row["catalog_json"]))
            catalog_read_material = {
                "catalog_revision": int(catalog["catalog_revision"])
            }
            documents.append(
                _catalog_projection_document(
                    catalog,
                    selector=_projection_selector(
                        project_row=project_row,
                        generation=generation,
                        object_kind="catalog",
                        read_material=catalog_read_material,
                    ),
                    read_material=catalog_read_material,
                )
            )
            feature_statuses: dict[str, str] = {}
            feature_updated_ats: dict[str, str] = {}
            for feature in _topological_catalog_features(
                catalog.get("features", [])
            ):
                feature_id = str(feature["feature_id"])
                dependency_feature_statuses = {
                    str(dependency_feature_id): str(
                        feature_statuses[str(dependency_feature_id)]
                    )
                    for dependency_feature_id in feature.get(
                        "dependency_feature_ids", []
                    )
                }
                dependency_feature_updated_ats = {
                    str(dependency_feature_id): str(
                        feature_updated_ats[str(dependency_feature_id)]
                    )
                    for dependency_feature_id in feature.get(
                        "dependency_feature_ids", []
                    )
                }
                package_entries: list[dict[str, Any]] = []
                for work_package in catalog.get("work_packages", []):
                    if str(work_package["feature_id"]) != feature_id:
                        continue
                    key = (
                        project_id,
                        feature_id,
                        str(work_package["work_package_id"]),
                    )
                    state = work_by_key.get(key)
                    status_facts = status_facts_by_package.get(key, [])
                    blocking_dependency_ids = sorted(
                        str(dependency_id)
                        for dependency_id in work_package.get(
                            "dependency_work_package_ids", []
                        )
                        if work_status_by_project_and_id.get(
                            (project_id, str(dependency_id))
                        )
                        != "done"
                    )
                    package_entries.append(
                        {
                            "catalog": work_package,
                            "state": state,
                            "observed_stages": sorted(
                                observed_stages_by_package.get(key, set())
                            ),
                            "development_status": (
                                _development_status_from_facts(
                                    status_facts
                                )
                            ),
                            "progress_provenance": (
                                _progress_provenance_summary(
                                    status_facts_by_package.get(key, [])
                                )
                            ),
                            "status_facts": status_facts,
                            "blocking_dependency_ids": (
                                blocking_dependency_ids
                            ),
                            "pending_merge": key in active_merge_keys,
                        }
                    )
                delivery_input_material = _feature_delivery_input_material(
                    project_id=project_id,
                    feature=feature,
                    packages=package_entries,
                    dependency_feature_statuses=dependency_feature_statuses,
                )
                delivery_input_digest = sha256_text(
                    _canonical_json(delivery_input_material)
                )
                feature_verification_row = (
                    feature_verification_by_key.get(
                        (project_id, feature_id), {}
                    )
                )
                feature_verification = json.loads(
                    str(
                        feature_verification_row.get(
                            "verification_state_json", "{}"
                        )
                    )
                )
                input_material = _feature_view_input_material(
                    project_id=project_id,
                    feature=feature,
                    packages=package_entries,
                    dependency_feature_statuses=(
                        dependency_feature_statuses
                    ),
                    dependency_feature_updated_ats=(
                        dependency_feature_updated_ats
                    ),
                    feature_verification_revision=int(
                        feature_verification_row.get(
                            "verification_revision", 0
                        )
                        or 0
                    ),
                    feature_verification=feature_verification,
                )
                input_digest = sha256_text(_canonical_json(input_material))
                current = feature_current.get((project_id, feature_id))
                if current and str(
                    current["input_note_revision_set_digest"]
                ) == input_digest:
                    revision = int(current["feature_progress_revision"])
                else:
                    revision = int(
                        (current or {}).get("feature_progress_revision", 0)
                    ) + 1
                progress = _derive_feature_progress(
                    project_id=project_id,
                    catalog=catalog,
                    feature=feature,
                    packages=package_entries,
                    feature_progress_revision=revision,
                    input_digest=input_digest,
                    delivery_input_digest=delivery_input_digest,
                    feature_verification=feature_verification,
                    dependency_feature_statuses=dependency_feature_statuses,
                    dependency_feature_updated_ats=(
                        dependency_feature_updated_ats
                    ),
                )
                feature_statuses[feature_id] = str(
                    progress["overall_status"]
                )
                feature_updated_ats[feature_id] = str(progress["updated_at"])
                feature_projection = {
                    "project_id": project_id,
                    "feature_id": feature_id,
                    "feature_progress_revision": revision,
                    "catalog_revision": int(catalog["catalog_revision"]),
                    "input_note_revision_set_digest": input_digest,
                    "progress": progress,
                }
                features.append(feature_projection)
                feature_read_material = {
                    "catalog_material": _feature_catalog_material(
                        catalog, feature
                    ),
                    "progress": _json_clone(progress),
                    "roles_by_user": _feature_roles_by_user(
                        catalog, feature
                    ),
                    "verification_revision": int(
                        feature_verification_row.get(
                            "verification_revision", 0
                        )
                        or 0
                    ),
                }
                documents.append(
                    _feature_projection_document(
                        catalog,
                        feature,
                        progress,
                        selector=_projection_selector(
                            project_row=project_row,
                            generation=generation,
                            object_kind="feature",
                            feature_id=feature_id,
                            feature_progress_revision=revision,
                            input_note_revision_set_digest=input_digest,
                            read_material=feature_read_material,
                        ),
                        read_material=feature_read_material,
                    )
                )
                for entry in package_entries:
                    work_package = entry["catalog"]
                    work_state = entry["state"]
                    if not work_state:
                        continue
                    verification_state = json.loads(
                        str(work_state["verification_state_json"])
                    )
                    catalog_material = _work_package_catalog_material(
                        catalog, work_package
                    )
                    if int(work_state["note_revision"]) > 0:
                        work_package_read_material = {
                            "catalog_material": catalog_material,
                            "note_available": True,
                            "note_grant_id": str(
                                work_state["note_grant_id"]
                            ),
                            "status": str(work_state["status"]),
                            "note_status": str(
                                work_state["note_status"]
                            ),
                            "review_state": str(
                                work_state["note_review_state"]
                            ),
                            "conflict_fields": json.loads(
                                str(work_state["note_conflict_fields_json"])
                            ),
                            "verification_state": verification_state,
                            "updated_at": str(work_state["updated_at"]),
                            "roles_by_user": _work_package_roles_by_user(
                                catalog, work_package
                            ),
                            "verification_revision": int(
                                work_state["verification_revision"]
                            ),
                        }
                    else:
                        work_package_read_material = {
                            "catalog_material": catalog_material,
                            "note_available": False,
                            "synthetic_state": {
                                "status": str(work_state["status"]),
                                "review_state": str(
                                    work_state["note_review_state"]
                                ),
                                "conflict_fields": json.loads(
                                    str(
                                        work_state[
                                            "note_conflict_fields_json"
                                        ]
                                    )
                                ),
                                "verification_state": verification_state,
                                "updated_at": str(
                                    work_state["updated_at"]
                                ),
                            },
                            "roles_by_user": _work_package_roles_by_user(
                                catalog, work_package
                            ),
                            "verification_revision": int(
                                work_state["verification_revision"]
                            ),
                        }
                    documents.append(
                        _work_package_projection_document(
                            catalog,
                            work_package,
                            work_state,
                            selector=_projection_selector(
                                project_row=project_row,
                                generation=generation,
                                object_kind="work_package",
                                feature_id=feature_id,
                                work_package_id=str(
                                    work_package["work_package_id"]
                                ),
                                work_package_state=work_state,
                                read_material=(
                                    work_package_read_material
                                ),
                            ),
                            read_material=work_package_read_material,
                            development_status=str(
                                entry["development_status"]
                            ),
                            progress_provenance=dict(
                                entry["progress_provenance"]
                            ),
                            status_facts=list(entry["status_facts"]),
                            observed_stages=list(entry["observed_stages"]),
                            blocking_dependency_ids=list(
                                entry["blocking_dependency_ids"]
                            ),
                            pending_merge=(
                                project_id,
                                feature_id,
                                str(
                                    work_package["work_package_id"]
                                ),
                            )
                            in active_merge_keys,
                        )
                    )
        return {
            "schema_version": PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA,
            "source_generation": int(generation),
            "documents": documents,
            "features": features,
        }

_CONTROL_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS control_meta(
           key TEXT PRIMARY KEY,
           value TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS project_state(
           project_id TEXT PRIMARY KEY,
           governed_scope_ref TEXT NOT NULL,
           scope_acl_version INTEGER NOT NULL,
           scope_lifecycle_epoch INTEGER NOT NULL,
           access_principals_json TEXT NOT NULL,
           catalog_revision INTEGER NOT NULL,
           catalog_json TEXT NOT NULL,
           source_generation INTEGER NOT NULL,
           query_view_generation INTEGER NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS catalog_revisions(
           project_id TEXT NOT NULL,
           catalog_revision INTEGER NOT NULL,
           catalog_json TEXT NOT NULL,
           PRIMARY KEY(project_id, catalog_revision)
       )""",
    """CREATE TABLE IF NOT EXISTS catalog_proposals(
           proposal_id TEXT PRIMARY KEY,
           payload_hash TEXT NOT NULL,
           project_id TEXT NOT NULL,
           actor_user_id TEXT NOT NULL,
           actor_project_role TEXT NOT NULL,
           base_catalog_revision INTEGER NOT NULL,
           proposal_kind TEXT NOT NULL,
           origin_selector_json TEXT NOT NULL,
           target_json TEXT NOT NULL,
           patch_json TEXT NOT NULL,
           explicitness TEXT NOT NULL,
           source_json TEXT NOT NULL,
           state TEXT NOT NULL,
           expires_at TEXT NOT NULL,
           created_at TEXT NOT NULL,
           updated_at TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS pending_clarifications(
           clarification_id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL,
           target_key TEXT NOT NULL,
           target_json TEXT NOT NULL,
           question TEXT NOT NULL,
           source_proposal_id TEXT NOT NULL,
           state TEXT NOT NULL,
           expires_at TEXT NOT NULL,
           updated_at TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS contributions(
           contribution_seq INTEGER PRIMARY KEY AUTOINCREMENT,
           contribution_id TEXT NOT NULL UNIQUE,
           payload_hash TEXT NOT NULL,
           project_id TEXT NOT NULL,
           feature_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           contributor_user_id TEXT NOT NULL,
           contributor_role TEXT NOT NULL,
           source_kind TEXT NOT NULL,
           source_id TEXT NOT NULL,
           source_revision TEXT NOT NULL,
           source_hash TEXT NOT NULL,
           source_occurred_at_epoch REAL NOT NULL,
           supersedes_contribution_id TEXT NOT NULL,
           contribution_json TEXT NOT NULL,
           accepted_at TEXT NOT NULL,
           UNIQUE(
               project_id, feature_id, work_package_id,
               contributor_user_id, contributor_role,
               source_kind, source_id, source_revision
           )
       )""",
    """CREATE TABLE IF NOT EXISTS verification_attestations(
           attestation_id TEXT PRIMARY KEY,
           payload_hash TEXT NOT NULL,
           project_id TEXT NOT NULL,
           feature_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           verification_revision INTEGER NOT NULL,
           attestor_user_id TEXT NOT NULL,
           delivery_subject_json TEXT NOT NULL,
           resulting_state_json TEXT NOT NULL,
           UNIQUE(project_id, feature_id, work_package_id, verification_revision)
       )""",
    """CREATE TABLE IF NOT EXISTS feature_verification_state(
           project_id TEXT NOT NULL,
           feature_id TEXT NOT NULL,
           verification_revision INTEGER NOT NULL,
           verification_state_json TEXT NOT NULL,
           PRIMARY KEY(project_id, feature_id)
       )""",
    """CREATE TABLE IF NOT EXISTS participation_grants(
           project_id TEXT NOT NULL,
           principal_user_id TEXT NOT NULL,
           participation_mode TEXT NOT NULL,
           allowed_attention_modes_json TEXT NOT NULL,
           grant_revision INTEGER NOT NULL,
           scope_acl_version INTEGER NOT NULL,
           scope_lifecycle_epoch INTEGER NOT NULL,
           PRIMARY KEY(project_id, principal_user_id)
       )""",
    """CREATE TABLE IF NOT EXISTS work_package_state(
           project_id TEXT NOT NULL,
           feature_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           canonical_resource_id TEXT NOT NULL UNIQUE,
           note_revision INTEGER NOT NULL,
           note_content_hash TEXT NOT NULL,
           note_grant_id TEXT NOT NULL,
           note_verification_revision INTEGER NOT NULL,
           note_contribution_high_watermark INTEGER NOT NULL,
           contribution_high_watermark INTEGER NOT NULL,
           verification_revision INTEGER NOT NULL,
           verification_state_json TEXT NOT NULL,
           status TEXT NOT NULL,
           note_status TEXT NOT NULL,
           note_review_state TEXT NOT NULL,
           note_conflict_fields_json TEXT NOT NULL,
           last_input_revision_set_digest TEXT NOT NULL,
           updated_at TEXT NOT NULL,
           PRIMARY KEY(project_id, feature_id, work_package_id)
       )""",
    """CREATE TABLE IF NOT EXISTS merge_units(
           merge_unit_id TEXT PRIMARY KEY,
           project_id TEXT NOT NULL,
           feature_id TEXT NOT NULL,
           work_package_id TEXT NOT NULL,
           state TEXT NOT NULL,
           catalog_revision INTEGER NOT NULL,
           contribution_high_watermark INTEGER NOT NULL,
           verification_revision INTEGER NOT NULL,
           control_base_note_revision INTEGER NOT NULL,
           control_base_note_content_hash TEXT NOT NULL,
           generated_base_note_revision INTEGER NOT NULL,
           generated_base_note_content_hash TEXT NOT NULL,
           generated_commit_started INTEGER NOT NULL,
           canonical_resource_id TEXT NOT NULL,
           governed_scope_ref TEXT NOT NULL,
           scope_acl_version INTEGER NOT NULL,
           scope_lifecycle_epoch INTEGER NOT NULL,
           access_principals_json TEXT NOT NULL,
           frozen_work_package_status TEXT NOT NULL,
           input_revision_set_digest TEXT NOT NULL,
           lease_token TEXT NOT NULL,
           lease_expires_at_epoch REAL NOT NULL,
           created_at TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS terminal_receipts(
           receipt_id TEXT PRIMARY KEY,
           payload_hash TEXT NOT NULL,
           principal_user_id TEXT NOT NULL,
           receipt_json TEXT NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS projection_jobs(
           source_generation INTEGER PRIMARY KEY,
           state TEXT NOT NULL,
           lease_token TEXT NOT NULL,
           lease_expires_at_epoch REAL NOT NULL
       )""",
    """CREATE TABLE IF NOT EXISTS feature_progress_current(
           project_id TEXT NOT NULL,
           feature_id TEXT NOT NULL,
           feature_progress_revision INTEGER NOT NULL,
           catalog_revision INTEGER NOT NULL,
           input_note_revision_set_digest TEXT NOT NULL,
           progress_json TEXT NOT NULL,
           source_generation INTEGER NOT NULL,
           PRIMARY KEY(project_id, feature_id)
       )""",
    """CREATE UNIQUE INDEX IF NOT EXISTS merge_units_one_active_package
       ON merge_units(project_id, feature_id, work_package_id)
       WHERE state IN ('pending','leased','retryable','suspended')""",
    """CREATE UNIQUE INDEX IF NOT EXISTS work_package_state_project_package_id
       ON work_package_state(project_id, work_package_id)""",
    """CREATE INDEX IF NOT EXISTS contributions_package_current
       ON contributions(
           project_id, feature_id, work_package_id,
           source_occurred_at_epoch, contribution_seq
       )""",
    """CREATE INDEX IF NOT EXISTS proposals_project_state
       ON catalog_proposals(project_id, state, created_at)""",
    """CREATE INDEX IF NOT EXISTS clarifications_project_state
       ON pending_clarifications(project_id, state, updated_at)""",
)


def _row_dict(row: sqlite3.Row | Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): row[key] for key in row.keys()}


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _validate_assist_work_focus(
    value: Mapping[str, Any],
) -> dict[str, tuple[str, ...]]:
    fields = {"workstream_ids", "feature_ids", "work_package_ids"}
    if not isinstance(value, Mapping) or set(value) != fields:
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_focus_contract_invalid"
        )
    result: dict[str, tuple[str, ...]] = {}
    for field in ("workstream_ids", "feature_ids", "work_package_ids"):
        raw = value.get(field)
        if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_focus_array_required"
            )
        if len(raw) > 64:
            raise PublicProjectWorkContractError(
                "assist_public_project_work_delta_focus_too_many_items"
            )
        singular = field.removesuffix("s")
        selected: list[str] = []
        for item in raw:
            validated = validate_public_project_work_filters(
                {singular: item}
            )[singular]
            if validated in selected:
                raise PublicProjectWorkContractError(
                    "assist_public_project_work_delta_focus_duplicate"
                )
            selected.append(validated)
        result[field] = tuple(selected)
    return result


def _validate_assist_work_view_token(
    value: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_token_object_required"
        )
    fields = {
        "schema",
        "project_id",
        "principal_fingerprint",
        "scope_lifecycle_epoch",
        "acl_version",
        "catalog_revision",
        "source_generation",
        "query_view_generation",
        "focus_digest",
        "visible_object_digest",
    }
    if set(value) != fields:
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_token_contract_invalid"
        )
    if value.get("schema") != WORK_VIEW_TOKEN_SCHEMA:
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_token_schema_invalid"
        )
    project_id = validate_public_project_work_project_id(value.get("project_id"))
    digest_pattern = re.compile(r"^sha256:[0-9a-f]{64}$")
    for field in (
        "principal_fingerprint",
        "focus_digest",
        "visible_object_digest",
    ):
        if not isinstance(value.get(field), str) or digest_pattern.fullmatch(
            str(value[field])
        ) is None:
            raise PublicProjectWorkContractError(
                f"assist_public_project_work_delta_token_{field}_invalid"
            )
    result = dict(value)
    result["project_id"] = project_id
    for field in (
        "scope_lifecycle_epoch",
        "acl_version",
        "catalog_revision",
        "source_generation",
        "query_view_generation",
    ):
        raw = value.get(field)
        if isinstance(raw, bool) or not isinstance(raw, int):
            raise PublicProjectWorkContractError(
                f"assist_public_project_work_delta_token_{field}_integer_required"
            )
        minimum = 1 if field in {"scope_lifecycle_epoch", "acl_version"} else 0
        if int(raw) < minimum:
            raise PublicProjectWorkContractError(
                f"assist_public_project_work_delta_token_{field}_range_invalid"
            )
        result[field] = int(raw)
    if int(result["query_view_generation"]) > int(result["source_generation"]):
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_token_generation_invalid"
        )
    return result


def _validate_assist_work_continuation(
    value: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if value is None:
        return None
    if not isinstance(value, Mapping):
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_object_required"
        )
    fields = {
        "schema",
        "snapshot_digest",
        "next_offset",
        "consumed_prefix_digest",
        "page_size",
        "total_items",
        "max_total_items",
        "result_extent",
        "seal",
    }
    if set(value) != fields:
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_contract_invalid"
        )
    if value.get("schema") != PUBLIC_WORK_CONTINUATION_SCHEMA:
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_schema_invalid"
        )
    digest_pattern = re.compile(r"^sha256:[0-9a-f]{64}$")
    for field in ("snapshot_digest", "consumed_prefix_digest", "seal"):
        if not isinstance(value.get(field), str) or digest_pattern.fullmatch(
            str(value[field])
        ) is None:
            raise PublicProjectWorkContractError(
                f"assist_public_project_work_delta_continuation_{field}_invalid"
            )
    offset = value.get("next_offset")
    if (
        isinstance(offset, bool)
        or not isinstance(offset, int)
        or not 1 <= offset <= PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS
    ):
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_offset_invalid"
        )
    page_size = value.get("page_size")
    if (
        isinstance(page_size, bool)
        or not isinstance(page_size, int)
        or not 1 <= page_size <= 3
    ):
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_page_size_invalid"
        )
    total_items = value.get("total_items")
    max_total_items = value.get("max_total_items")
    if (
        isinstance(total_items, bool)
        or not isinstance(total_items, int)
        or not 1 <= total_items <= PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS
        or offset > total_items
        or isinstance(max_total_items, bool)
        or not isinstance(max_total_items, int)
        or not 1 <= max_total_items <= PUBLIC_WORK_EXHAUSTIVE_MAX_TOTAL_ITEMS
        or total_items > max_total_items
    ):
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_total_invalid"
        )
    if value.get("result_extent") not in PUBLIC_WORK_RESULT_EXTENTS:
        raise PublicProjectWorkContractError(
            "assist_public_project_work_delta_continuation_result_extent_invalid"
        )
    return dict(value)


def _load_or_create_assist_secret(path: Path) -> bytes:
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(path.name + ".lock")
    with process_file_lock(lock_path, timeout=10.0):
        try:
            value = path.read_bytes()
        except FileNotFoundError:
            value = b""
        if len(value) == 32:
            return value
        value = secrets.token_bytes(32)
        temporary = path.with_name(
            f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
        )
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL,
            0o600,
        )
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(value)
            stream.flush()
            os.fsync(stream.fileno())
        atomic_replace(temporary, path)
        return value


def _assist_continuation_seal(
    secret: bytes,
    *,
    token: Mapping[str, Any],
    snapshot_digest: str,
    next_offset: int,
    consumed_prefix_digest: str,
    page_size: int,
    total_items: int,
    max_total_items: int,
    result_extent: str,
) -> str:
    material = _canonical_json(
        {
            "token": dict(token),
            "snapshot_digest": snapshot_digest,
            "next_offset": next_offset,
            "consumed_prefix_digest": consumed_prefix_digest,
            "page_size": page_size,
            "total_items": total_items,
            "max_total_items": max_total_items,
            "result_extent": result_extent,
        }
    ).encode("utf-8")
    return "sha256:" + hmac.new(secret, material, hashlib.sha256).hexdigest()


def _public_project_work_query_digest(
    *,
    project_id: str,
    principal: AuthenticatedPrincipal,
    scope: GovernedScopeRecord,
    query: str,
    filters: Mapping[str, str],
) -> str:
    return sha256_text(
        _canonical_json(
            {
                "project_id": project_id,
                "principal_user_id": principal.user_id,
                "principal_team_id": principal.team_id,
                "governed_scope_ref": scope.scope_ref,
                "acl_version": int(scope.acl_version),
                "lifecycle_epoch": int(scope.lifecycle_epoch),
                "query": query,
                "filters": dict(sorted(filters.items())),
            }
        )
    )


def _public_project_work_query_cursor_seal(
    secret: bytes,
    *,
    query_digest: str,
    query_view_generation: int,
    next_offset: int,
    page_size: int,
) -> str:
    material = _canonical_json(
        {
            "schema": PUBLIC_PROJECT_WORK_QUERY_CURSOR_SCHEMA,
            "query_digest": query_digest,
            "query_view_generation": int(query_view_generation),
            "next_offset": int(next_offset),
            "page_size": int(page_size),
        }
    ).encode("utf-8")
    return "sha256:" + hmac.new(secret, material, hashlib.sha256).hexdigest()


def _assist_principal_fingerprint(
    principal: AuthenticatedPrincipal,
    *,
    project_role: str,
) -> str:
    return sha256_text(
        _canonical_json(
            {
                "user_id": principal.user_id,
                "endpoint_id": principal.endpoint_id,
                "team_id": principal.team_id,
                "roles": sorted(principal.roles),
                "project_role": project_role,
            }
        )
    )


def _assist_work_view_base_matches(
    known: Mapping[str, Any],
    current: Mapping[str, Any],
) -> bool:
    return all(known.get(field) == current.get(field) for field in current)


def _json_clone(value: Any) -> Any:
    return json.loads(_canonical_json(value))


def _contribution_source_material(value: Mapping[str, Any]) -> dict[str, Any]:
    return {
        str(key): _json_clone(item)
        for key, item in value.items()
        if str(key) not in {"observation_id", "payload_hash"}
    }


def _timestamp_epoch(value: str) -> float:
    parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise PublicProjectWorkConflictError(
            "public_project_work_timestamp_timezone_required"
        )
    return parsed.astimezone(timezone.utc).timestamp()


def _assert_ingress_timestamps_not_future(
    value: Mapping[str, Any],
) -> None:
    timestamps: list[tuple[str, str]] = []
    source = value.get("source")
    if isinstance(source, Mapping) and source.get("occurred_at"):
        timestamps.append(
            ("source.occurred_at", str(source["occurred_at"]))
        )
    if value.get("observation_kind") == "verification_attestation":
        timestamps.append(("occurred_at", str(value["occurred_at"])))
        subject = value.get("delivery_subject_selector")
        if isinstance(subject, Mapping) and subject.get("observed_at"):
            timestamps.append(
                (
                    "delivery_subject_selector.observed_at",
                    str(subject["observed_at"]),
                )
            )
        evidence_groups = [
            item.get("evidence_refs", [])
            for item in value.get("check_results", [])
            if isinstance(item, Mapping)
        ]
    else:
        evidence_groups = [value.get("evidence_refs", [])]
    for group in evidence_groups:
        for evidence in group if isinstance(group, Sequence) else []:
            if isinstance(evidence, Mapping) and evidence.get(
                "observed_at"
            ):
                timestamps.append(
                    (
                        "evidence_ref.observed_at",
                        str(evidence["observed_at"]),
                    )
                )
    maximum_epoch = (
        time.time() + PUBLIC_PROJECT_WORK_MAX_FUTURE_CLOCK_SKEW_SECONDS
    )
    for field, timestamp in timestamps:
        if _timestamp_epoch(timestamp) > maximum_epoch:
            raise PublicProjectWorkContractError(
                "public_project_work_timestamp_too_far_future:" + field
            )


def _latest_timestamp(values: Sequence[str]) -> str:
    candidates = [str(value) for value in values if str(value)]
    if not candidates:
        return ""
    return max(candidates, key=_timestamp_epoch)


def _atomic_write_json(path: Path, value: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.parent / f".{path.name}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        indent=2,
    ) + "\n"
    try:
        with temporary.open("w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _empty_catalog(project_id: str) -> dict[str, Any]:
    timestamp = now_iso()
    return {
        "schema_version": "public_project_work_catalog.v1",
        "project_id": project_id,
        "catalog_revision": 0,
        "workstreams": [],
        "features": [],
        "work_packages": [],
        "created_at": timestamp,
        "updated_at": timestamp,
    }


def _new_catalog_item(
    target_kind: str, target: Mapping[str, Any]
) -> dict[str, Any]:
    timestamp = now_iso()
    if target_kind == "workstream":
        return {
            "workstream_id": str(target["workstream_id"]),
            "title": "",
            "aliases": [],
            "goal_and_boundary": "",
            "milestone_id": "",
            "planned_start": "",
            "planned_end": "",
            "business_lifecycle": "planned",
            "created_at": timestamp,
            "updated_at": timestamp,
        }
    if target_kind == "feature":
        return {
            "feature_id": str(target["feature_id"]),
            "workstream_id": str(target.get("workstream_id", "")),
            "title": "",
            "aliases": [],
            "goal_and_boundary": "",
            "milestone_id": "",
            "module_id": "",
            "area": "",
            "release": "",
            "planned_start": "",
            "planned_end": "",
            "primary_owner_user_id": "",
            "participant_user_ids": [],
            "coordinator_user_ids": [],
            "dependency_feature_ids": [],
            "business_lifecycle": "planned",
            "current_stage_id": "",
            "created_at": timestamp,
            "updated_at": timestamp,
        }
    return {
        "feature_id": str(target["feature_id"]),
        "work_package_id": str(target["work_package_id"]),
        "title": "",
        "aliases": [],
        "goal_and_boundary": "",
        "planned_start": "",
        "planned_end": "",
        "primary_owner_user_id": "",
        "contributor_user_ids": [],
        "reviewer_user_ids": [],
        "tester_user_ids": [],
        "acceptance_owner_user_ids": [],
        "dependency_work_package_ids": [],
        "required": True,
        "business_lifecycle": "planned",
        "current_stage_id": "",
        "stages": [],
        "bound_development_document_refs": [],
        "created_at": timestamp,
        "updated_at": timestamp,
    }


def _catalog_proposal_patch_is_no_op(
    catalog: Mapping[str, Any],
    target: Mapping[str, Any],
    patch: Mapping[str, Any],
) -> bool:
    target_kind = str(target.get("target_kind", ""))
    if target_kind == "workstream":
        current = _find_catalog_item(
            catalog.get("workstreams", []),
            "workstream_id",
            str(target.get("workstream_id", "")),
        )
    elif target_kind == "feature":
        current = _find_catalog_item(
            catalog.get("features", []),
            "feature_id",
            str(target.get("feature_id", "")),
        )
    elif target_kind == "work_package":
        current = _find_catalog_item(
            catalog.get("work_packages", []),
            "work_package_id",
            str(target.get("work_package_id", "")),
            feature_id=str(target.get("feature_id", "")),
        )
    else:
        raise PublicProjectWorkContractError(
            "public_project_work_proposal_target_kind_invalid"
        )
    if current is None:
        return False
    set_fields = patch.get("set_fields")
    if not isinstance(set_fields, Mapping) or not set_fields:
        raise PublicProjectWorkContractError(
            "public_project_work_proposal_patch_invalid"
        )
    return all(current.get(field) == value for field, value in set_fields.items())


def _find_catalog_item(
    values: Sequence[Mapping[str, Any]],
    id_field: str,
    identity: str,
    *,
    feature_id: str = "",
) -> dict[str, Any] | None:
    for value in values:
        if str(value.get(id_field, "")) != identity:
            continue
        if feature_id and str(value.get("feature_id", "")) != feature_id:
            continue
        return dict(value)
    return None


def _assert_dependency_graph_acyclic(
    graph: Mapping[str, set[str]],
    error_code: str,
) -> None:
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(identity: str) -> None:
        if identity in visited:
            return
        if identity in visiting:
            raise PublicProjectWorkConflictError(error_code)
        visiting.add(identity)
        for dependency in graph.get(identity, set()):
            visit(dependency)
        visiting.remove(identity)
        visited.add(identity)

    for identity in sorted(graph):
        visit(identity)


def _topological_catalog_features(
    features: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    by_id = {
        str(feature["feature_id"]): _json_clone(feature)
        for feature in features
    }
    ordered: list[dict[str, Any]] = []
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(feature_id: str) -> None:
        if feature_id in visited:
            return
        if feature_id in visiting:
            raise PublicProjectWorkConflictError(
                "public_project_work_feature_dependency_cycle"
            )
        feature = by_id.get(feature_id)
        if feature is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_feature_dependency_missing:"
                + feature_id
            )
        visiting.add(feature_id)
        for dependency in feature.get("dependency_feature_ids", []):
            visit(str(dependency))
        visiting.remove(feature_id)
        visited.add(feature_id)
        ordered.append(feature)

    for feature_id in sorted(by_id):
        visit(feature_id)
    return ordered


def _topological_catalog_work_packages(
    work_packages: Sequence[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    by_id = {
        str(item["work_package_id"]): item for item in work_packages
    }
    visiting: set[str] = set()
    visited: set[str] = set()
    ordered: list[Mapping[str, Any]] = []

    def visit(work_package_id: str) -> None:
        if work_package_id in visited:
            return
        if work_package_id in visiting:
            raise PublicProjectWorkConflictError(
                "public_project_work_package_dependency_cycle"
            )
        item = by_id.get(work_package_id)
        if item is None:
            raise PublicProjectWorkConflictError(
                "public_project_work_package_dependency_missing:"
                + work_package_id
            )
        visiting.add(work_package_id)
        for dependency_id in item.get(
            "dependency_work_package_ids", []
        ):
            visit(str(dependency_id))
        visiting.remove(work_package_id)
        visited.add(work_package_id)
        ordered.append(item)

    for work_package_id in sorted(by_id):
        visit(work_package_id)
    return ordered


def _catalog_target_key(target: Mapping[str, Any]) -> str:
    return ":".join(
        str(target.get(field, ""))
        for field in (
            "target_kind",
            "workstream_id",
            "feature_id",
            "work_package_id",
        )
    )


def _catalog_parent_anchor(
    item: Mapping[str, Any] | None,
) -> dict[str, Any] | None:
    if item is None:
        return None
    return {
        str(key): _json_clone(value)
        for key, value in item.items()
        if str(key) != "updated_at"
    }


def _catalog_semantic_material(
    catalog: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "schema_version": str(catalog.get("schema_version", "")),
        "project_id": str(catalog.get("project_id", "")),
        "created_at": str(catalog.get("created_at", "")),
        "workstreams": [
            _catalog_parent_anchor(item)
            for item in catalog.get("workstreams", [])
        ],
        "features": [
            _catalog_parent_anchor(item)
            for item in catalog.get("features", [])
        ],
        "work_packages": [
            _catalog_parent_anchor(item)
            for item in catalog.get("work_packages", [])
        ],
    }


def _background_catalog_candidates(
    catalog: Mapping[str, Any],
    ranked_attention_items: Sequence[Mapping[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    workstream_by_id = {
        str(workstream["workstream_id"]): workstream
        for workstream in catalog.get("workstreams", [])
    }
    feature_by_id = {
        str(feature["feature_id"]): feature
        for feature in catalog.get("features", [])
    }
    package_by_key = {
        (str(item["feature_id"]), str(item["work_package_id"])): item
        for item in catalog.get("work_packages", [])
    }
    selected_keys: list[tuple[str, str, str]] = []
    selected_key_set: set[tuple[str, str, str]] = set()
    selected_attention = [dict(attention) for attention in ranked_attention_items]
    for attention in selected_attention:
        workstream_id = str(attention.get("workstream_id", ""))
        feature_id = str(attention["feature_id"])
        work_package_id = str(attention["work_package_id"])
        closure: list[tuple[str, str, str]] = []
        if workstream_id in workstream_by_id:
            closure.append(("workstream", workstream_id, ""))
        if feature_id in feature_by_id:
            closure.append(("feature", feature_id, ""))
        if (feature_id, work_package_id) in package_by_key:
            closure.append(("work_package", feature_id, work_package_id))
        new_keys = [key for key in closure if key not in selected_key_set]
        if len(selected_key_set) + len(new_keys) > 100:
            continue
        for key in new_keys:
            selected_key_set.add(key)
            selected_keys.append(key)

    all_keys: list[tuple[str, str, str]] = [
        ("workstream", identity, "") for identity in workstream_by_id
    ] + [
        ("feature", identity, "") for identity in feature_by_id
    ] + [
        ("work_package", feature_id, work_package_id)
        for feature_id, work_package_id in package_by_key
    ]

    def source_for(key: tuple[str, str, str]) -> Mapping[str, Any]:
        if key[0] == "workstream":
            return workstream_by_id[key[1]]
        if key[0] == "feature":
            return feature_by_id[key[1]]
        return package_by_key[(key[1], key[2])]

    lifecycle_priority = {
        "active": 0,
        "planned": 1,
        "paused": 2,
        "cancelled": 3,
        "superseded": 4,
        "archived": 5,
    }
    all_keys.sort(
        key=lambda key: (
            str(source_for(key).get("updated_at", "")),
            key,
        ),
        reverse=True,
    )
    all_keys.sort(
        key=lambda key: lifecycle_priority.get(
            str(source_for(key).get("business_lifecycle", "planned")),
            6,
        )
    )
    for key in all_keys:
        if len(selected_keys) >= 100:
            break
        kind, identity, work_package_id = key
        closure: list[tuple[str, str, str]] = []
        if kind == "workstream":
            closure.append(key)
        elif kind == "feature":
            parent_feature = feature_by_id[identity]
            parent_workstream_id = str(
                parent_feature.get("workstream_id", "")
            )
            if parent_workstream_id in workstream_by_id:
                closure.append(
                    ("workstream", parent_workstream_id, "")
                )
            closure.append(key)
        else:
            parent_feature = feature_by_id.get(identity)
            if parent_feature is None:
                continue
            parent_workstream_id = str(
                parent_feature.get("workstream_id", "")
            )
            if parent_workstream_id in workstream_by_id:
                closure.append(
                    ("workstream", parent_workstream_id, "")
                )
            closure.extend(
                [
                    ("feature", identity, ""),
                    ("work_package", identity, work_package_id),
                ]
            )
        new_keys = [
            closure_key
            for closure_key in closure
            if closure_key not in selected_key_set
        ]
        if len(selected_keys) + len(new_keys) > 100:
            continue
        for closure_key in new_keys:
            selected_key_set.add(closure_key)
            selected_keys.append(closure_key)

    candidates: list[dict[str, Any]] = []
    for key in selected_keys:
        kind, identity, work_package_id = key
        source = source_for(key)
        if kind == "workstream":
            candidates.append(
                {
                    "object_kind": "workstream",
                    "workstream_id": identity,
                    "feature_id": "",
                    "work_package_id": "",
                    "title": str(source.get("title", "")),
                    "aliases": list(source.get("aliases", [])),
                    "goal_and_boundary": str(
                        source.get("goal_and_boundary", "")
                    ),
                    "business_lifecycle": str(
                        source.get("business_lifecycle", "planned")
                    ),
                    "participant_roles": {},
                    "planned_stage_ids": [],
                }
            )
            continue
        if kind == "feature":
            candidates.append(
                {
                    "object_kind": "feature",
                    "workstream_id": str(
                        source.get("workstream_id", "")
                    ),
                    "feature_id": identity,
                    "work_package_id": "",
                    "title": str(source.get("title", "")),
                    "aliases": list(source.get("aliases", [])),
                    "goal_and_boundary": str(
                        source.get("goal_and_boundary", "")
                    ),
                    "business_lifecycle": str(
                        source.get("business_lifecycle", "planned")
                    ),
                    "participant_roles": {
                        "primary_owner": [
                            str(source.get("primary_owner_user_id", ""))
                        ]
                        if source.get("primary_owner_user_id")
                        else [],
                        "participant": list(
                            source.get("participant_user_ids", [])
                        ),
                        "coordinator": list(
                            source.get("coordinator_user_ids", [])
                        ),
                    },
                    "planned_stage_ids": (
                        [str(source["current_stage_id"])]
                        if source.get("current_stage_id")
                        else []
                    ),
                }
            )
            continue
        feature_id = identity
        feature = feature_by_id.get(feature_id, {})
        candidates.append(
            {
                "object_kind": "work_package",
                "workstream_id": str(feature.get("workstream_id", "")),
                "feature_id": feature_id,
                "work_package_id": work_package_id,
                "title": str(source.get("title", "")),
                "aliases": list(source.get("aliases", [])),
                "goal_and_boundary": str(
                    source.get("goal_and_boundary", "")
                ),
                "business_lifecycle": str(
                    source.get("business_lifecycle", "planned")
                ),
                "participant_roles": {
                    "primary_owner": [
                        str(source.get("primary_owner_user_id", ""))
                    ]
                    if source.get("primary_owner_user_id")
                    else [],
                    "contributor": list(
                        source.get("contributor_user_ids", [])
                    ),
                    "reviewer": list(source.get("reviewer_user_ids", [])),
                    "tester": list(source.get("tester_user_ids", [])),
                    "acceptance_owner": list(
                        source.get("acceptance_owner_user_ids", [])
                    ),
                },
                "planned_stage_ids": [
                    str(stage["stage_id"])
                    for stage in source.get("stages", [])
                ],
            }
        )
    return selected_attention, candidates


def _context_assistant_guidance(
    pending_clarifications: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    clarification = (
        dict(pending_clarifications[0]) if pending_clarifications else None
    )
    question = str((clarification or {}).get("question", ""))
    return {
        "assistant_action": "ask_one_question" if question else "continue",
        "missing_critical_fact": question,
        "suggested_question": question,
        "must_not_ask_fields": [
            "aliases",
            "area",
            "release",
            "planned_start",
            "planned_end",
            "dependency_feature_ids",
            "dependency_work_package_ids",
            "bound_development_document_refs",
        ],
    }


def _verification_matches_policy(
    verification: Mapping[str, Any], policy: Mapping[str, Any]
) -> bool:
    if not verification:
        return False
    if verification.get("verification_policy_basis") != (
        _verification_policy_basis(policy)
    ):
        return False
    required_checks = set(
        _verification_policy_basis(policy)["required_check_ids"]
    )
    supplied_checks = {
        str(item["check_id"])
        for item in verification.get("check_results", [])
    }
    if required_checks != supplied_checks:
        return False
    result_source = dict(verification.get("result_source", {}))
    if str(result_source.get("source_kind", "")) not in set(
        policy.get("authorized_result_sources", [])
    ):
        return False
    subject = dict(verification.get("delivery_subject_selector", {}))
    subject_policy = dict(policy.get("delivery_subject_policy", {}))
    if str(subject.get("subject_kind", "")) not in set(
        subject_policy.get("allowed_subject_kinds", [])
    ):
        return False
    if subject_policy.get("require_subject_digest") and not str(
        subject.get("subject_digest", "")
    ):
        return False
    return True


def _development_status_from_facts(
    status_facts: Sequence[Mapping[str, Any]],
) -> str:
    if any(
        str(item.get("blocker_delta", "")).strip()
        for item in status_facts
    ):
        return "blocked"
    if any(bool(item.get("completion_claim")) for item in status_facts):
        return "ready_for_verification"
    if status_facts:
        return "in_progress"
    return "not_started"


def _progress_provenance_summary(
    status_facts: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    agent_reported = 0
    member_reported = 0
    agent_completion_unverified = False
    for fact in status_facts:
        source = fact.get("source", {})
        risk_flags = {
            str(item)
            for item in (
                source.get("risk_flags", [])
                if isinstance(source, Mapping)
                else []
            )
        }
        if "agent_reported_progress" in risk_flags:
            agent_reported += 1
            agent_completion_unverified = bool(
                agent_completion_unverified
                or "agent_reported_completion_unverified" in risk_flags
            )
        else:
            member_reported += 1
    provenance = (
        "mixed"
        if agent_reported and member_reported
        else "agent_reported"
        if agent_reported
        else "member_reported"
        if member_reported
        else "none"
    )
    return {
        "kind": provenance,
        "agent_reported_current_heads": agent_reported,
        "member_reported_current_heads": member_reported,
        "agent_completion_unverified": agent_completion_unverified,
    }


def _completion_claim_provenance(
    status_facts: Sequence[Mapping[str, Any]],
) -> str:
    agent_reported = False
    member_reported = False
    for fact in status_facts:
        if not bool(fact.get("completion_claim")):
            continue
        source = fact.get("source", {})
        risk_flags = {
            str(item)
            for item in (
                source.get("risk_flags", [])
                if isinstance(source, Mapping)
                else []
            )
        }
        if "agent_reported_progress" in risk_flags:
            agent_reported = True
        else:
            member_reported = True
    if agent_reported and member_reported:
        return "mixed"
    if agent_reported:
        return "agent_reported_unverified"
    if member_reported:
        return "member_reported"
    return "none"


def _latest_compact_status_text(
    status_facts: Sequence[Mapping[str, Any]], field: str
) -> str:
    selected = ""
    for fact in status_facts:
        text = " ".join(str(fact.get(field, "")).split())
        if text:
            selected = text
    if len(selected) <= 320:
        return selected
    return selected[:319].rstrip() + "…"


def _verification_policy_basis(
    policy: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "verification_kind": str(policy.get("verification_kind", "")),
        "required_check_ids": sorted(
            str(item["check_id"])
            for item in policy.get("required_checks", [])
        ),
        "authorized_result_sources": sorted(
            str(value)
            for value in policy.get("authorized_result_sources", [])
        ),
        "verification_owner_user_ids": sorted(
            str(value)
            for value in policy.get("verification_owner_user_ids", [])
        ),
        "verification_role": str(policy.get("verification_role", "")),
        "pass_condition": str(policy.get("pass_condition", "")),
        "delivery_subject_policy": _json_clone(
            policy.get("delivery_subject_policy", {})
        ),
    }


def _verification_attestor_authorized(
    verification: Mapping[str, Any],
    policy: Mapping[str, Any],
    roles_by_user: Mapping[str, Sequence[str]],
) -> bool:
    attestor_user_id = str(verification.get("attestor_user_id", ""))
    if not attestor_user_id:
        return False
    owners = {
        str(value)
        for value in policy.get("verification_owner_user_ids", [])
    }
    if attestor_user_id in owners:
        return True
    required_role = str(policy.get("verification_role", ""))
    return bool(
        required_role
        and required_role in set(roles_by_user.get(attestor_user_id, []))
    )


def _work_package_delivery_material(
    work_package: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "work_package_id": str(work_package["work_package_id"]),
        "feature_id": str(work_package["feature_id"]),
        "goal_and_boundary": str(
            work_package.get("goal_and_boundary", "")
        ),
        "verification_policy": (
            _verification_policy_basis(work_package["verification_policy"])
            if isinstance(
                work_package.get("verification_policy"), Mapping
            )
            else None
        ),
        "dependency_work_package_ids": sorted(
            str(value)
            for value in work_package.get(
                "dependency_work_package_ids", []
            )
        ),
        "bound_development_document_refs": _json_clone(
            work_package.get("bound_development_document_refs", [])
        ),
    }


def _work_package_verification_display_state(
    verification: Mapping[str, Any],
    *,
    work_package: Mapping[str, Any] | None,
    roles_by_user: Mapping[str, Sequence[str]],
    development_status: str,
    current_contribution_high_watermark: int,
) -> str:
    """Return the only verification state safe to expose as current.

    Historical attestations stay in the ledger, but passed/failed is current
    only while the exact delivery inputs, policy and attestor roster frozen by
    that attestation still match the Work Catalog and delivery heads.
    """

    verification_status = str(
        verification.get("verification_status", "missing")
    )
    if verification_status not in {"passed", "failed"}:
        return verification_status
    covered_high_watermark = int(
        verification.get("covered_contribution_high_watermark", 0) or 0
    )
    if (
        development_status != "ready_for_verification"
        or int(current_contribution_high_watermark)
        > covered_high_watermark
    ):
        return "stale_after_new_contribution"
    if work_package is None:
        return "stale_after_catalog_change"
    policy = work_package.get("verification_policy")
    if not isinstance(policy, Mapping):
        return "stale_after_catalog_change"
    if not _verification_attestor_authorized(
        verification, policy, roles_by_user
    ):
        return "stale_after_verifier_change"
    if (
        not _verification_matches_policy(verification, policy)
        or str(
            verification.get(
                "covered_work_package_delivery_digest", ""
            )
        )
        != sha256_text(
            _canonical_json(
                _work_package_delivery_material(work_package)
            )
        )
    ):
        return "stale_after_catalog_change"
    return verification_status


def _work_package_note_catalog_material(
    work_package: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        str(key): _json_clone(value)
        for key, value in work_package.items()
        if str(key) != "updated_at"
    }


def _is_delivery_relevant_contribution(
    contributor_role: str,
    contribution: Mapping[str, Any],
) -> bool:
    if contributor_role not in _DELIVERY_CONTRIBUTOR_ROLES:
        return False
    if bool(contribution.get("completion_claim")):
        return True
    return any(
        str(contribution.get(field, "")).strip()
        for field in _DELIVERY_CONTRIBUTION_TEXT_FIELDS
    )


def _is_verification_only_contribution(
    contribution: Mapping[str, Any],
) -> bool:
    if not str(contribution.get("verification_claim", "")).strip():
        return False
    if bool(contribution.get("completion_claim")):
        return False
    return not any(
        str(contribution.get(field, "")).strip()
        for field in (
            "observed_stage",
            "understanding_delta",
            "approach_delta",
            "execution_plan_delta",
            "progress_delta",
            "blocker_delta",
            "next_action_delta",
        )
    )


def _work_package_dependency_status_locked(
    db: sqlite3.Connection,
    *,
    project_id: str,
    work_package: Mapping[str, Any],
) -> tuple[list[str], list[str]]:
    declared = sorted(
        {
            str(value)
            for value in work_package.get(
                "dependency_work_package_ids", []
            )
            if str(value)
        }
    )
    if not declared:
        return [], []
    placeholders = ",".join("?" for _ in declared)
    rows = db.execute(
        f"""SELECT work_package_id, status
            FROM work_package_state
            WHERE project_id=?
              AND work_package_id IN ({placeholders})""",
        (project_id, *declared),
    ).fetchall()
    status_by_id = {
        str(row["work_package_id"]): str(row["status"])
        for row in rows
    }
    return declared, [
        dependency_id
        for dependency_id in declared
        if status_by_id.get(dependency_id) != "done"
    ]


def _render_work_package_note(
    *,
    project_id: str,
    feature_id: str,
    work_package: Mapping[str, Any],
    catalog_revision: int,
    work_package_status: str,
    contributions: Sequence[Mapping[str, Any]],
    current_status_contribution_ids: set[str],
    stage_facts: Sequence[Mapping[str, Any]],
    declared_dependency_ids: Sequence[str],
    blocking_dependency_ids: Sequence[str],
    verification: Mapping[str, Any] | None,
    verification_roles_by_user: Mapping[str, Sequence[str]],
    delivery_contribution_high_watermark: int,
) -> dict[str, Any]:
    title = str(work_package.get("title", ""))
    stage = str(work_package.get("current_stage_id", ""))
    lifecycle = str(work_package.get("business_lifecycle", "planned"))
    observed_stages = sorted(
        {
            str(item.get("observed_stage", "")).strip()
            for item in stage_facts
            if str(item.get("observed_stage", "")).strip()
        }
    )
    conflict_fields: list[str] = []
    if len(observed_stages) > 1:
        conflict_fields.append("observed_stage")
    if any(
        str(item.get("blocker_delta", "")).strip()
        for item in stage_facts
    ) and any(bool(item.get("completion_claim")) for item in stage_facts):
        conflict_fields.extend(("blocker_delta", "completion_claim"))
    review_state = "conflict" if conflict_fields else "current"
    progress_provenance = _progress_provenance_summary(
        [dict(item["payload"]) for item in contributions]
    )
    lines = [
        f"# {title}",
        "",
        "## Identity and control",
        "",
        f"- Project: `{project_id}`",
        f"- Feature: `{feature_id}`",
        f"- Work Package: `{work_package['work_package_id']}`",
        f"- Catalog revision: `{catalog_revision}`",
        f"- Primary owner: `{work_package.get('primary_owner_user_id', '')}`",
        f"- Business lifecycle: `{lifecycle}`",
        f"- Catalog planned stage (maintainer-authored): `{stage}`",
        "- Catalog stage is an observed execution fact: `false`",
        f"- Overall status: `{work_package_status}`",
        f"- Review state: `{review_state}`",
        f"- Progress provenance: `{progress_provenance['kind']}`",
        "- Agent-reported completion is authoritative verification: `false`",
        "- Conflict fields: "
        + (
            ", ".join(f"`{field}`" for field in conflict_fields)
            if conflict_fields
            else "none"
        ),
        "",
        "## Goal and boundary",
        "",
        str(work_package.get("goal_and_boundary", "")) or "No bounded goal recorded.",
    ]
    lines.extend(["", "## Observed stage facts", ""])
    if not observed_stages:
        lines.append("No current observed stage fact.")
    else:
        for item in stage_facts:
            observed_stage = str(
                item.get("observed_stage", "")
            ).strip()
            if not observed_stage:
                continue
            lines.append(
                "- "
                f"[{item.get('contributor_role', '')} / "
                f"{item.get('contributor_user_id', '')}] "
                f"`{observed_stage}`"
            )
    lines.extend(["", "## Dependency status", ""])
    if not declared_dependency_ids:
        lines.append("No declared Work Package dependency.")
    else:
        lines.append(
            "- Declared dependencies: "
            + ", ".join(
                f"`{dependency_id}`"
                for dependency_id in declared_dependency_ids
            )
        )
        lines.append(
            "- Current blocking dependencies (formal status is not done): "
            + (
                ", ".join(
                    f"`{dependency_id}`"
                    for dependency_id in blocking_dependency_ids
                )
                if blocking_dependency_ids
                else "none"
            )
        )
    sections = (
        ("Current understanding", "understanding_delta"),
        ("Technical approach summary", "approach_delta"),
        ("Execution plan", "execution_plan_delta"),
        ("Progress", "progress_delta"),
        ("Blockers", "blocker_delta"),
        ("Next actions", "next_action_delta"),
        ("Verification claims", "verification_claim"),
    )
    for heading, field in sections:
        lines.extend(["", f"## {heading}", ""])
        entries: list[tuple[Mapping[str, Any], str]] = []
        for contribution in contributions:
            if (
                field in {"blocker_delta", "next_action_delta"}
                and str(contribution["contribution_id"])
                not in current_status_contribution_ids
            ):
                continue
            text = str(contribution["payload"].get(field, "")).strip()
            if not text:
                continue
            entries.append((contribution, text))
        if not entries:
            lines.append("No current contribution.")
        for contribution, text in entries:
            source_risk_flags = {
                str(item)
                for item in dict(
                    contribution["payload"].get("source", {})
                ).get("risk_flags", [])
            }
            provenance = (
                "agent_reported_unverified"
                if "agent_reported_progress" in source_risk_flags
                else "member_reported"
            )
            lines.append(
                "- "
                f"[{contribution['contributor_role']} / "
                f"{contribution['contributor_user_id']} / "
                f"ledger {contribution['ledger_revision']} / "
                f"{provenance}] {text}"
            )
    lines.extend(["", "## Verification summary", ""])
    verification_display_status = (
        _work_package_verification_display_state(
            verification or {},
            work_package=work_package,
            roles_by_user=verification_roles_by_user,
            development_status=_development_status_from_facts(stage_facts),
            current_contribution_high_watermark=(
                delivery_contribution_high_watermark
            ),
        )
    )
    if verification:
        lines.extend(
            [
                f"- Verification revision: `{verification.get('verification_revision', 0)}`",
                f"- State: `{verification_display_status}`",
                f"- Attestation: `{verification.get('attestation_id', '')}`",
            ]
        )
        subject = dict(verification.get("delivery_subject_selector", {}))
        if subject:
            lines.append(
                "- Delivery subject: "
                f"`{subject.get('subject_kind', '')}:"
                f"{subject.get('subject_id', '')}@"
                f"{subject.get('subject_revision', '')}`"
            )
        for check in verification.get("check_results", []):
            lines.append(
                f"- `{check['check_id']}`: `{check['result']}` — "
                f"{check.get('summary', '')}"
            )
    else:
        lines.append("No authoritative verification attestation.")
    evidence: dict[tuple[str, str], dict[str, Any]] = {}
    for contribution in contributions:
        for ref in contribution["payload"].get("evidence_refs", []):
            evidence[(str(ref["evidence_ref"]), str(ref["digest"]))] = dict(ref)
    if verification:
        for check in verification.get("check_results", []):
            for ref in check.get("evidence_refs", []):
                evidence[(str(ref["evidence_ref"]), str(ref["digest"]))] = dict(ref)
    lines.extend(["", "## Evidence references", ""])
    if not evidence:
        lines.append("No registered evidence reference.")
    for ref in evidence.values():
        lines.append(
            f"- `{ref['evidence_kind']}` `{ref['evidence_ref']}` "
            f"({ref['digest']})"
        )
    lines.extend(["", "## Contribution ledger", ""])
    if not contributions:
        lines.append("No contribution has been accepted.")
    for contribution in contributions:
        risk_flags = sorted(
            {
                str(item)
                for item in dict(
                    contribution["payload"].get("source", {})
                ).get("risk_flags", [])
                if str(item)
            }
        )
        lines.append(
            "- "
            f"`{contribution['contribution_id']}` — "
            f"{contribution['contributor_user_id']} / "
            f"{contribution['contributor_role']} / "
            f"{contribution['source_kind']}:"
            f"{contribution['source_id']}@"
            f"{contribution['source_revision']} / risks="
            + (",".join(risk_flags) if risk_flags else "none")
        )
    content = "\n".join(lines).rstrip() + "\n"
    note_timestamps = [
        str(item.get("accepted_at", "")) for item in contributions
    ]
    if verification:
        note_timestamps.append(str(verification.get("occurred_at", "")))
    note_timestamps.append(str(work_package.get("updated_at", "")))
    updated_at = _latest_timestamp(note_timestamps)
    return {
        "content": content,
        "manifest_fields": {
            "title": title,
            "summary": (
                f"{work_package_status}; {len(contributions)} current "
                "contribution(s); "
                f"verification={verification_display_status}"
            ),
            "primary_owner_user_id": str(
                work_package.get("primary_owner_user_id", "")
            ),
            "business_lifecycle": lifecycle,
            "current_stage_id": stage,
            "overall_status": work_package_status,
            "freshness": "fresh",
            "review_state": review_state,
            "conflict_fields": conflict_fields,
            "progress_provenance": progress_provenance,
            "updated_at": updated_at,
        },
    }


def _feature_delivery_input_material(
    *,
    project_id: str,
    feature: Mapping[str, Any],
    packages: Sequence[Mapping[str, Any]],
    dependency_feature_statuses: Mapping[str, str],
) -> dict[str, Any]:
    return {
        "project_id": project_id,
        "feature_id": str(feature["feature_id"]),
        "feature_delivery": {
            "goal_and_boundary": str(
                feature.get("goal_and_boundary", "")
            ),
            "verification_policy": (
                _verification_policy_basis(
                    feature["verification_policy"]
                )
                if isinstance(
                    feature.get("verification_policy"), Mapping
                )
                else None
            ),
            "dependency_feature_ids": sorted(
                str(value)
                for value in feature.get("dependency_feature_ids", [])
            ),
        },
        "dependency_feature_statuses": {
            str(key): str(value)
            for key, value in sorted(dependency_feature_statuses.items())
        },
        "required_work_package_revision_set": [
            {
                "work_package_id": str(
                    entry["catalog"]["work_package_id"]
                ),
                "delivery_digest": sha256_text(
                    _canonical_json(
                        _work_package_delivery_material(entry["catalog"])
                    )
                ),
                "status": str(
                    (entry.get("state") or {}).get(
                        "status", "not_started"
                    )
                ),
                "contribution_high_watermark": int(
                    (entry.get("state") or {}).get(
                        "contribution_high_watermark", 0
                    )
                ),
                "verification_revision": int(
                    (entry.get("state") or {}).get(
                        "verification_revision", 0
                    )
                ),
            }
            for entry in packages
            if bool(entry["catalog"].get("required", True))
        ],
    }


def _feature_view_input_material(
    *,
    project_id: str,
    feature: Mapping[str, Any],
    packages: Sequence[Mapping[str, Any]],
    dependency_feature_statuses: Mapping[str, str],
    dependency_feature_updated_ats: Mapping[str, str],
    feature_verification_revision: int,
    feature_verification: Mapping[str, Any],
) -> dict[str, Any]:
    """Return every authoritative input that can change Feature Progress.

    This is intentionally broader than the delivery input used by the
    completion gate. Optional Work Packages and display-only Catalog changes
    advance the exact Feature selector, while remaining outside formal
    completion and attestation freshness semantics.
    """

    package_view_set: list[dict[str, Any]] = []
    for entry in sorted(
        packages,
        key=lambda value: str(
            value["catalog"]["work_package_id"]
        ),
    ):
        state = entry.get("state") or {}
        package_view_set.append(
            {
                "work_package_catalog": _json_clone(entry["catalog"]),
                "current_state": {
                    "canonical_resource_id": str(
                        state.get("canonical_resource_id", "")
                    ),
                    "note_revision": int(
                        state.get("note_revision", 0) or 0
                    ),
                    "note_content_hash": str(
                        state.get("note_content_hash", "")
                    ),
                    "note_contribution_high_watermark": int(
                        state.get(
                            "note_contribution_high_watermark", 0
                        )
                        or 0
                    ),
                    "contribution_high_watermark": int(
                        state.get("contribution_high_watermark", 0)
                        or 0
                    ),
                    "note_verification_revision": int(
                        state.get("note_verification_revision", 0)
                        or 0
                    ),
                    "verification_revision": int(
                        state.get("verification_revision", 0) or 0
                    ),
                    "status": str(
                        state.get("status", "not_started")
                    ),
                    "note_status": str(
                        state.get("note_status", "not_started")
                    ),
                    "note_review_state": str(
                        state.get("note_review_state", "current")
                    ),
                    "note_conflict_fields": json.loads(
                        str(state.get("note_conflict_fields_json", "[]"))
                    ),
                    "updated_at": str(state.get("updated_at", "")),
                },
                "observed_stages": sorted(
                    str(value)
                    for value in entry.get("observed_stages", [])
                    if str(value)
                ),
                "pending_merge": bool(entry.get("pending_merge", False)),
            }
        )
    return {
        "project_id": project_id,
        "feature_catalog": _json_clone(feature),
        "dependency_feature_statuses": {
            str(key): str(value)
            for key, value in sorted(
                dependency_feature_statuses.items()
            )
        },
        "dependency_feature_updated_ats": {
            str(key): str(value)
            for key, value in sorted(
                dependency_feature_updated_ats.items()
            )
        },
        "work_package_view_set": package_view_set,
        "feature_verification_revision": int(
            feature_verification_revision
        ),
        "feature_verification_state": _json_clone(
            feature_verification
        ),
    }


def _formal_work_package_done(entry: Mapping[str, Any]) -> bool:
    state = entry.get("state")
    if not isinstance(state, Mapping):
        return False
    return bool(
        int(state.get("note_revision", 0) or 0) > 0
        and str(state.get("note_status", "")) == "done"
        and str(state.get("status", "")) == "done"
        and int(state.get("note_contribution_high_watermark", 0) or 0)
        >= int(state.get("contribution_high_watermark", 0) or 0)
        and int(state.get("note_verification_revision", 0) or 0)
        == int(state.get("verification_revision", 0) or 0)
    )


def _feature_underlying_status(
    packages: Sequence[Mapping[str, Any]],
) -> str:
    statuses = [
        str((entry.get("state") or {}).get("status", "not_started"))
        for entry in packages
        if bool(entry["catalog"].get("required", True))
    ]
    if "verification_failed" in statuses:
        return "verification_failed"
    if "blocked" in statuses:
        return "blocked"
    if any(
        value in {"in_progress", "ready_for_verification", "done"}
        for value in statuses
    ):
        return "in_progress"
    return "not_started"


def _derive_feature_progress(
    *,
    project_id: str,
    catalog: Mapping[str, Any],
    feature: Mapping[str, Any],
    packages: Sequence[Mapping[str, Any]],
    feature_progress_revision: int,
    input_digest: str,
    delivery_input_digest: str,
    feature_verification: Mapping[str, Any],
    dependency_feature_statuses: Mapping[str, str],
    dependency_feature_updated_ats: Mapping[str, str],
) -> dict[str, Any]:
    statuses = {
        str(entry["catalog"]["work_package_id"]): str(
            (entry.get("state") or {}).get("status", "not_started")
        )
        for entry in packages
    }
    required_ids = [
        str(entry["catalog"]["work_package_id"])
        for entry in packages
        if bool(entry["catalog"].get("required", True))
    ]
    required_statuses = [statuses[item] for item in required_ids]
    required_status_by_id = {
        work_package_id: statuses[work_package_id]
        for work_package_id in required_ids
    }
    dependencies_done = all(
        str(value) == "done"
        for value in dependency_feature_statuses.values()
    )
    policy = feature.get("verification_policy")
    aggregation = (
        str(policy.get("aggregation_mode", ""))
        if isinstance(policy, Mapping)
        else ""
    )
    verification_status = str(
        feature_verification.get("verification_status", "missing")
    )
    verification_current = bool(
        verification_status
        and str(
            feature_verification.get(
                "covered_input_note_revision_set_digest", ""
            )
        )
        == delivery_input_digest
        and isinstance(policy, Mapping)
        and aggregation == "additional_required_checks"
        and _verification_matches_policy(feature_verification, policy)
        and _verification_attestor_authorized(
            feature_verification,
            policy,
            _feature_roles_by_user(catalog, feature),
        )
    )
    if "verification_failed" in required_statuses:
        status = "verification_failed"
    elif "blocked" in required_statuses:
        status = "blocked"
    else:
        all_required_done = bool(required_statuses) and all(
            value == "done" for value in required_statuses
        )
        all_required_ready = bool(required_statuses) and all(
            value in {"ready_for_verification", "done"}
            for value in required_statuses
        )
        if (
            all_required_done
            and dependencies_done
            and aggregation == "derived_from_required_work_packages"
        ):
            status = "done"
        elif all_required_done and dependencies_done and verification_current:
            status = {
                "passed": "done",
                "failed": "verification_failed",
            }.get(verification_status, "ready_for_verification")
        elif all_required_done and not dependencies_done:
            status = "blocked"
        elif all_required_done or all_required_ready:
            status = "ready_for_verification"
        elif any(
            value in {"in_progress", "ready_for_verification", "done"}
            for value in required_statuses
        ):
            status = "in_progress"
        else:
            status = "not_started"
    blockers = [
        work_package_id
        for work_package_id, value in required_status_by_id.items()
        if value in {"blocked", "verification_failed"}
    ]
    blockers.extend(
        f"feature:{feature_id}"
        for feature_id, dependency_status in sorted(
            dependency_feature_statuses.items()
        )
        if str(dependency_status) != "done"
    )
    ready = [
        work_package_id
        for work_package_id, value in statuses.items()
        if value == "ready_for_verification"
    ]
    conflict_work_package_ids = sorted(
        str(entry["catalog"]["work_package_id"])
        for entry in packages
        if str(
            (entry.get("state") or {}).get(
                "note_review_state", "current"
            )
        )
        == "conflict"
    )
    feature_timestamps = [
        timestamp
        for entry in packages
        for timestamp in (
            str(entry["catalog"].get("updated_at", "")),
            str((entry.get("state") or {}).get("updated_at", "")),
        )
    ]
    feature_timestamps.append(str(feature.get("updated_at", "")))
    feature_timestamps.extend(
        str(value) for value in dependency_feature_updated_ats.values()
    )
    if feature_verification:
        feature_timestamps.append(
            str(feature_verification.get("occurred_at", ""))
        )
    updated_at = _latest_timestamp(feature_timestamps)
    pending_merge = any(
        bool(entry.get("pending_merge", False))
        or _work_package_projection_pending(entry.get("state") or {})
        for entry in packages
    )
    stage_facts = []
    for entry in packages:
        work_package_id = str(
            entry["catalog"]["work_package_id"]
        )
        observed_stages = sorted(
            {
                str(value)
                for value in entry.get("observed_stages", [])
                if str(value)
            }
        )
        if observed_stages:
            stage_facts.append(
                f"{work_package_id}:" + "|".join(observed_stages)
            )
        else:
            catalog_stage = str(
                entry["catalog"].get("current_stage_id", "")
            )
            stage_facts.append(
                f"{work_package_id}:"
                + (catalog_stage or statuses[work_package_id])
            )
    implementation_reported_complete_ids = sorted(
        str(entry["catalog"]["work_package_id"])
        for entry in packages
        if any(
            bool(fact.get("completion_claim"))
            for fact in entry.get("status_facts", [])
        )
    )
    verification_pending_after_completion_claim_ids = sorted(
        work_package_id
        for work_package_id in implementation_reported_complete_ids
        if statuses.get(work_package_id) != "done"
    )
    reported_blocker_ids = sorted(
        str(entry["catalog"]["work_package_id"])
        for entry in packages
        if any(
            str(fact.get("blocker_delta", "")).strip()
            for fact in entry.get("status_facts", [])
        )
    )
    dependency_blocker_ids = sorted(
        str(entry["catalog"]["work_package_id"])
        for entry in packages
        if entry.get("blocking_dependency_ids")
    )
    work_package_status_counts: dict[str, int] = {}
    for value in statuses.values():
        work_package_status_counts[value] = (
            work_package_status_counts.get(value, 0) + 1
        )
    return {
        "schema_version": PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA,
        "project_id": project_id,
        "feature_id": str(feature["feature_id"]),
        "feature_progress_revision": int(feature_progress_revision),
        "input_note_revision_set_digest": input_digest,
        "title": str(feature.get("title", "")),
        "goal_and_boundary": str(feature.get("goal_and_boundary", "")),
        "business_lifecycle": str(
            feature.get("business_lifecycle", "planned")
        ),
        "overall_status": status,
        "active_work_packages": sorted(statuses),
        "status_by_work_package": statuses,
        "work_package_status_counts": dict(
            sorted(work_package_status_counts.items())
        ),
        "implementation_reported_complete_work_package_ids": (
            implementation_reported_complete_ids
        ),
        "verification_pending_after_completion_claim_work_package_ids": (
            verification_pending_after_completion_claim_ids
        ),
        "reported_blocker_work_package_ids": reported_blocker_ids,
        "dependency_blocker_work_package_ids": dependency_blocker_ids,
        "current_stage_summary": "; ".join(stage_facts),
        "key_blockers": blockers,
        "feature_dependency_ids": sorted(
            set(feature.get("dependency_feature_ids", []))
        ),
        "work_package_dependency_edges": sorted(
            [
                {
                    "work_package_id": str(
                        entry["catalog"]["work_package_id"]
                    ),
                    "depends_on_work_package_id": str(dependency_id),
                }
                for entry in packages
                for dependency_id in entry["catalog"].get(
                    "dependency_work_package_ids", []
                )
            ],
            key=lambda item: (
                item["work_package_id"],
                item["depends_on_work_package_id"],
            ),
        ),
        "ready_for_verification_items": ready,
        "feature_verification_summary": (
            str(feature_verification.get("verification_status", "missing"))
            if aggregation == "additional_required_checks"
            and feature_verification
            and verification_current
            else "stale_after_input_change"
            if aggregation == "additional_required_checks"
            and feature_verification
            else "done"
            if status == "done"
            else "verification_policy_missing"
            if not isinstance(feature.get("verification_policy"), Mapping)
            else status
        ),
        "feature_verification_revision": int(
            feature_verification.get("verification_revision", 0) or 0
        ),
        "freshness": "pending_merge" if pending_merge else "fresh",
        "review_state": (
            "conflict"
            if conflict_work_package_ids
            else "attention_required"
            if blockers
            else "current"
        ),
        "conflict_work_package_ids": conflict_work_package_ids,
        "updated_at": updated_at,
    }


def _normalize_projection_exact_term(value: Any) -> str:
    return " ".join(str(value).split()).casefold()


def _resolve_projection_query_target(
    db: sqlite3.Connection,
    *,
    normalized_query: str,
    where_sql: str,
    where_parameters: Sequence[Any],
) -> dict[str, str] | None:
    """Resolve one title/alias/id embedded in a natural-language query.

    A Progress question commonly wraps the exact task title in prose.  The
    sparse lexical index must not turn that into several unrelated tasks just
    because they share words such as ``receipt`` or ``query``.  Resolution is
    accepted only when the longest contained exact term identifies one object;
    independent exact terms for multiple objects keep the normal ranked result.
    """

    if not normalized_query:
        return None
    rows = db.execute(
        f"""SELECT exact_term.document_id, exact_term.term
             FROM exact_matches AS exact_term
             JOIN documents AS document USING(document_id)
             WHERE {where_sql}
               AND (
                 exact_term.term=?
                 OR (
                   length(exact_term.term)>=4
                   AND instr(?, exact_term.term)>0
                 )
               )
             ORDER BY length(exact_term.term) DESC,
                      exact_term.term, exact_term.document_id""",
        (*where_parameters, normalized_query, normalized_query),
    ).fetchall()
    if not rows:
        return None
    documents_by_term: dict[str, set[str]] = {}
    for row in rows:
        document_id = str(row["document_id"])
        term = str(row["term"])
        documents_by_term.setdefault(term, set()).add(document_id)
    strongest_by_document: dict[str, str] = {}
    for row in rows:
        document_id = str(row["document_id"])
        term = str(row["term"])
        if len(documents_by_term[term]) != 1:
            continue
        current = strongest_by_document.get(document_id, "")
        if len(term) > len(current):
            strongest_by_document[document_id] = term
    if not strongest_by_document:
        return None
    longest = max(len(term) for term in strongest_by_document.values())
    leaders = [
        document_id
        for document_id, term in strongest_by_document.items()
        if len(term) == longest
    ]
    if len(leaders) != 1:
        return None
    leader_id = leaders[0]
    leader_term = strongest_by_document[leader_id]
    for document_id, term in strongest_by_document.items():
        if document_id == leader_id:
            continue
        if term not in leader_term and leader_term not in term:
            return None
    return {"document_id": leader_id, "matched_term": leader_term}


def _projection_exact_terms(
    document: Mapping[str, Any],
    compact: Mapping[str, Any],
) -> list[str]:
    kind = str(document["object_kind"])
    values: list[Any] = [
        compact.get("title", ""),
        compact.get("aliases", []),
    ]
    if kind == "catalog":
        project_id = str(document["project_id"])
        values.extend((project_id, f"catalog:{project_id}"))
    elif kind == "feature":
        feature_id = str(document["feature_id"])
        values.extend((feature_id, f"feature:{feature_id}"))
    elif kind == "work_package":
        work_package_id = str(document["work_package_id"])
        values.extend(
            (
                work_package_id,
                f"work_package:{work_package_id}",
                f"work-package:{work_package_id}",
            )
        )
    workstream_id = str(document.get("workstream_id", ""))
    if workstream_id:
        values.extend(
            (
                workstream_id,
                f"workstream:{workstream_id}",
                compact.get("workstream_title", ""),
                compact.get("workstream_aliases", []),
            )
        )
    terms: set[str] = set()
    for value in values:
        candidates = (
            value
            if isinstance(value, Sequence)
            and not isinstance(value, (str, bytes))
            else (value,)
        )
        for candidate in candidates:
            term = _normalize_projection_exact_term(candidate)
            if term:
                terms.add(term)
    return sorted(terms)


def _assign_relation_priority(
    priorities: dict[str, int],
    user_id: Any,
    priority: int,
) -> None:
    identity = str(user_id or "")
    if not identity:
        return
    priorities[identity] = min(
        int(priority), int(priorities.get(identity, priority))
    )


def _assign_projected_role(
    roles_by_user: dict[str, set[str]],
    user_id: Any,
    role: str,
) -> None:
    identity = str(user_id or "")
    if identity:
        roles_by_user.setdefault(identity, set()).add(role)


def _work_package_roles_by_user(
    catalog: Mapping[str, Any],
    work_package: Mapping[str, Any],
) -> dict[str, list[str]]:
    roles_by_user: dict[str, set[str]] = {}
    _assign_projected_role(
        roles_by_user,
        work_package.get("primary_owner_user_id", ""),
        "primary_owner",
    )
    for field, role in (
        ("contributor_user_ids", "contributor"),
        ("reviewer_user_ids", "reviewer"),
        ("tester_user_ids", "tester"),
        ("acceptance_owner_user_ids", "acceptance_owner"),
    ):
        for user_id in work_package.get(field, []):
            _assign_projected_role(roles_by_user, user_id, role)
    feature = _find_catalog_item(
        catalog.get("features", []),
        "feature_id",
        str(work_package["feature_id"]),
    ) or {}
    for user_id in feature.get("coordinator_user_ids", []):
        _assign_projected_role(roles_by_user, user_id, "coordinator")
    return {
        user_id: sorted(roles)
        for user_id, roles in sorted(roles_by_user.items())
    }


def _verification_policy_projected_role(
    policy: Mapping[str, Any],
) -> str:
    required_role = str(policy.get("verification_role", ""))
    if required_role in {"tester", "acceptance_owner"}:
        return required_role
    return (
        "acceptance_owner"
        if str(policy.get("verification_kind", "")) == "acceptance"
        else "tester"
    )


def _feature_roles_by_user(
    catalog: Mapping[str, Any],
    feature: Mapping[str, Any],
) -> dict[str, list[str]]:
    roles_by_user: dict[str, set[str]] = {}
    _assign_projected_role(
        roles_by_user,
        feature.get("primary_owner_user_id", ""),
        "primary_owner",
    )
    for field, role in (
        ("participant_user_ids", "participant"),
        ("coordinator_user_ids", "coordinator"),
    ):
        for user_id in feature.get(field, []):
            _assign_projected_role(roles_by_user, user_id, role)
    policy = feature.get("verification_policy")
    if isinstance(policy, Mapping):
        projected_role = _verification_policy_projected_role(policy)
        for user_id in policy.get("verification_owner_user_ids", []):
            _assign_projected_role(
                roles_by_user, user_id, projected_role
            )
    feature_id = str(feature["feature_id"])
    for work_package in catalog.get("work_packages", []):
        if str(work_package.get("feature_id", "")) != feature_id:
            continue
        for user_id, roles in _work_package_roles_by_user(
            catalog, work_package
        ).items():
            for role in roles:
                _assign_projected_role(roles_by_user, user_id, role)
    return {
        user_id: sorted(roles)
        for user_id, roles in sorted(roles_by_user.items())
    }


def _work_package_relation_priorities(
    catalog: Mapping[str, Any],
    work_package: Mapping[str, Any],
) -> dict[str, int]:
    priorities: dict[str, int] = {}
    _assign_relation_priority(
        priorities, work_package.get("primary_owner_user_id", ""), 0
    )
    for field in (
        "contributor_user_ids",
        "reviewer_user_ids",
        "tester_user_ids",
        "acceptance_owner_user_ids",
    ):
        for user_id in work_package.get(field, []):
            _assign_relation_priority(priorities, user_id, 0)
    feature = _find_catalog_item(
        catalog.get("features", []),
        "feature_id",
        str(work_package["feature_id"]),
    ) or {}
    for user_id in feature.get("coordinator_user_ids", []):
        _assign_relation_priority(priorities, user_id, 0)
    return dict(sorted(priorities.items()))


def _feature_relation_priorities(
    catalog: Mapping[str, Any],
    feature: Mapping[str, Any],
) -> dict[str, int]:
    priorities: dict[str, int] = {}
    feature_id = str(feature["feature_id"])
    child_packages = [
        work_package
        for work_package in catalog.get("work_packages", [])
        if str(work_package.get("feature_id", "")) == feature_id
    ]
    policy = feature.get("verification_policy")
    if isinstance(policy, Mapping):
        for user_id in policy.get("verification_owner_user_ids", []):
            _assign_relation_priority(priorities, user_id, 0)
    for work_package in child_packages:
        _assign_relation_priority(
            priorities, work_package.get("primary_owner_user_id", ""), 1
        )
        for field in (
            "contributor_user_ids",
            "reviewer_user_ids",
            "tester_user_ids",
            "acceptance_owner_user_ids",
        ):
            for user_id in work_package.get(field, []):
                _assign_relation_priority(priorities, user_id, 1)
    if child_packages:
        for user_id in feature.get("coordinator_user_ids", []):
            _assign_relation_priority(priorities, user_id, 1)
    _assign_relation_priority(
        priorities, feature.get("primary_owner_user_id", ""), 2
    )
    for user_id in feature.get("coordinator_user_ids", []):
        _assign_relation_priority(priorities, user_id, 2)
    for user_id in feature.get("participant_user_ids", []):
        _assign_relation_priority(priorities, user_id, 2)
    return dict(sorted(priorities.items()))


def _feature_catalog_material(
    catalog: Mapping[str, Any],
    feature: Mapping[str, Any],
) -> dict[str, Any]:
    feature_id = str(feature["feature_id"])
    workstream_id = str(feature.get("workstream_id", ""))
    workstream = (
        _find_catalog_item(
            catalog.get("workstreams", []),
            "workstream_id",
            workstream_id,
        )
        if workstream_id
        else None
    )
    if workstream_id and workstream is None:
        raise PublicProjectWorkConflictError(
            "public_project_work_feature_workstream_missing"
        )
    work_packages = sorted(
        (
            _json_clone(item)
            for item in catalog.get("work_packages", [])
            if str(item.get("feature_id", "")) == feature_id
        ),
        key=lambda item: str(item["work_package_id"]),
    )
    return {
        "feature": _json_clone(feature),
        "work_packages": work_packages,
        "workstream": _json_clone(workstream),
    }


def _work_package_catalog_material(
    catalog: Mapping[str, Any],
    work_package: Mapping[str, Any],
) -> dict[str, Any]:
    feature_id = str(work_package["feature_id"])
    feature = _find_catalog_item(
        catalog.get("features", []),
        "feature_id",
        feature_id,
    )
    if feature is None:
        raise PublicProjectWorkConflictError(
            "public_project_work_package_feature_missing"
        )
    workstream_id = str(feature.get("workstream_id", ""))
    workstream = (
        _find_catalog_item(
            catalog.get("workstreams", []),
            "workstream_id",
            workstream_id,
        )
        if workstream_id
        else None
    )
    if workstream_id and workstream is None:
        raise PublicProjectWorkConflictError(
            "public_project_work_feature_workstream_missing"
        )
    return {
        "feature": _json_clone(feature),
        "work_package": _json_clone(work_package),
        "workstream": _json_clone(workstream),
    }


def _projection_selector(
    *,
    project_row: Mapping[str, Any],
    generation: int,
    object_kind: str,
    read_material: Mapping[str, Any],
    feature_id: str = "",
    work_package_id: str = "",
    feature_progress_revision: int = 0,
    input_note_revision_set_digest: str = "",
    work_package_state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    note_revision = int(
        (work_package_state or {}).get("note_revision", 0) or 0
    )
    selector = {
        "selector_version": PUBLIC_PROJECT_WORK_SELECTOR_VERSION,
        "object_kind": object_kind,
        "project_id": str(project_row["project_id"]),
        "governed_scope_ref": str(project_row["governed_scope_ref"]),
        "acl_version": int(project_row["scope_acl_version"]),
        "lifecycle_epoch": int(project_row["scope_lifecycle_epoch"]),
        "catalog_revision": int(project_row["catalog_revision"]),
        "feature_id": feature_id,
        "work_package_id": work_package_id,
        "note_canonical_resource_id": (
            str((work_package_state or {})["canonical_resource_id"])
            if note_revision > 0
            else ""
        ),
        "note_revision": note_revision,
        "note_content_hash": (
            str((work_package_state or {})["note_content_hash"])
            if note_revision > 0
            else ""
        ),
        "feature_progress_revision": int(feature_progress_revision),
        "input_note_revision_set_digest": (
            input_note_revision_set_digest
        ),
        "object_read_digest": sha256_text(
            _canonical_json(read_material)
        ),
        "query_view_generation": int(generation),
    }
    return validate_public_project_work_selector(
        selector, expected_project_id=str(project_row["project_id"])
    )


def _submission_control_for_selector(
    *,
    selector: Mapping[str, Any],
    verification_revision: int,
) -> dict[str, Any]:
    return {
        "submission_target_selector": (
            validate_public_project_work_target_selector(
                {
                    "selector_version": (
                        PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION
                    ),
                    "project_id": str(selector["project_id"]),
                    "governed_scope_ref": str(
                        selector["governed_scope_ref"]
                    ),
                    "acl_version": int(selector["acl_version"]),
                    "lifecycle_epoch": int(
                        selector["lifecycle_epoch"]
                    ),
                    "catalog_revision": int(
                        selector["catalog_revision"]
                    ),
                    "feature_id": str(selector["feature_id"]),
                    "work_package_id": str(
                        selector["work_package_id"]
                    ),
                }
            )
        ),
        "verification_revision": int(verification_revision),
    }


def _catalog_projection_document(
    catalog: Mapping[str, Any],
    *,
    selector: Mapping[str, Any],
    read_material: Mapping[str, Any],
) -> dict[str, Any]:
    project_id = str(catalog["project_id"])
    return {
        "document_id": f"catalog:{project_id}",
        "object_kind": "catalog",
        "project_id": project_id,
        "workstream_id": "",
        "milestone_id": "",
        "feature_id": "",
        "work_package_id": "",
        "owner_user_id": "",
        "relation_priorities": {},
        "roles": ["maintainer"],
        "status": "current",
        "lifecycle": "active",
        "freshness": "fresh",
        "dependencies": [],
        "selector": _json_clone(dict(selector)),
        "read_material": _json_clone(dict(read_material)),
        "default_visible": True,
        "compact": {
            "title": "Public Project Work Catalog",
            "summary": (
                f"{len(catalog.get('features', []))} feature(s), "
                f"{len(catalog.get('work_packages', []))} work package(s)"
            ),
            "aliases": [],
            "catalog_revision": int(catalog["catalog_revision"]),
        },
        "updated_at": str(catalog["updated_at"]),
    }


def _feature_projection_document(
    catalog: Mapping[str, Any],
    feature: Mapping[str, Any],
    progress: Mapping[str, Any],
    *,
    selector: Mapping[str, Any],
    read_material: Mapping[str, Any],
) -> dict[str, Any]:
    workstream_id = str(feature.get("workstream_id", ""))
    workstream = _find_catalog_item(
        catalog.get("workstreams", []),
        "workstream_id",
        workstream_id,
    ) or {}
    roles: list[str] = ["maintainer"]
    if feature.get("primary_owner_user_id"):
        roles.append("primary_owner")
    if feature.get("participant_user_ids"):
        roles.append("participant")
    if feature.get("coordinator_user_ids"):
        roles.append("coordinator")
    policy = feature.get("verification_policy")
    if isinstance(policy, Mapping) and policy.get("verification_role"):
        roles.append(str(policy["verification_role"]))
    default_visible = bool(
        str(progress["overall_status"]) != "done"
        and str(feature.get("business_lifecycle", "planned"))
        not in _TERMINAL_CATALOG_LIFECYCLES
        and str(workstream.get("business_lifecycle", "planned"))
        not in _TERMINAL_CATALOG_LIFECYCLES
    )
    return {
        "document_id": (
            f"feature:{progress['project_id']}:{progress['feature_id']}"
        ),
        "object_kind": "feature",
        "project_id": str(progress["project_id"]),
        "workstream_id": workstream_id,
        "milestone_id": str(
            feature.get("milestone_id")
            or workstream.get("milestone_id", "")
        ),
        "feature_id": str(progress["feature_id"]),
        "work_package_id": "",
        "owner_user_id": str(feature.get("primary_owner_user_id", "")),
        "relation_priorities": _feature_relation_priorities(
            catalog, feature
        ),
        "roles": sorted(set(roles)),
        "status": str(progress["overall_status"]),
        "lifecycle": str(progress["business_lifecycle"]),
        "freshness": str(progress["freshness"]),
        "dependencies": list(feature.get("dependency_feature_ids", [])),
        "selector": _json_clone(dict(selector)),
        "read_material": _json_clone(dict(read_material)),
        "default_visible": default_visible,
        "compact": {
            "title": str(feature.get("title", "")),
            "summary": str(feature.get("goal_and_boundary", "")),
            "aliases": list(feature.get("aliases", [])),
            "catalog_revision": int(catalog["catalog_revision"]),
            "feature_progress_revision": int(
                progress["feature_progress_revision"]
            ),
            "verification_state": str(
                progress["feature_verification_summary"]
            ),
            "review_state": str(progress["review_state"]),
            "conflict_work_package_ids": list(
                progress["conflict_work_package_ids"]
            ),
            "delivery_summary": {
                "formal_status": str(progress["overall_status"]),
                "work_package_status_counts": _json_clone(
                    progress.get("work_package_status_counts", {})
                ),
                "implementation_reported_complete_count": len(
                    progress.get(
                        "implementation_reported_complete_work_package_ids",
                        [],
                    )
                ),
                "verification_pending_after_completion_claim_count": len(
                    progress.get(
                        "verification_pending_after_completion_claim_work_package_ids",
                        [],
                    )
                ),
                "reported_blocker_count": len(
                    progress.get("reported_blocker_work_package_ids", [])
                ),
                "dependency_blocker_count": len(
                    progress.get("dependency_blocker_work_package_ids", [])
                ),
            },
            "milestone_id": str(feature.get("milestone_id", "")),
            "module_id": str(feature.get("module_id", "")),
            "release": str(feature.get("release", "")),
            "workstream_title": str(workstream.get("title", "")),
            "workstream_aliases": list(
                workstream.get("aliases", [])
            ),
        },
        "updated_at": str(progress["updated_at"]),
    }


def _work_package_projection_document(
    catalog: Mapping[str, Any],
    work_package: Mapping[str, Any],
    state: Mapping[str, Any],
    *,
    selector: Mapping[str, Any],
    read_material: Mapping[str, Any],
    development_status: str,
    progress_provenance: Mapping[str, Any],
    status_facts: Sequence[Mapping[str, Any]],
    observed_stages: Sequence[str],
    blocking_dependency_ids: Sequence[str],
    pending_merge: bool,
) -> dict[str, Any]:
    roles = ["maintainer"]
    for field, role in (
        ("contributor_user_ids", "contributor"),
        ("reviewer_user_ids", "reviewer"),
        ("tester_user_ids", "tester"),
        ("acceptance_owner_user_ids", "acceptance_owner"),
    ):
        if work_package.get(field):
            roles.append(role)
    if work_package.get("primary_owner_user_id"):
        roles.append("primary_owner")
    verification = json.loads(str(state["verification_state_json"]))
    feature = _find_catalog_item(
        catalog.get("features", []),
        "feature_id",
        str(work_package["feature_id"]),
    ) or {}
    workstream_id = str(feature.get("workstream_id", ""))
    workstream = _find_catalog_item(
        catalog.get("workstreams", []),
        "workstream_id",
        workstream_id,
    ) or {}
    verification_state = _work_package_verification_display_state(
        verification,
        work_package=work_package,
        roles_by_user=_work_package_roles_by_user(
            catalog, work_package
        ),
        development_status=development_status,
        current_contribution_high_watermark=int(
            state["contribution_high_watermark"]
        ),
    )
    pending = bool(
        pending_merge or _work_package_projection_pending(state)
    )
    implementation_reported_complete = any(
        bool(item.get("completion_claim")) for item in status_facts
    )
    completion_claim_provenance = _completion_claim_provenance(status_facts)
    blocked_reason_types: list[str] = []
    if any(str(item.get("blocker_delta", "")).strip() for item in status_facts):
        blocked_reason_types.append("reported_blocker")
    if blocking_dependency_ids:
        blocked_reason_types.append("dependency")
    default_visible = bool(
        str(state["status"]) != "done"
        and str(work_package.get("business_lifecycle", "planned"))
        not in _TERMINAL_CATALOG_LIFECYCLES
        and str(feature.get("business_lifecycle", "planned"))
        not in _TERMINAL_CATALOG_LIFECYCLES
        and str(workstream.get("business_lifecycle", "planned"))
        not in _TERMINAL_CATALOG_LIFECYCLES
    )
    return {
        "document_id": (
            f"work-package:{catalog['project_id']}:"
            f"{work_package['feature_id']}:"
            f"{work_package['work_package_id']}"
        ),
        "object_kind": "work_package",
        "project_id": str(catalog["project_id"]),
        "workstream_id": workstream_id,
        "milestone_id": str(
            feature.get("milestone_id")
            or workstream.get("milestone_id", "")
        ),
        "feature_id": str(work_package["feature_id"]),
        "work_package_id": str(work_package["work_package_id"]),
        "owner_user_id": str(
            work_package.get("primary_owner_user_id", "")
        ),
        "relation_priorities": _work_package_relation_priorities(
            catalog, work_package
        ),
        "roles": sorted(set(roles)),
        "status": str(state["status"]),
        "lifecycle": str(
            work_package.get("business_lifecycle", "planned")
        ),
        "freshness": "pending_merge" if pending else "fresh",
        "dependencies": list(
            work_package.get("dependency_work_package_ids", [])
        ),
        "selector": _json_clone(dict(selector)),
        "read_material": _json_clone(dict(read_material)),
        "default_visible": default_visible,
        "compact": {
            "title": str(work_package.get("title", "")),
            "summary": str(work_package.get("goal_and_boundary", "")),
            "aliases": list(work_package.get("aliases", [])),
            "catalog_revision": int(catalog["catalog_revision"]),
            "note_revision": int(state["note_revision"]),
            "verification_state": verification_state,
            "review_state": str(state["note_review_state"]),
            "conflict_fields": json.loads(
                str(state["note_conflict_fields_json"])
            ),
            "progress_provenance": _json_clone(
                dict(progress_provenance)
            ),
            "delivery_state": {
                "formal_status": str(state["status"]),
                "implementation_status": development_status,
                "implementation_reported_complete": (
                    implementation_reported_complete
                ),
                "completion_claim_provenance": completion_claim_provenance,
                "verification_status": verification_state,
                "catalog_stage_id": str(
                    work_package.get("current_stage_id", "")
                ),
                "observed_stage_ids": sorted(
                    {str(value) for value in observed_stages if str(value)}
                ),
                "blocked_reason_types": blocked_reason_types,
                "blocking_dependency_ids": list(blocking_dependency_ids),
            },
            "latest_progress": _latest_compact_status_text(
                status_facts, "progress_delta"
            ),
            "current_blocker": _latest_compact_status_text(
                status_facts, "blocker_delta"
            ),
            "next_action": _latest_compact_status_text(
                status_facts, "next_action_delta"
            ),
            "workstream_title": str(workstream.get("title", "")),
            "workstream_aliases": list(
                workstream.get("aliases", [])
            ),
        },
        "updated_at": _latest_timestamp(
            [
                str(work_package.get("updated_at", "")),
                str(state["updated_at"]),
            ]
        ),
    }


def _work_package_projection_pending(
    state: Mapping[str, Any],
) -> bool:
    return bool(
        int(state.get("note_contribution_high_watermark", 0) or 0)
        < int(state.get("contribution_high_watermark", 0) or 0)
        or int(state.get("note_verification_revision", 0) or 0)
        < int(state.get("verification_revision", 0) or 0)
        or (
            int(state.get("note_revision", 0) or 0) > 0
            and str(state.get("note_status", ""))
            != str(state.get("status", ""))
        )
    )


def _validate_selected_context_options(
    selector: Mapping[str, Any],
    *,
    operation: str,
    query: str | None,
    limit: int | None,
    start_line: int | None,
    line_count: int | None,
) -> tuple[str, int, int]:
    kind = str(selector["object_kind"])
    note_available = kind == "work_package" and int(
        selector["note_revision"]
    ) > 0
    if kind == "catalog":
        allowed_operations = {
            "summary",
            "search",
            "line_range",
            "full_text",
        }
    elif kind == "feature" or not note_available:
        allowed_operations = {"summary"}
    else:
        allowed_operations = {
            "summary",
            "search",
            "line_range",
            "full_text",
        }
    if operation not in allowed_operations:
        raise PublicProjectWorkContractError(
            f"public_project_work_{kind}_read_operation_invalid"
        )
    if limit is not None:
        raise PublicProjectWorkContractError(
            "public_project_work_exact_read_limit_forbidden"
        )

    query_allowed = operation == "search"
    if query_allowed:
        if not isinstance(query, str) or not query.strip():
            raise PublicProjectWorkContractError(
                "public_project_work_exact_search_query_required"
            )
        normalized_query = query
    else:
        if query is not None:
            raise PublicProjectWorkContractError(
                "public_project_work_exact_read_query_forbidden"
            )
        normalized_query = ""

    start_line_allowed = (
        kind == "catalog"
        and operation in {"search", "line_range", "full_text"}
    ) or (note_available and operation == "line_range")
    if start_line is not None and not start_line_allowed:
        raise PublicProjectWorkContractError(
            "public_project_work_exact_read_start_line_forbidden"
        )
    normalized_start_line = 1 if start_line is None else start_line
    if (
        isinstance(normalized_start_line, bool)
        or not isinstance(normalized_start_line, int)
        or normalized_start_line < 1
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_context_start_line_positive_required"
        )

    line_count_allowed = (
        kind == "catalog"
        and operation in {"search", "line_range", "full_text"}
    ) or (
        note_available
        and operation in {"summary", "search", "line_range"}
    )
    if line_count is not None and not line_count_allowed:
        raise PublicProjectWorkContractError(
            "public_project_work_exact_read_line_count_forbidden"
        )
    normalized_line_count = 80 if line_count is None else line_count
    maximum = 100 if kind == "catalog" else 400
    if (
        isinstance(normalized_line_count, bool)
        or not isinstance(normalized_line_count, int)
        or not 1 <= normalized_line_count <= maximum
    ):
        raise PublicProjectWorkContractError(
            "public_project_work_context_line_count_range_invalid"
        )
    return normalized_query, normalized_start_line, normalized_line_count


def _select_note_content(
    content: str,
    *,
    operation: str,
    query: str,
    start_line: int,
    line_count: int,
) -> str:
    lines = content.splitlines()
    count = max(1, min(int(line_count), 400))
    if operation == "summary":
        return "\n".join(lines[: min(count, 80)])
    if operation == "full_text":
        return content
    if operation == "line_range":
        start = max(1, int(start_line)) - 1
        return "\n".join(lines[start : start + count])
    if operation == "search":
        terms = bounded_search_query_terms(
            query,
            allow_empty=False,
            reason_prefix="public_project_work_note_query",
        )
        matches = [
            line
            for line in lines
            if all(term.casefold() in line.casefold() for term in terms)
        ]
        return "\n".join(matches[:count])
    raise PublicProjectWorkContractError(
        "public_project_work_context_operation_invalid"
    )


def _select_catalog_content(
    catalog: Mapping[str, Any],
    *,
    operation: str,
    query: str,
    start_line: int,
    line_count: int,
) -> dict[str, Any]:
    entries = [
        {"object_kind": "workstream", **_json_clone(item)}
        for item in catalog.get("workstreams", [])
    ] + [
        {"object_kind": "feature", **_json_clone(item)}
        for item in catalog.get("features", [])
    ] + [
        {"object_kind": "work_package", **_json_clone(item)}
        for item in catalog.get("work_packages", [])
    ]
    counts = {
        "workstreams": len(catalog.get("workstreams", [])),
        "features": len(catalog.get("features", [])),
        "work_packages": len(catalog.get("work_packages", [])),
        "total_objects": len(entries),
    }
    result: dict[str, Any] = {
        "operation": operation,
        "catalog_revision": int(catalog["catalog_revision"]),
        "updated_at": str(catalog["updated_at"]),
        "counts": counts,
    }
    if operation == "summary":
        result["items"] = []
        result["continuation"] = {
            "start_line": 1,
            "returned_count": 0,
            "total_count": len(entries),
            "has_more": bool(entries),
            "next_start_line": 1 if entries else None,
        }
        return result
    selected = entries
    if operation == "search":
        terms = bounded_search_query_terms(
            query,
            allow_empty=False,
            reason_prefix="public_project_work_catalog_query",
        )
        selected = [
            item
            for item in entries
            if all(
                term.casefold() in _canonical_json(item).casefold()
                for term in terms
            )
        ]
        result["query_terms"] = terms
    elif operation not in {"line_range", "full_text"}:
        raise PublicProjectWorkContractError(
            "public_project_work_context_operation_invalid"
        )
    start = max(1, int(start_line))
    count = max(1, min(int(line_count), 100))
    offset = start - 1
    page = selected[offset : offset + count]
    next_start = offset + len(page) + 1
    has_more = offset + len(page) < len(selected)
    result["items"] = page
    result["continuation"] = {
        "start_line": start,
        "requested_count": count,
        "returned_count": len(page),
        "total_count": len(selected),
        "has_more": has_more,
        "next_start_line": next_start if has_more else None,
    }
    return result


__all__ = [
    "PUBLIC_PROJECT_WORK_CONTROL_SCHEMA",
    "PUBLIC_PROJECT_WORK_INDEX_SCHEMA",
    "PUBLIC_PROJECT_WORK_PROJECTION_SCHEMA",
    "PublicProjectWorkAuthorizationError",
    "PublicProjectWorkConflictError",
    "PublicProjectWorkError",
    "PublicProjectWorkProjection",
    "PublicProjectWorkService",
    "PublicProjectWorkStaleError",
    "PublicProjectWorkStore",
    "assert_public_project_work_control_schema",
]
