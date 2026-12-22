from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
import shutil
import sqlite3
import stat
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence
import uuid

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
    GovernanceConflictError,
    GovernedScopeDirectory,
)
from ..contracts.identity import validate_user_id
from ..contracts.handbook import (
    CENTRAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
)
from ..contracts.paths import ContextPaths
from ..contracts.hybrid_search import expand_query_terms, hybrid_text_score
from ..contracts.query import (
    SEARCH_DOCUMENT_MAX_TERMS,
    SEARCH_QUERY_MAX_CHARS,
    SEARCH_QUERY_MAX_TERMS,
    sparse_search_document_terms,
    validate_search_query,
)
from ..contracts.storage import JsonStore, atomic_replace
from ..contracts.utils import now_iso, sha256_bytes, sha256_text
from ..contracts.user_knowledge import (
    CARD_TYPES,
    MAINTENANCE_STATES,
    WORK_DOMAINS,
)
from .generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    GeneratedAssetValidationError,
)
from .commit_coordinator import CommitRecoveryError
from .user_knowledge import USER_ROUTE_SCOPE
from .user_route_permissions import UserDistillationRoutePermissionStore


HANDBOOK_INDEX_SCHEMA = CENTRAL_USER_HANDBOOK_INDEX_VERSION
HANDBOOK_QUERY_LIMIT = 20
HANDBOOK_SEARCH_CANDIDATE_BUDGET = 256
HANDBOOK_SEARCH_MAX_QUERY_TERMS = SEARCH_QUERY_MAX_TERMS
HANDBOOK_SEARCH_MAX_DOCUMENT_TERMS = SEARCH_DOCUMENT_MAX_TERMS
HANDBOOK_QUERY_MAX_TEXT_CHARS = SEARCH_QUERY_MAX_CHARS
HANDBOOK_QUERY_MAX_TEXT_BYTES = 8_000
HANDBOOK_QUERY_MAX_VALUES = 24
HANDBOOK_QUERY_MAX_TOTAL_VALUES = 64
HANDBOOK_QUERY_MAX_VALUE_CHARS = 120
HANDBOOK_QUERY_MAX_VALUE_BYTES = 480
HANDBOOK_INDEX_DOCUMENT_MAX_BYTES = 512_000
HANDBOOK_QUESTION_TYPES = frozenset(
    {
        "interpret_expression",
        "compare_term_senses",
        "understand_judgment",
        "apply_method",
        "collaborate_with",
        "compare_methods",
    }
)
COMPONENT_AVAILABILITY_STATES = frozenset(
    {"available", "permission_required", "owner_offline", "missing", "stale"}
)
_TOKEN = re.compile(r"[^\W_][\w.-]{0,79}", re.UNICODE)
_INDEX_CANONICAL_RESOURCE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_INDEX_DOCUMENT_ID = re.compile(r"^hdoc_[0-9a-f]{64}$")
_CONTENT_HASH = re.compile(r"^sha256:[0-9a-f]{64}$")
_PUBLICATION_GRANT_FIELDS = frozenset(
    {
        "grant_id",
        "scope_ref",
        "exact_revision",
        "content_hash",
        "acl_version",
        "scope_lifecycle_epoch",
        "access_principals",
        "state",
        "superseded_by_revision",
    }
)


class UserHandbookError(RuntimeError):
    pass


class UserHandbookAuthorizationError(PermissionError, UserHandbookError):
    pass


class UserHandbookConflictError(UserHandbookError):
    pass


class MethodComponentResolver(Protocol):
    def resolve(
        self,
        principal: AuthenticatedPrincipal,
        component_ref: Mapping[str, Any],
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ) -> Mapping[str, Any]: ...


HandbookRerankOutcome = Mapping[str, Any]
HandbookReranker = Callable[
    [Mapping[str, Any], list[dict[str, Any]]], HandbookRerankOutcome
]


@dataclass(frozen=True)
class HandbookQuery:
    owner_user_id: str
    question_type: str = ""
    text: str = ""
    resource_types: tuple[str, ...] = ()
    work_domains: tuple[str, ...] = ()
    terms: tuple[str, ...] = ()
    problem_types: tuple[str, ...] = ()
    question_types: tuple[str, ...] = ()
    component_roles: tuple[str, ...] = ()
    governed_scope_ref: str = ""
    include_inferred: bool = True
    maintenance_states: tuple[str, ...] = ("clean",)

    def validate(self) -> None:
        for value in (
            self.owner_user_id,
            self.question_type,
            self.text,
            self.governed_scope_ref,
        ):
            if not isinstance(value, str):
                raise ValueError("handbook_query_scalar_invalid")
        if not isinstance(self.include_inferred, bool):
            raise ValueError("handbook_include_inferred_invalid")
        if self.owner_user_id:
            try:
                normalized = validate_user_id(self.owner_user_id)
            except ValueError as exc:
                raise ValueError("handbook_owner_user_id_invalid") from exc
            if normalized != self.owner_user_id:
                raise ValueError("handbook_owner_user_id_invalid")
        if self.question_type and self.question_type not in HANDBOOK_QUESTION_TYPES:
            raise ValueError("handbook_question_type_invalid")
        if (
            len(self.text) > HANDBOOK_QUERY_MAX_TEXT_CHARS
            or len(self.text.encode("utf-8")) > HANDBOOK_QUERY_MAX_TEXT_BYTES
        ):
            raise ValueError("handbook_query_text_limit_exceeded")
        if (
            len(self.governed_scope_ref) > HANDBOOK_QUERY_MAX_VALUE_CHARS
            or len(self.governed_scope_ref.encode("utf-8"))
            > HANDBOOK_QUERY_MAX_VALUE_BYTES
        ):
            raise ValueError("handbook_query_scope_limit_exceeded")
        groups = (
            self.resource_types,
            self.work_domains,
            self.terms,
            self.problem_types,
            self.question_types,
            self.component_roles,
            self.maintenance_states,
        )
        if any(not isinstance(values, (tuple, list)) for values in groups):
            raise ValueError("handbook_query_array_invalid")
        if any(len(values) > HANDBOOK_QUERY_MAX_VALUES for values in groups):
            raise ValueError("handbook_query_array_limit_exceeded")
        if sum(len(values) for values in groups) > HANDBOOK_QUERY_MAX_TOTAL_VALUES:
            raise ValueError("handbook_query_total_values_limit_exceeded")
        for values in groups:
            for value in values:
                if not isinstance(value, str) or not value.strip():
                    raise ValueError("handbook_query_value_invalid")
                if (
                    len(value) > HANDBOOK_QUERY_MAX_VALUE_CHARS
                    or len(value.encode("utf-8"))
                    > HANDBOOK_QUERY_MAX_VALUE_BYTES
                ):
                    raise ValueError("handbook_query_value_limit_exceeded")
        if set(self.resource_types) - CARD_TYPES:
            raise ValueError("handbook_resource_type_invalid")
        if set(self.work_domains) - WORK_DOMAINS:
            raise ValueError("handbook_work_domain_invalid")
        if set(self.maintenance_states) - MAINTENANCE_STATES:
            raise ValueError("handbook_maintenance_state_invalid")
        validate_search_query(
            " ".join((self.text, *self.terms)),
            reason_prefix="handbook_query",
        )


@dataclass(frozen=True)
class _VisibleCard:
    candidate_ref_id: str
    canonical_resource_id: str
    owner_user_id: str
    resource_type: str
    resolved_revision: int
    content_hash: str
    confirmation_state: str
    maintenance_state: str
    scope_ref: str
    grant_id: str
    grant_state: str
    revision_index: Mapping[str, Any]
    projection: Mapping[str, Any]
    score: int = field(default=0)


class UserCollaborationHandbook:
    """ACL-filtered derived view over canonical User Knowledge revisions.

    The Generated Asset Repository remains the only content, head, lifecycle and
    publication fact source.  Handbook indexes are compact, disposable recall
    accelerators and are never used to authorize a caller.
    """

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        generated_repository: CentralGeneratedAssetRepository,
        scope_directory: GovernedScopeDirectory,
        route_permissions: UserDistillationRoutePermissionStore | None = None,
        reranker: HandbookReranker | None = None,
        component_resolver: MethodComponentResolver | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.repository = generated_repository
        self.scope_directory = scope_directory
        self.reranker = reranker
        self.component_resolver = component_resolver
        self.route_permissions = route_permissions or (
            UserDistillationRoutePermissionStore(self.paths)
        )
        self.store = JsonStore(self.paths)
        self.index_state_path = self.paths.team_root / "indexes" / "user-handbook" / "state.json"

    def rebuild_index(self) -> dict[str, Any]:
        """Rebuild one bounded generation from only the currently visible heads."""

        # The source snapshot, generation write and pointer switch share the
        # same global lock as physical purge.  A delete can therefore only
        # happen wholly before or wholly after this rebuild; it can never
        # leave a generation written from pre-delete facts after purge.
        with self.store.lock():
            catalog = self.repository._catalog(USER_ROUTE_SCOPE)
            high_watermark = int(catalog.get("high_watermark", 0) or 0)
            feed_high_watermark = int(
                self.repository._feed_state(USER_ROUTE_SCOPE).get(
                    "high_watermark", 0
                )
                or 0
            )
            documents: list[dict[str, Any]] = []
            indexed_owners: set[str] = set()
            skipped_resource_count = 0
            skipped_revision_count = 0
            oversized_document_count = 0
            entries = catalog.get("entries", [])
            if not isinstance(entries, list):
                raise UserHandbookConflictError("handbook_catalog_entries_invalid")
            for manifest_value in entries:
                if not isinstance(manifest_value, Mapping):
                    skipped_resource_count += 1
                    continue
                manifest = dict(manifest_value)
                if manifest.get("route_scope") != USER_ROUTE_SCOPE:
                    continue
                if manifest.get("lifecycle_status", "active") != "active":
                    continue
                resource_type = str(manifest.get("resource_type", ""))
                if resource_type not in CARD_TYPES:
                    continue
                canonical_id = str(manifest.get("canonical_resource_id", ""))
                owner_user_id = self._manifest_owner(manifest)
                try:
                    if _INDEX_CANONICAL_RESOURCE_ID.fullmatch(canonical_id) is None:
                        raise ValueError("handbook_canonical_resource_id_invalid")
                    normalized_owner = validate_user_id(owner_user_id)
                    if normalized_owner != owner_user_id:
                        raise ValueError("handbook_owner_user_id_invalid")
                    heads = self.repository.get_heads(canonical_id)
                    if not isinstance(heads, Mapping):
                        raise ValueError("handbook_heads_invalid")
                    references = self._head_revision_partitions(
                        heads,
                        owner_user_id,
                    )
                except (
                    CommitRecoveryError,
                    GeneratedAssetValidationError,
                    OSError,
                    UnicodeError,
                    TypeError,
                    ValueError,
                    OverflowError,
                    RecursionError,
                ):
                    skipped_resource_count += 1
                    continue

                for (revision, expected_hash), partition_keys in sorted(
                    references.items()
                ):
                    try:
                        metadata = self.repository.get_revision_metadata(
                            canonical_id,
                            revision,
                        )
                        access = self.repository.get_revision_access(
                            canonical_id,
                            revision,
                        )
                        if not isinstance(metadata, Mapping) or not isinstance(
                            access,
                            Mapping,
                        ):
                            raise ValueError("handbook_revision_facts_missing")
                        content_hash = str(
                            metadata.get("canonical_content_hash", "")
                        )
                        if (
                            _CONTENT_HASH.fullmatch(content_hash) is None
                            or content_hash != expected_hash
                        ):
                            raise ValueError("handbook_head_revision_hash_mismatch")
                        raw = self.repository.coordinator.read_committed_bytes(
                            self.repository._revision_body_target(
                                canonical_id,
                                revision,
                                content_hash,
                            )
                        )
                        if sha256_bytes(raw) != content_hash:
                            raise ValueError("handbook_revision_body_hash_mismatch")
                        content = raw.decode("utf-8")
                        revision_manifest = metadata.get(
                            "revision_manifest_snapshot"
                        )
                        if not isinstance(revision_manifest, Mapping):
                            raise ValueError(
                                "handbook_revision_manifest_snapshot_missing"
                            )
                        structured = self._index_revision_projection(
                            revision_manifest
                        )
                        # Primary Handbook recall is built only from governed
                        # person-search projections.  The exact Markdown body
                        # and origin examples remain readable metadata, but
                        # must not create thousands of project-local terms or
                        # make a source Route name dominate person recall.
                        lexical_values: list[Any] = [
                            metadata.get("summary", ""),
                        ]
                        for key in (
                            "title",
                            "surface_terms",
                            "transferable_application_contexts",
                            "person_specific_delta",
                            "domain_tags",
                            "problem_types",
                            "question_types",
                            "future_use_questions",
                        ):
                            value = structured.get(key, "")
                            lexical_values.extend(
                                value if isinstance(value, list) else [value]
                            )
                        revision_projection = {
                            "canonical_revision": revision,
                            "canonical_content_hash": content_hash,
                            "summary": str(metadata.get("summary", ""))[
                                :12_000
                            ],
                            "confirmation_state": str(
                                access.get("confirmation_state", "inferred")
                            ),
                            "updated_at": str(
                                access.get("updated_at")
                                or metadata.get("generated_at")
                                or ""
                            ),
                            "lexical_terms": sorted(
                                self._tokens(*lexical_values)
                            )[:1000],
                            **structured,
                        }
                        document_id = _handbook_document_id(
                            canonical_id,
                            revision,
                        )
                        document = {
                            "document_id": document_id,
                            "canonical_resource_id": canonical_id,
                            "owner_user_id": owner_user_id,
                            "resource_type": resource_type,
                            "indexed_revision": revision,
                            "indexed_content_hash": content_hash,
                            "partition_keys": sorted(partition_keys),
                            "revision": revision_projection,
                        }
                        encoded = json.dumps(
                            document,
                            ensure_ascii=False,
                            sort_keys=True,
                            separators=(",", ":"),
                        )
                    except (
                        CommitRecoveryError,
                        GeneratedAssetValidationError,
                        OSError,
                        UnicodeError,
                        TypeError,
                        ValueError,
                        OverflowError,
                        RecursionError,
                    ):
                        skipped_revision_count += 1
                        continue
                    if (
                        len(encoded.encode("utf-8"))
                        > HANDBOOK_INDEX_DOCUMENT_MAX_BYTES
                    ):
                        oversized_document_count += 1
                        skipped_revision_count += 1
                        continue
                    documents.append(document)
                    indexed_owners.add(owner_user_id)

            generation_id = f"handbook_{uuid.uuid4().hex}"
            rebuilt_at = now_iso()
            sqlite_bytes = _handbook_search_sqlite_bytes(
                generation_id=generation_id,
                documents=documents,
            )
            sqlite_path = self._search_sqlite_path(generation_id)
            self._write_index_bytes(sqlite_path, sqlite_bytes)
            self.store.write_json(
                self.index_state_path,
                {
                    "schema_version": HANDBOOK_INDEX_SCHEMA,
                    "generation_id": generation_id,
                    "source_high_watermark": high_watermark,
                    "source_feed_high_watermark": feed_high_watermark,
                    "owner_count": len(indexed_owners),
                    "document_count": len(documents),
                    "skipped_resource_count": skipped_resource_count,
                    "skipped_revision_count": skipped_revision_count,
                    "oversized_document_count": oversized_document_count,
                    "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
                    "query_term_limit": HANDBOOK_SEARCH_MAX_QUERY_TERMS,
                    "rebuilt_at": rebuilt_at,
                },
            )
            self._prune_index_generations(generation_id, keep=3)
        return {
            "status": "rebuilt",
            "generation_id": generation_id,
            "source_high_watermark": high_watermark,
            "source_feed_high_watermark": feed_high_watermark,
            "owner_count": len(indexed_owners),
            "document_count": len(documents),
            "skipped_resource_count": skipped_resource_count,
            "skipped_revision_count": skipped_revision_count,
            "oversized_document_count": oversized_document_count,
            "derived_index_only": True,
            "stores_full_content": False,
            "current_head_revisions_only": True,
            "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
            "index_kind": HANDBOOK_INDEX_SCHEMA,
        }

    def invalidate_owner(self, owner_user_id: str) -> dict[str, Any]:
        """Physically remove the global derived generation for any owner change."""

        try:
            normalized = validate_user_id(owner_user_id)
        except ValueError as exc:
            raise ValueError("handbook_owner_user_id_invalid") from exc
        if normalized != owner_user_id:
            raise ValueError("handbook_owner_user_id_invalid")
        purged = purge_user_handbook_index(self.paths)
        return {
            "status": "invalidated",
            "owner_user_id": owner_user_id,
            "removed": bool(purged["removed"]),
            "removed_generation_count": int(
                purged["removed_generation_count"]
            ),
            "derived_index_only": True,
        }

    @staticmethod
    def _head_revision_partitions(
        heads: Mapping[str, Any],
        owner_user_id: str,
    ) -> dict[tuple[int, str], set[str]]:
        references: dict[tuple[int, str], set[str]] = {}

        def add(ref: Any, partitions: set[str]) -> None:
            if not isinstance(ref, Mapping):
                return
            raw_revision = ref.get("canonical_revision", 0)
            if isinstance(raw_revision, bool) or not isinstance(
                raw_revision,
                int,
            ):
                raise ValueError("handbook_head_revision_invalid")
            revision = int(raw_revision)
            content_hash = str(ref.get("canonical_content_hash", ""))
            if revision < 1 or _CONTENT_HASH.fullmatch(content_hash) is None:
                raise ValueError("handbook_head_selector_invalid")
            references.setdefault((revision, content_hash), set()).update(
                partitions
            )

        latest_shared = heads.get("latest_shared", {})
        if not isinstance(latest_shared, Mapping):
            raise ValueError("handbook_shared_heads_invalid")
        for grant in latest_shared.values():
            if not isinstance(grant, Mapping):
                raise ValueError("handbook_shared_head_invalid")
            if grant.get("state") != "active":
                continue
            scope_ref = str(grant.get("scope_ref", "")).strip()
            acl_version = int(grant.get("acl_version", 0) or 0)
            lifecycle_epoch = int(
                grant.get("scope_lifecycle_epoch", 0) or 0
            )
            shared_partition = _handbook_shared_scope_partition(
                scope_ref,
                acl_version,
                lifecycle_epoch,
            )
            owner_partition = _handbook_shared_scope_partition(
                scope_ref,
                acl_version,
                lifecycle_epoch,
                owner_user_id=owner_user_id,
            )
            if not shared_partition or not owner_partition:
                continue
            add(
                grant,
                {owner_partition, shared_partition},
            )
        return references

    def search(
        self,
        principal: AuthenticatedPrincipal,
        query: HandbookQuery,
        *,
        limit: int = 8,
        remaining_budget_ms: int | None = None,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        query.validate()
        if remaining_budget_ms is not None and (
            isinstance(remaining_budget_ms, bool)
            or not isinstance(remaining_budget_ms, int)
            or not 1 <= int(remaining_budget_ms) <= 120_000
        ):
            raise ValueError("handbook_remaining_budget_ms_invalid")
        if not query.owner_user_id and not any(
            (
                query.text.strip(),
                query.terms,
                query.problem_types,
                query.question_types,
                query.component_roles,
                query.resource_types,
                query.work_domains,
                query.question_type,
            )
        ):
            return self._unknown(
                query,
                "owner_or_work_question_required",
                search_metrics=self._empty_search_metrics(),
            )
        page_limit = max(1, min(int(limit), HANDBOOK_QUERY_LIMIT))

        # Recall is a fixed-size, coarse partition lookup.  Every recalled id
        # is then re-read from canonical facts and authorized against current
        # heads, revision access, publication grant and governed scope state.
        try:
            recalled = self._handbook_candidates(principal, query)
        except UserHandbookConflictError:
            return self._unknown(
                query,
                "handbook_search_index_unavailable",
                search_metrics=self._empty_search_metrics(),
            )
        metrics = {
            key: recalled[key]
            for key in (
                "candidate_scan_budget",
                "candidate_scanned",
                "candidate_total_hint",
                "truncated",
                "index_kind",
                "catalog_version",
            )
        }
        if not recalled["entries"]:
            return self._unknown(
                query,
                "insufficient_owner_specific_evidence"
                if query.owner_user_id
                else "insufficient_authorized_cross_owner_evidence",
                search_metrics=metrics,
            )

        visible: list[_VisibleCard] = []
        for indexed_entry in recalled["entries"]:
            canonical_id = str(indexed_entry.get("canonical_resource_id", ""))
            try:
                manifest = self.repository.get_manifest(canonical_id)
            except (
                CommitRecoveryError,
                GeneratedAssetValidationError,
                OSError,
                UnicodeError,
                TypeError,
                ValueError,
                OverflowError,
                RecursionError,
            ):
                continue
            if not isinstance(manifest, Mapping):
                continue
            owner_user_id = self._manifest_owner(manifest)
            if (
                manifest.get("route_scope") != USER_ROUTE_SCOPE
                or manifest.get("lifecycle_status", "active") != "active"
                or manifest.get("resource_type") not in CARD_TYPES
                or str(indexed_entry.get("canonical_resource_id", ""))
                != canonical_id
                or str(indexed_entry.get("owner_user_id", ""))
                != owner_user_id
                or str(indexed_entry.get("resource_type", ""))
                != str(manifest.get("resource_type", ""))
                or (query.owner_user_id and owner_user_id != query.owner_user_id)
            ):
                continue
            try:
                projections = (
                    self.repository._catalog_projections_for_principal(
                        principal,
                        manifest,
                        governed_scope_ref=query.governed_scope_ref,
                        shared_only=True,
                    )
                )
            except (
                CommitRecoveryError,
                GeneratedAssetValidationError,
                OSError,
                UnicodeError,
                TypeError,
                ValueError,
                OverflowError,
                RecursionError,
            ):
                continue
            for projection in projections:
                try:
                    card = self._visible_card(
                        principal,
                        query,
                        projection,
                        indexed_entry,
                    )
                except (
                    CommitRecoveryError,
                    GeneratedAssetValidationError,
                    OSError,
                    UnicodeError,
                    TypeError,
                    ValueError,
                    OverflowError,
                    RecursionError,
                ):
                    continue
                if card is not None:
                    visible.append(card)
        if not visible:
            return self._unknown(
                query,
                "insufficient_owner_specific_evidence"
                if query.owner_user_id
                else "insufficient_authorized_cross_owner_evidence",
                search_metrics=metrics,
            )

        ranked = sorted(visible, key=lambda item: item.candidate_ref_id)
        ranked.sort(key=lambda item: str(item.revision_index.get("updated_at", "")), reverse=True)
        ranked.sort(key=lambda item: item.score, reverse=True)
        ranked = ranked[:page_limit]
        compact = [self._compact_card(item) for item in ranked]
        rerank_status = "not_needed"
        ranking_resolution = "not_needed"
        ranking_reason = "semantic_rerank_not_needed"
        semantic_applied = False
        deterministic_fallback = False
        deadline_exhausted = False
        clarification_questions: list[str] = []
        rerank_needed = self._rerank_needed(query, ranked)
        if rerank_needed and self.reranker is None:
            rerank_status = "not_configured"
            ranking_resolution = "deterministic_fallback"
            ranking_reason = "handbook_reranker_not_configured"
            deterministic_fallback = True
            clarification_questions = self._rerank_clarification_questions(query)
        elif rerank_needed and self.reranker is not None:
            allowed = {item["candidate_ref_id"]: item for item in compact}
            rerank_query = self._query_payload(query)
            # This is an internal adapter hint.  It never enters the provider
            # prompt and is not part of the public Handbook query contract.
            if remaining_budget_ms is not None:
                rerank_query["_remaining_budget_ms"] = remaining_budget_ms
            try:
                raw_outcome = self.reranker(rerank_query, compact)
                if isinstance(raw_outcome, Mapping):
                    requested_order_raw = raw_outcome.get("resource_ids", [])
                    if not isinstance(requested_order_raw, list):
                        raise ValueError("handbook_rerank_resource_ids_invalid")
                    requested_order = requested_order_raw
                    requested_resolution = str(
                        raw_outcome.get(
                            "ranking_resolution", "deterministic_fallback"
                        )
                    )
                    if requested_resolution not in {
                        "semantic_applied",
                        "deterministic_fallback",
                        "deadline_exhausted",
                    }:
                        raise ValueError("handbook_ranking_resolution_invalid")
                    ranking_resolution = requested_resolution
                    ranking_reason = str(raw_outcome.get("reason", ""))
                    semantic_applied = bool(
                        raw_outcome.get("semantic_applied", False)
                    )
                    deterministic_fallback = bool(
                        raw_outcome.get("deterministic_fallback", False)
                    )
                    deadline_exhausted = bool(
                        raw_outcome.get("deadline_exhausted", False)
                    )
                    expected_flags = (
                        requested_resolution == "semantic_applied",
                        requested_resolution == "deterministic_fallback",
                        requested_resolution == "deadline_exhausted",
                    )
                    if (
                        semantic_applied,
                        deterministic_fallback,
                        deadline_exhausted,
                    ) != expected_flags:
                        raise ValueError("handbook_rerank_resolution_flags_conflict")
                else:
                    raise ValueError("handbook_rerank_outcome_object_required")
                ordered: list[dict[str, Any]] = []
                used: set[str] = set()
                for candidate_ref_id in requested_order:
                    key = str(candidate_ref_id)
                    if key in allowed and key not in used:
                        ordered.append(allowed[key])
                        used.add(key)
                ordered.extend(
                    item
                    for item in compact
                    if item["candidate_ref_id"] not in used
                )
                compact = ordered
                rerank_status = (
                    "applied"
                    if semantic_applied
                    else "deadline_exhausted"
                    if deadline_exhausted
                    else "unavailable"
                )
                if not semantic_applied:
                    clarification_questions = self._rerank_clarification_questions(
                        query
                    )
            except Exception as exc:
                rerank_status = "unavailable"
                ranking_resolution = "deterministic_fallback"
                ranking_reason = f"{type(exc).__name__}:{exc}"
                semantic_applied = False
                deterministic_fallback = True
                deadline_exhausted = False
                clarification_questions = self._rerank_clarification_questions(
                    query
                )
        ranking_partial = rerank_needed and not semantic_applied
        result_status = "partial" if ranking_partial else "ok"
        return {
            "status": result_status,
            "reason": ranking_reason if ranking_partial else "",
            "retryable": bool(
                ranking_partial and rerank_status != "not_configured"
            ),
            "owner_user_id": query.owner_user_id,
            "search_scope": "owner" if query.owner_user_id else "authorized_owners",
            "results": compact,
            "count": len(compact),
            "rerank_status": rerank_status,
            "reranker_invoked": rerank_needed and self.reranker is not None,
            "semantic_judgment_completed": semantic_applied,
            "ranking_resolution": ranking_resolution,
            "ranking_reason": ranking_reason,
            "semantic_applied": semantic_applied,
            "deterministic_fallback": deterministic_fallback,
            "deadline_exhausted": deadline_exhausted,
            "clarification_questions": clarification_questions,
            "acl_filtered_before_ranking": True,
            "exact_revision_results": True,
            "evidence_content_read": False,
            **metrics,
        }

    def read_exact(
        self,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        *,
        exact_revision: int,
        operation: str = "full_text",
        expected_content_hash: str = "",
        scope_ref: str = "",
        grant_id: str = "",
        start_line: int = 1,
        line_count: int = 80,
        query: str = "",
    ) -> dict[str, Any]:
        self._require_principal(principal)
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="handbook_query",
            )
        if int(exact_revision) < 1:
            raise ValueError("handbook_exact_revision_required")
        manifest = self.repository.get_manifest(canonical_resource_id)
        if not manifest or manifest.get("route_scope") != USER_ROUTE_SCOPE:
            raise FileNotFoundError("handbook_card_not_found")
        if manifest.get("lifecycle_status", "active") != "active":
            raise UserHandbookAuthorizationError("handbook_card_inactive")
        if manifest.get("resource_type") not in CARD_TYPES:
            raise UserHandbookAuthorizationError("handbook_card_type_invalid")
        metadata = self.repository.get_revision_metadata(canonical_resource_id, int(exact_revision))
        access = self.repository.get_revision_access(canonical_resource_id, int(exact_revision))
        if not metadata or not access:
            raise FileNotFoundError("handbook_exact_revision_not_found")
        content_hash = str(metadata.get("canonical_content_hash", ""))
        if expected_content_hash and expected_content_hash != content_hash:
            raise UserHandbookConflictError("handbook_exact_revision_hash_conflict")
        owner_user_id = self._manifest_owner(manifest)
        is_owner = owner_user_id == principal.user_id
        if not is_owner and not self.route_permissions.is_enabled(
            owner_user_id,
            principal.team_id,
        ):
            raise UserHandbookAuthorizationError(
                "owner_disabled_user_distillation_route"
            )
        heads = self.repository.get_heads(canonical_resource_id)
        if not scope_ref or not grant_id:
            raise UserHandbookAuthorizationError(
                "handbook_scope_and_grant_required"
            )
        head_grant = dict(
            dict(heads.get("latest_shared", {})).get(grant_id, {})
        )
        if not head_grant or head_grant.get("scope_ref") != scope_ref:
            raise UserHandbookAuthorizationError(
                "handbook_current_shared_head_required"
            )
        if (
            int(head_grant.get("canonical_revision", 0) or 0)
            != int(exact_revision)
            or str(head_grant.get("canonical_content_hash", ""))
            != content_hash
        ):
            raise UserHandbookConflictError(
                "handbook_current_shared_head_stale"
            )
        if head_grant.get("state") not in {"active", "needs_refresh"}:
            raise UserHandbookAuthorizationError(
                "handbook_current_shared_head_inactive"
            )
        grant = dict(access.get("publication_grants", {})).get(
            grant_id,
            {},
        )
        self._require_closed_publication_grant(grant)
        if not grant or grant.get("scope_ref") != scope_ref:
            raise UserHandbookAuthorizationError(
                "handbook_exact_publication_grant_required"
            )
        if (
            int(grant.get("exact_revision", 0) or 0)
            != int(exact_revision)
            or str(grant.get("content_hash", "")) != content_hash
        ):
            raise UserHandbookConflictError(
                "handbook_exact_publication_grant_stale"
            )
        grant_state = str(head_grant.get("state", ""))
        if str(grant.get("state", "")) != grant_state:
            raise UserHandbookConflictError(
                "handbook_publication_grant_state_conflict"
            )
        if grant_state not in {"active", "needs_refresh"}:
            raise UserHandbookAuthorizationError(
                "handbook_publication_grant_inactive"
            )
        self._authorize_scope(principal, scope_ref, grant, "read")

        try:
            result = self.repository.read(
                principal,
                canonical_resource_id,
                exact_revision=int(exact_revision),
                operation=operation,
                scope_ref=scope_ref,
                grant_id=grant_id,
                start_line=start_line,
                line_count=line_count,
                query=query,
            )
        except (GeneratedAssetAuthorizationError, GovernanceAuthorizationError) as exc:
            raise UserHandbookAuthorizationError(str(exc)) from exc
        result.update(
            {
                "exact_revision": int(exact_revision),
                "owner_user_id": owner_user_id,
                "resource_type": manifest.get("resource_type", ""),
                "confirmation_state": access.get("confirmation_state", "inferred"),
                "maintenance_state": (
                    "needs_refresh"
                    if grant_state == "needs_refresh"
                    else manifest.get("maintenance_state", "clean")
                ),
                "scope_ref": scope_ref,
                "grant_id": grant_id,
                "grant_state": grant_state,
                "inferred": access.get("confirmation_state") != "owner_confirmed",
                "inferred_notice": (
                    "system_inferred_from_work_evidence"
                    if access.get("confirmation_state") != "owner_confirmed"
                    else ""
                ),
                "raw_evidence_read": False,
            }
        )
        return result

    def resolve_step_components(
        self,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        *,
        exact_revision: int,
        expected_content_hash: str = "",
        step_key: str,
        operation: str,
        scope_ref: str = "",
        grant_id: str = "",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> dict[str, Any]:
        if not step_key.strip():
            raise ValueError("handbook_component_step_key_required")
        if re.fullmatch(r"sha256:[0-9a-f]{64}", expected_content_hash) is None:
            raise ValueError("handbook_expected_content_hash_required")
        if operation not in {
            "availability",
            "summary",
            "person_specific_delta",
            "search",
            "line_range",
            "full_text",
        }:
            raise ValueError("handbook_component_operation_invalid")
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="handbook_component_query",
            )
        if operation in {"line_range", "full_text"} and (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or start_line < 1
            or isinstance(line_count, bool)
            or not isinstance(line_count, int)
            or not 1 <= line_count <= 500
        ):
            raise ValueError("handbook_component_line_range_invalid")
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or not 1 <= max_results <= 50
        ):
            raise ValueError("handbook_component_max_results_invalid")
        card = self.read_exact(
            principal,
            canonical_resource_id,
            exact_revision=exact_revision,
            operation="summary",
            expected_content_hash=expected_content_hash,
            scope_ref=scope_ref,
            grant_id=grant_id,
        )
        if card.get("resource_type") != "user_method_playbook":
            raise ValueError("handbook_components_require_method_playbook")
        metadata = self.repository.get_revision_metadata(
            canonical_resource_id,
            int(exact_revision),
        )
        if (
            not metadata
            or str(metadata.get("canonical_content_hash", ""))
            != str(card.get("content_hash", ""))
        ):
            raise UserHandbookConflictError(
                "handbook_component_revision_metadata_conflict"
            )
        revision_manifest = metadata.get("revision_manifest_snapshot")
        if not isinstance(revision_manifest, Mapping):
            raise UserHandbookConflictError(
                "handbook_component_revision_manifest_missing"
            )
        revision_projection = self._structured_revision_projection(
            revision_manifest
        )
        components = [
            dict(item)
            for item in revision_projection.get("method_component_refs", [])
            if str(item.get("step_key", "")) == step_key
        ]
        resolved = [
            self._resolve_component(
                principal,
                component,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
            )
            for component in components
        ]
        return {
            "status": "ok",
            "canonical_resource_id": canonical_resource_id,
            "exact_revision": exact_revision,
            "expected_content_hash": expected_content_hash,
            "owner_user_id": str(card.get("owner_user_id", "")),
            "scope_ref": scope_ref,
            "grant_id": grant_id,
            "step_key": step_key,
            "operation": operation,
            "components": resolved,
            "component_count": len(resolved),
            "lazy_step_only": True,
            "raw_evidence_read": False,
        }

    def _handbook_candidates(
        self,
        principal: AuthenticatedPrincipal,
        query: HandbookQuery,
    ) -> dict[str, Any]:
        try:
            state = self._load_current_index_state()
        except UserHandbookConflictError:
            try:
                feed = self.repository._feed_state(USER_ROUTE_SCOPE)
                catalog = self.repository._catalog(USER_ROUTE_SCOPE)
            except Exception as exc:
                raise UserHandbookConflictError(
                    "handbook_search_index_unavailable"
                ) from exc
            if (
                int(feed.get("high_watermark", 0) or 0) == 0
                and int(catalog.get("high_watermark", 0) or 0) == 0
                and not catalog.get("entries", [])
            ):
                return {
                    "entries": [],
                    "candidate_scan_budget": (
                        HANDBOOK_SEARCH_CANDIDATE_BUDGET
                    ),
                    "candidate_scanned": 0,
                    "candidate_total_hint": 0,
                    "truncated": False,
                    "index_kind": HANDBOOK_INDEX_SCHEMA,
                    "catalog_version": "user-handbook:0:empty",
                }
            raise
        generation_id = str(state.get("generation_id", ""))
        path = self._search_sqlite_path(generation_id)
        partitions = self._query_partitions(principal, query)
        groups = self._query_posting_groups(query)
        if not partitions:
            return {
                "entries": [],
                "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
                "candidate_scanned": 0,
                "candidate_total_hint": 0,
                "truncated": False,
                "index_kind": HANDBOOK_INDEX_SCHEMA,
                "catalog_version": (
                    f"user-handbook:{int(state.get('source_high_watermark', 0) or 0)}:"
                    f"{generation_id}"
                ),
            }
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            meta = {
                str(row["key"]): str(row["value"])
                for row in connection.execute(
                    "SELECT key, value FROM search_meta"
                )
            }
            if (
                meta.get("index_schema_version") != HANDBOOK_INDEX_SCHEMA
                or meta.get("generation_id") != generation_id
                or int(meta.get("candidate_budget", "0") or 0)
                != HANDBOOK_SEARCH_CANDIDATE_BUDGET
            ):
                raise UserHandbookConflictError(
                    "handbook_search_index_metadata_invalid"
                )

            partition_marks = ",".join("?" for _ in partitions)
            if groups:
                selects: list[str] = []
                eligible_parameters: list[Any] = []
                for terms in groups:
                    term_marks = ",".join("?" for _ in terms)
                    selects.append(
                        "SELECT posting.document_id FROM postings posting "
                        "JOIN document_partitions partition "
                        "ON partition.document_id=posting.document_id "
                        f"WHERE partition.partition_key IN ({partition_marks}) "
                        f"AND posting.term IN ({term_marks}) "
                        "GROUP BY posting.document_id"
                    )
                    eligible_parameters.extend([*partitions, *terms])
                eligible_sql = " INTERSECT ".join(selects)
                total_row = connection.execute(
                    f"SELECT COUNT(*) AS total_count FROM ({eligible_sql})",
                    eligible_parameters,
                ).fetchone()
                all_terms = list(
                    dict.fromkeys(term for group in groups for term in group)
                )
                all_term_marks = ",".join("?" for _ in all_terms)
                rows = connection.execute(
                    "SELECT eligible.document_id, "
                    "COUNT(DISTINCT matched.term) AS hit_count "
                    f"FROM ({eligible_sql}) AS eligible "
                    "LEFT JOIN postings AS matched "
                    "ON matched.document_id = eligible.document_id "
                    f"AND matched.term IN ({all_term_marks}) "
                    "GROUP BY eligible.document_id "
                    "ORDER BY hit_count DESC, eligible.document_id ASC "
                    "LIMIT ?",
                    [
                        *eligible_parameters,
                        *all_terms,
                        HANDBOOK_SEARCH_CANDIDATE_BUDGET + 1,
                    ],
                ).fetchall()
                stored_total = int(total_row["total_count"] or 0)
                candidate_total_hint = stored_total
                truncated = (
                    stored_total > HANDBOOK_SEARCH_CANDIDATE_BUDGET
                    or len(rows) > HANDBOOK_SEARCH_CANDIDATE_BUDGET
                )
            else:
                stats = connection.execute(
                    "SELECT COUNT(DISTINCT document_id) AS total_count "
                    "FROM document_partitions "
                    f"WHERE partition_key IN ({partition_marks})",
                    partitions,
                ).fetchone()
                rows = connection.execute(
                    "SELECT DISTINCT document_id "
                    "FROM document_partitions "
                    f"WHERE partition_key IN ({partition_marks}) "
                    "ORDER BY document_id ASC "
                    "LIMIT ?",
                    [*partitions, HANDBOOK_SEARCH_CANDIDATE_BUDGET + 1],
                ).fetchall()
                candidate_total_hint = int(stats["total_count"] or 0)
                truncated = (
                    candidate_total_hint
                    > HANDBOOK_SEARCH_CANDIDATE_BUDGET
                    or len(rows) > HANDBOOK_SEARCH_CANDIDATE_BUDGET
                )

            document_ids = [
                str(row["document_id"])
                for row in rows[:HANDBOOK_SEARCH_CANDIDATE_BUDGET]
            ]
            if any(
                _INDEX_DOCUMENT_ID.fullmatch(document_id) is None
                for document_id in document_ids
            ):
                raise UserHandbookConflictError(
                    "handbook_search_document_id_invalid"
                )
            entries: list[dict[str, Any]] = []
            if document_ids:
                id_marks = ",".join("?" for _ in document_ids)
                encoded_by_id = {
                    str(row["document_id"]): str(row["entry_json"])
                    for row in connection.execute(
                        "SELECT document_id, entry_json FROM documents "
                        f"WHERE document_id IN ({id_marks})",
                        document_ids,
                    )
                }
                for document_id in document_ids:
                    encoded = encoded_by_id.get(document_id)
                    if encoded is None:
                        raise UserHandbookConflictError(
                            "handbook_search_document_missing"
                        )
                    if (
                        len(encoded.encode("utf-8"))
                        > HANDBOOK_INDEX_DOCUMENT_MAX_BYTES
                    ):
                        raise UserHandbookConflictError(
                            "handbook_search_document_size_limit_exceeded"
                        )
                    value = json.loads(encoded)
                    if (
                        not isinstance(value, dict)
                        or value.get("document_id") != document_id
                    ):
                        raise UserHandbookConflictError(
                            "handbook_search_document_invalid"
                        )
                    entries.append(value)
            return {
                "entries": entries,
                "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
                "candidate_scanned": len(document_ids),
                "candidate_total_hint": candidate_total_hint,
                "truncated": bool(truncated),
                "index_kind": HANDBOOK_INDEX_SCHEMA,
                "catalog_version": (
                    f"user-handbook:{int(state.get('source_high_watermark', 0) or 0)}:"
                    f"{generation_id}"
                ),
            }
        except UserHandbookConflictError:
            raise
        except (sqlite3.DatabaseError, KeyError, TypeError, ValueError, json.JSONDecodeError) as exc:
            raise UserHandbookConflictError(
                "handbook_search_index_invalid"
            ) from exc
        finally:
            connection.close()

    def _load_current_index_state(self) -> dict[str, Any]:
        feed = self.repository._feed_state(USER_ROUTE_SCOPE)
        feed_high_watermark = int(feed.get("high_watermark", 0) or 0)
        state = self.store.read_json(self.index_state_path, {})
        generation_id = str(state.get("generation_id", ""))
        if (
            state.get("schema_version") == HANDBOOK_INDEX_SCHEMA
            and int(state.get("source_feed_high_watermark", -1))
            == feed_high_watermark
            and int(state.get("candidate_scan_budget", 0) or 0)
            == HANDBOOK_SEARCH_CANDIDATE_BUDGET
            and bool(generation_id)
            and self._search_sqlite_path(generation_id).is_file()
            and self._index_file_metadata_valid(generation_id)
        ):
            return state
        raise UserHandbookConflictError("handbook_search_index_unavailable")

    def maintenance_rebuild_if_needed(self) -> dict[str, Any]:
        try:
            state = self._load_current_index_state()
            return {
                "status": "current",
                "generation_id": str(state.get("generation_id", "")),
                "source_feed_high_watermark": int(
                    state.get("source_feed_high_watermark", 0) or 0
                ),
            }
        except UserHandbookConflictError:
            return self.rebuild_index()

    def _index_file_metadata_valid(self, generation_id: str) -> bool:
        try:
            uri = self._search_sqlite_path(generation_id).resolve().as_uri()
            connection = sqlite3.connect(
                uri + "?mode=ro&immutable=1", uri=True
            )
            try:
                connection.execute("PRAGMA query_only = ON")
                meta = {
                    str(key): str(value)
                    for key, value in connection.execute(
                        "SELECT key, value FROM search_meta"
                    )
                }
            finally:
                connection.close()
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError):
            return False
        try:
            return bool(
                meta.get("index_schema_version")
                == HANDBOOK_INDEX_SCHEMA
                and meta.get("generation_id") == generation_id
                and int(meta.get("candidate_budget", "0") or 0)
                == HANDBOOK_SEARCH_CANDIDATE_BUDGET
            )
        except ValueError:
            return False

    def _query_partitions(
        self,
        principal: AuthenticatedPrincipal,
        query: HandbookQuery,
    ) -> list[str]:
        partitions: list[str] = []
        authorized = self.scope_directory.collect_authorized_governed_scopes(
            principal,
            "read",
        )
        items = authorized.get("items", [])
        if not isinstance(items, list):
            return sorted(set(partitions))
        for raw in items:
            if not isinstance(raw, Mapping):
                continue
            scope_ref = str(raw.get("scope_ref", "")).strip()
            if (
                not scope_ref
                or query.governed_scope_ref
                and scope_ref != query.governed_scope_ref
            ):
                continue
            partition = _handbook_shared_scope_partition(
                scope_ref,
                int(raw.get("acl_version", 0) or 0),
                int(raw.get("lifecycle_epoch", 0) or 0),
                owner_user_id=query.owner_user_id,
            )
            if partition:
                partitions.append(partition)
        return sorted(set(partitions))

    def _query_posting_groups(
        self,
        query: HandbookQuery,
    ) -> list[list[str]]:
        groups: list[list[str]] = []
        lexical = _handbook_search_terms(
            " ".join((query.text, *query.terms)),
            limit=HANDBOOK_SEARCH_MAX_QUERY_TERMS,
        )
        if query.text.strip():
            expanded = _handbook_search_terms(
                " ".join(expand_query_terms(query.text, max_extra_terms=6)),
                limit=max(1, HANDBOOK_SEARCH_MAX_QUERY_TERMS - len(lexical)),
            )
            lexical = list(dict.fromkeys([*lexical, *expanded]))[:HANDBOOK_SEARCH_MAX_QUERY_TERMS]
        if lexical:
            groups.append(lexical)
        allowed_types = set(query.resource_types) or self._types_for_question(
            query.question_type
        )
        for prefix, values in (
            ("type", sorted(allowed_types)),
            ("domain", query.work_domains),
            ("problem", query.problem_types),
            ("question", query.question_types),
            ("component", query.component_roles),
        ):
            terms = [
                _handbook_dimension_term(prefix, value)
                for value in values
            ]
            terms = list(dict.fromkeys(term for term in terms if term))
            if terms:
                groups.append(terms)
        return groups

    def _visible_card(
        self,
        principal: AuthenticatedPrincipal,
        query: HandbookQuery,
        projection: Mapping[str, Any],
        indexed_document: Mapping[str, Any],
    ) -> _VisibleCard | None:
        canonical_id = str(projection.get("canonical_resource_id", ""))
        raw_indexed_revision = indexed_document.get("indexed_revision", 0)
        partition_keys = indexed_document.get("partition_keys", [])
        if (
            isinstance(raw_indexed_revision, bool)
            or not isinstance(raw_indexed_revision, int)
            or raw_indexed_revision < 1
            or not isinstance(partition_keys, list)
            or not set(self._query_partitions(principal, query)).intersection(
                str(value) for value in partition_keys
            )
        ):
            return None
        resource_type = str(projection.get("resource_type", ""))
        allowed_types = set(query.resource_types) or self._types_for_question(query.question_type)
        if allowed_types and resource_type not in allowed_types:
            return None
        owner_user_id = self._manifest_owner(projection)
        if (
            str(indexed_document.get("canonical_resource_id", ""))
            != canonical_id
            or str(indexed_document.get("owner_user_id", ""))
            != owner_user_id
            or str(indexed_document.get("resource_type", ""))
            != resource_type
        ):
            return None
        is_owner = owner_user_id == principal.user_id
        if not is_owner and not self.route_permissions.is_enabled(
            owner_user_id,
            principal.team_id,
        ):
            return None
        heads = dict(projection.get("heads", {}))
        grant_id = str(projection.get("grant_id", ""))
        scope_ref = str(projection.get("governed_scope_ref", ""))
        grant = dict(
            dict(heads.get("latest_shared", {})).get(grant_id, {})
        )
        grant_state = str(grant.get("state", ""))
        if not grant_id or not scope_ref or grant_state != "active":
            return None
        self._authorize_scope(principal, scope_ref, grant, "search")
        ref = grant
        if not isinstance(ref, Mapping):
            return None
        raw_revision = ref.get("canonical_revision", 0)
        if isinstance(raw_revision, bool) or not isinstance(raw_revision, int):
            return None
        revision = int(raw_revision)
        content_hash = str(ref.get("canonical_content_hash", ""))
        if (
            raw_indexed_revision != revision
            or str(indexed_document.get("indexed_content_hash", ""))
            != content_hash
        ):
            return None
        metadata = self.repository.get_revision_metadata(canonical_id, revision)
        access = self.repository.get_revision_access(canonical_id, revision)
        if (
            revision < 1
            or not metadata
            or not access
            or metadata.get("canonical_content_hash") != content_hash
        ):
            return None
        confirmation = str(access.get("confirmation_state", "inferred"))
        access_grant = dict(access.get("publication_grants", {})).get(
            grant_id,
            {},
        )
        if not self._is_closed_publication_grant(access_grant):
            return None
        if (
            access_grant.get("state") != "active"
            or access_grant.get("scope_ref") != scope_ref
            or int(access_grant.get("exact_revision", 0) or 0) != revision
            or access_grant.get("content_hash") != content_hash
        ):
            return None
        maintenance = (
            "needs_refresh"
            if grant_state == "needs_refresh"
            else str(projection.get("maintenance_state", "clean"))
        )
        if maintenance not in set(query.maintenance_states):
            return None
        if maintenance != "clean":
            return None
        stored_revision = indexed_document.get("revision")
        if not isinstance(stored_revision, Mapping):
            return None
        if (
            int(stored_revision.get("canonical_revision", 0) or 0) != revision
            or str(stored_revision.get("canonical_content_hash", ""))
            != content_hash
        ):
            return None
        revision_manifest = metadata.get("revision_manifest_snapshot")
        if not isinstance(revision_manifest, Mapping):
            return None
        raw_lexical = stored_revision.get("lexical_terms", [])
        if not isinstance(raw_lexical, list) or len(raw_lexical) > 1000:
            return None
        lexical_terms = [
            normalized
            for value in raw_lexical
            if (normalized := self._normalize(value))
        ]
        # Only lexical recall hints come from the disposable index.  Every
        # field returned to the caller is reconstructed from the authorized
        # immutable revision manifest and metadata.
        revision_index = {
            "canonical_revision": revision,
            "canonical_content_hash": content_hash,
            "summary": str(metadata.get("summary", ""))[:12_000],
            "confirmation_state": confirmation,
            "updated_at": str(
                access.get("updated_at")
                or metadata.get("generated_at")
                or ""
            ),
            "lexical_terms": lexical_terms,
            **self._structured_revision_projection(revision_manifest),
        }
        score = self._score(query, resource_type, revision_index)
        if score is None:
            return None
        candidate_ref_id = sha256_text(
            f"{canonical_id}:{revision}:{scope_ref}:{grant_id or 'owner'}"
        )
        return _VisibleCard(
            candidate_ref_id=candidate_ref_id,
            canonical_resource_id=canonical_id,
            owner_user_id=owner_user_id,
            resource_type=resource_type,
            resolved_revision=revision,
            content_hash=content_hash,
            confirmation_state=confirmation,
            maintenance_state=maintenance,
            scope_ref=scope_ref,
            grant_id=grant_id,
            grant_state=grant_state,
            revision_index=revision_index,
            projection=projection,
            score=score,
        )

    def _score(
        self,
        query: HandbookQuery,
        resource_type: str,
        revision: Mapping[str, Any],
    ) -> int | None:
        domains = {str(value) for value in query.work_domains}
        work_domain = str(revision.get("work_domain", ""))
        if domains and work_domain not in domains:
            return None
        lexical = set(str(value) for value in revision.get("lexical_terms", []))
        lexical.update(
            self._score_tokens(
                revision.get("title", ""),
                revision.get("summary", ""),
            )
        )
        terms = {self._normalize(value) for value in query.terms if self._normalize(value)}
        if terms and not any(self._term_matches(term, lexical) for term in terms):
            return None
        problem_types = set(str(value) for value in revision.get("problem_types", []))
        requested_problems = set(query.problem_types)
        if requested_problems and not requested_problems.intersection(problem_types):
            return None
        question_types = set(str(value) for value in revision.get("question_types", []))
        requested_questions = set(query.question_types)
        if requested_questions and not requested_questions.intersection(question_types):
            return None
        component_roles = {
            str(item.get("component_role", ""))
            for item in revision.get("method_component_refs", [])
        }
        requested_roles = set(query.component_roles)
        if requested_roles and not requested_roles.intersection(component_roles):
            return None
        text_tokens = self._score_tokens(query.text)
        text_matches = sum(1 for token in text_tokens if self._term_matches(token, lexical))
        sem_bonus = 0
        if text_tokens and text_matches == 0:
            doc_blob = f"{revision.get('title', '')} {revision.get('summary', '')} {' '.join(sorted(lexical))}"
            sem = hybrid_text_score(query.text, doc_blob)
            if sem >= 0.30:
                sem_bonus = max(1, int(round(sem * 6)))
        if text_tokens and text_matches == 0 and sem_bonus == 0 and not (
            terms or requested_problems or requested_questions or requested_roles
        ):
            return None
        score = 1 + sem_bonus
        score += 8 * sum(1 for term in terms if term in lexical)
        score += 4 * sum(1 for term in terms if self._term_matches(term, lexical))
        score += 5 * len(requested_problems.intersection(problem_types))
        score += 5 * len(requested_questions.intersection(question_types))
        score += 5 * len(requested_roles.intersection(component_roles))
        score += 2 * text_matches
        score += 2 if query.question_type and resource_type in self._types_for_question(query.question_type) else 0
        score += 1 if domains and work_domain in domains else 0
        return score

    def _compact_card(self, card: _VisibleCard) -> dict[str, Any]:
        revision = card.revision_index
        components = [
            {
                "component_ref_id": item.get("component_ref_id", ""),
                "step_key": item.get("step_key", ""),
                "component_role": item.get("component_role", ""),
                "component_kind": item.get("component_kind", ""),
                "requiredness": item.get("requiredness", ""),
                "content_strategy": item.get("content_strategy", ""),
                "availability_checked": False,
            }
            for item in revision.get("method_component_refs", [])
        ]
        return {
            "candidate_ref_id": card.candidate_ref_id,
            "canonical_resource_id": card.canonical_resource_id,
            "owner_user_id": card.owner_user_id,
            "resource_type": card.resource_type,
            "title": revision.get("title", ""),
            "summary": revision.get("summary", ""),
            "work_domain": revision.get("work_domain", ""),
            "domain_tags": list(revision.get("domain_tags", [])),
            "transferable_application_contexts": list(
                revision.get("transferable_application_contexts", [])
            ),
            "origin_examples": list(revision.get("origin_examples", [])),
            "person_specific_delta": revision.get(
                "person_specific_delta", ""
            ),
            "problem_types": list(revision.get("problem_types", [])),
            "question_types": list(revision.get("question_types", [])),
            "future_use_questions": list(revision.get("future_use_questions", [])),
            "confirmation_state": card.confirmation_state,
            "maintenance_state": card.maintenance_state,
            "lifecycle_status": "active",
            "resolved_revision": card.resolved_revision,
            "content_hash": card.content_hash,
            "scope_ref": card.scope_ref,
            "grant_id": card.grant_id,
            "grant_state": card.grant_state,
            "handbook_read_selector": {
                "selector_version": USER_HANDBOOK_READ_SELECTOR_VERSION,
                "source": "central",
                "owner_user_id": card.owner_user_id,
                "canonical_resource_id": card.canonical_resource_id,
                "exact_revision": card.resolved_revision,
                "expected_content_hash": card.content_hash,
                "scope_ref": card.scope_ref,
                "grant_id": card.grant_id,
            },
            "inferred": card.confirmation_state != "owner_confirmed",
            "inferred_notice": (
                "system_inferred_from_work_evidence"
                if card.confirmation_state != "owner_confirmed"
                else ""
            ),
            "method_components": components,
            "updated_at": revision.get("updated_at", ""),
            "raw_evidence_read": False,
            "rank_score": int(card.score),
        }

    @staticmethod
    def _rerank_needed(
        query: HandbookQuery,
        ranked: list[_VisibleCard],
    ) -> bool:
        """Use Central LLM only when deterministic ranking is ambiguous."""

        if len(ranked) < 2:
            return False
        if not any(
            (
                query.text.strip(),
                query.terms,
                query.problem_types,
                query.question_types,
                query.component_roles,
                query.resource_types,
                query.work_domains,
                query.question_type,
            )
        ):
            # Owner inspection is deterministic recent-card browsing, not a
            # semantic question, and must never spend a Central LLM call.
            return False
        top = int(ranked[0].score)
        second = int(ranked[1].score)
        margin = top - second
        # Explicit terms/question type with a strong lexical winner do not
        # need an LLM call.  Multi-candidate, low-margin natural-language
        # questions do.
        if (query.terms or query.question_type) and top >= 10 and margin >= 6:
            return False
        return True

    def _resolve_component(
        self,
        principal: AuthenticatedPrincipal,
        component: Mapping[str, Any],
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ) -> dict[str, Any]:
        safe = {
            key: component.get(key, "")
            for key in (
                "component_ref_id",
                "step_key",
                "component_slot_key",
                "component_role",
                "component_kind",
                "requiredness",
                "purpose",
                "input_contract",
                "output_contract",
                "quality_contract",
                "substitution_contract",
                "content_strategy",
            )
        }
        target = component.get("component_target", {})
        target_kind = str(target.get("kind", "")) if isinstance(target, Mapping) else ""
        if target_kind == "unresolved_contract_ref":
            availability = "missing"
            resolved: dict[str, Any] = {}
        elif self.component_resolver is None:
            availability = {
                "owner_read_through": "owner_offline",
                "local_only": "permission_required",
            }.get(str(component.get("content_strategy", "")), "missing")
            resolved = {}
        else:
            try:
                resolved = dict(
                    self.component_resolver.resolve(
                        principal,
                        component,
                        operation=operation,
                        query=query,
                        start_line=start_line,
                        line_count=line_count,
                        max_results=max_results,
                    )
                )
            except PermissionError:
                resolved = {}
                availability = "permission_required"
            except (FileNotFoundError, ConnectionError):
                resolved = {}
                availability = (
                    "owner_offline"
                    if component.get("content_strategy") == "owner_read_through"
                    else "missing"
                )
            else:
                availability = str(resolved.get("availability_state", "missing"))
                if availability not in COMPONENT_AVAILABILITY_STATES:
                    availability = "missing"
        expected_revision = int(
            component.get(
                "expected_canonical_artifact_record_revision", 0
            )
            or 0
        )
        expected_hash = str(
            component.get("expected_full_content_digest", "")
        )
        if availability == "available" and (
            expected_revision
            and int(resolved.get("artifact_record_revision", 0) or 0) != expected_revision
            or expected_hash
            and str(resolved.get("full_content_digest", "")) != expected_hash
        ):
            availability = "stale"
            resolved.pop("content", None)
        read_payload_fields = {
            "content",
            "loaded_mode",
            "operation",
            "start_line",
            "end_line",
            "line_count",
            "lines",
            "query",
            "matches",
            "match_count",
        }
        if operation == "availability" or availability != "available":
            for field in read_payload_fields:
                resolved.pop(field, None)
        requiredness = str(component.get("requiredness", "required"))
        next_action = "continue"
        if availability != "available":
            next_action = {
                "replaceable": "use_substitution_contract",
                "optional": "skip_optional_component",
            }.get(requiredness, "request_minimum_access_or_stop")
        return {
            **safe,
            "availability_state": availability,
            "next_action": next_action,
            "requested_operation": operation,
            "content_loaded": bool(
                operation != "availability"
                and availability == "available"
                and "content" in resolved
            ),
            **{
                key: value
                for key, value in resolved.items()
                if key in {
                    "content",
                    "artifact_record_revision",
                    "full_content_digest",
                    "source_boundary",
                    "available_read_operations",
                    *read_payload_fields,
                }
            },
        }

    def _search_sqlite_path(self, generation_id: str) -> Path:
        if re.fullmatch(r"handbook_[0-9a-f]{32}", generation_id) is None:
            raise UserHandbookConflictError(
                "handbook_search_generation_invalid"
            )
        return (
            self.index_state_path.parent
            / "generations"
            / generation_id
            / "postings.sqlite3"
        )

    @staticmethod
    def _write_index_bytes(path: Path, content: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(content)
        atomic_replace(tmp, path)

    def _prune_index_generations(
        self,
        active_generation_id: str,
        *,
        keep: int,
    ) -> int:
        root = self.index_state_path.parent / "generations"
        if not root.is_dir():
            return 0
        generations = [
            path
            for path in root.iterdir()
            if path.is_dir()
            and re.fullmatch(r"handbook_[0-9a-f]{32}", path.name)
        ]
        generations.sort(
            key=lambda path: (path.stat().st_mtime_ns, path.name),
            reverse=True,
        )
        retained = set(
            [active_generation_id]
            + [
                path.name
                for path in generations
                if path.name != active_generation_id
            ][: max(0, int(keep) - 1)]
        )
        removed = 0
        for generation in generations:
            if generation.name in retained:
                continue
            try:
                (generation / "postings.sqlite3").unlink(missing_ok=True)
                generation.rmdir()
            except OSError:
                # A concurrent read may still hold an old immutable SQLite
                # generation on Windows.  It is safe to retry on a later
                # rebuild because the active pointer is never selected here.
                continue
            removed += 1
        return removed

    @staticmethod
    def _empty_search_metrics() -> dict[str, Any]:
        return {
            "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
            "candidate_scanned": 0,
            "candidate_total_hint": 0,
            "truncated": False,
            "index_kind": HANDBOOK_INDEX_SCHEMA,
            "catalog_version": "",
        }

    def _authorize_scope(
        self,
        principal: AuthenticatedPrincipal,
        scope_ref: str,
        grant: Mapping[str, Any],
        operation: str,
    ) -> None:
        try:
            self.scope_directory.authorize_governed_scope(
                principal,
                scope_ref,
                operation,
                int(grant.get("acl_version", 0) or 0),
                int(grant.get("scope_lifecycle_epoch", 0) or 0),
            )
        except GovernanceAuthorizationError as exc:
            raise UserHandbookAuthorizationError(str(exc)) from exc
        except GovernanceConflictError as exc:
            raise UserHandbookConflictError(str(exc)) from exc

    @staticmethod
    def _is_closed_publication_grant(grant: Mapping[str, Any]) -> bool:
        return not (set(grant) - _PUBLICATION_GRANT_FIELDS)

    @classmethod
    def _require_closed_publication_grant(
        cls,
        grant: Mapping[str, Any],
    ) -> None:
        if not cls._is_closed_publication_grant(grant):
            raise UserHandbookAuthorizationError(
                "handbook_publication_grant_unknown_fields"
            )

    def _require_principal(self, principal: AuthenticatedPrincipal) -> None:
        if not principal.user_id or not principal.endpoint_id or not principal.team_id:
            raise UserHandbookAuthorizationError("authenticated_principal_required")
        try:
            normalized = validate_user_id(principal.user_id)
        except ValueError as exc:
            raise UserHandbookAuthorizationError("authenticated_principal_invalid") from exc
        if normalized != principal.user_id:
            raise UserHandbookAuthorizationError("authenticated_principal_invalid")

    def _structured_revision_projection(self, manifest: Mapping[str, Any]) -> dict[str, Any]:
        search = dict(manifest.get("search_projection", {}))
        components = manifest.get("method_component_refs", [])
        if not isinstance(components, list):
            components = []
        return {
            "title": str(manifest.get("title", search.get("title", "")))[:500],
            "work_domain": str(manifest.get("work_domain", search.get("work_domain", ""))),
            "domain_tags": self._strings(manifest.get("domain_tags", search.get("domain_tags", [])), 30),
            "surface_terms": self._strings(
                [
                    manifest.get("candidate_anchor", search.get("candidate_anchor", "")),
                    manifest.get("surface_term", ""),
                    *self._as_list(manifest.get("aliases", [])),
                ],
                30,
            ),
            "transferable_application_contexts": self._strings(
                manifest.get(
                    "transferable_application_contexts",
                    search.get("transferable_application_contexts", []),
                ),
                12,
            ),
            "origin_examples": self._strings(
                manifest.get(
                    "origin_examples",
                    search.get("origin_examples", []),
                ),
                12,
            ),
            "person_specific_delta": str(
                manifest.get(
                    "person_specific_delta",
                    search.get("person_specific_delta", ""),
                )
            )[:600],
            "problem_types": self._strings(manifest.get("problem_types", search.get("problem_types", [])), 20),
            "question_types": self._strings(manifest.get("question_types", search.get("question_types", [])), 20),
            "future_use_questions": self._strings(manifest.get("future_use_questions", []), 10),
            "method_component_refs": [
                self._component_contract(item)
                for item in components[:50]
                if isinstance(item, Mapping)
            ],
        }

    def _index_revision_projection(
        self,
        manifest: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Build a bounded recall projection; canonical fields are reread later."""

        raw_search = manifest.get("search_projection", {})
        if not isinstance(raw_search, Mapping):
            raise ValueError("handbook_search_projection_invalid")
        search = dict(raw_search)
        components = manifest.get("method_component_refs", [])
        if not isinstance(components, list):
            raise ValueError("handbook_method_component_refs_invalid")
        compact_components: list[dict[str, str]] = []
        for item in components[:50]:
            if not isinstance(item, Mapping):
                raise ValueError("handbook_method_component_ref_invalid")
            compact = {
                key: " ".join(str(item.get(key, "")).strip().split())[:300]
                for key in (
                    "component_ref_id",
                    "step_key",
                    "component_slot_key",
                    "component_role",
                )
                if item.get(key)
            }
            if compact:
                compact_components.append(compact)
        return {
            "title": str(
                manifest.get("title", search.get("title", ""))
            )[:500],
            "work_domain": str(
                manifest.get("work_domain", search.get("work_domain", ""))
            )[:120],
            "domain_tags": self._strings(
                manifest.get(
                    "domain_tags",
                    search.get("domain_tags", []),
                ),
                30,
            ),
            "surface_terms": self._strings(
                [
                    manifest.get(
                        "candidate_anchor",
                        search.get("candidate_anchor", ""),
                    ),
                    manifest.get("surface_term", ""),
                    *self._as_list(manifest.get("aliases", [])),
                ],
                30,
            ),
            "transferable_application_contexts": self._strings(
                manifest.get(
                    "transferable_application_contexts",
                    search.get("transferable_application_contexts", []),
                ),
                12,
            ),
            "origin_examples": self._strings(
                manifest.get(
                    "origin_examples",
                    search.get("origin_examples", []),
                ),
                12,
            ),
            "person_specific_delta": str(
                manifest.get(
                    "person_specific_delta",
                    search.get("person_specific_delta", ""),
                )
            )[:600],
            "problem_types": self._strings(
                manifest.get(
                    "problem_types",
                    search.get("problem_types", []),
                ),
                20,
            ),
            "question_types": self._strings(
                manifest.get(
                    "question_types",
                    search.get("question_types", []),
                ),
                20,
            ),
            "future_use_questions": self._strings(
                manifest.get("future_use_questions", []),
                10,
            ),
            "method_component_refs": compact_components,
        }

    def _component_contract(self, value: Mapping[str, Any]) -> dict[str, Any]:
        allowed = {
            "component_ref_id",
            "step_key",
            "component_slot_key",
            "component_role",
            "component_kind",
            "requiredness",
            "purpose",
            "input_contract",
            "output_contract",
            "quality_contract",
            "substitution_contract",
            "expected_canonical_artifact_record_revision",
            "expected_full_content_digest",
            "content_strategy",
            "component_target",
        }
        return {key: json.loads(json.dumps(value[key], ensure_ascii=False)) for key in allowed if key in value}

    def _query_payload(self, query: HandbookQuery) -> dict[str, Any]:
        return {
            "owner_user_id": query.owner_user_id,
            "question_type": query.question_type,
            "text": query.text[:2000],
            "resource_types": list(query.resource_types),
            "work_domains": list(query.work_domains),
            "terms": list(query.terms),
            "problem_types": list(query.problem_types),
            "question_types": list(query.question_types),
            "component_roles": list(query.component_roles),
            "governed_scope_ref": query.governed_scope_ref,
            "include_inferred": query.include_inferred,
            "maintenance_states": list(query.maintenance_states),
        }

    def _unknown(
        self,
        query: HandbookQuery,
        reason: str,
        *,
        search_metrics: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        return {
            "status": "unknown",
            "reason": reason,
            "retryable": reason
            == "handbook_search_index_unavailable",
            "owner_user_id": query.owner_user_id,
            "results": [],
            "clarification_questions": self._clarification_questions(query),
            "reranker_invoked": False,
            "rerank_status": "not_needed",
            "semantic_judgment_completed": False,
            "ranking_resolution": "not_needed",
            "ranking_reason": "no_candidates",
            "semantic_applied": False,
            "deterministic_fallback": False,
            "deadline_exhausted": False,
            "raw_evidence_read": False,
            **dict(search_metrics or self._empty_search_metrics()),
        }

    def _clarification_questions(self, query: HandbookQuery) -> list[str]:
        if not query.owner_user_id and not any(
            (
                query.text.strip(),
                query.terms,
                query.problem_types,
                query.question_types,
                query.component_roles,
                query.resource_types,
                query.work_domains,
                query.question_type,
            )
        ):
            return ["你想了解的是哪一位成员？"]
        if not query.owner_user_id:
            return [
                "你希望限定在哪个工作域或项目范围内查找？",
                "你要找的是术语解释、判断标准、工作方法，还是协作约定？",
            ]
        if query.terms:
            term = str(query.terms[0])[:80]
            return [
                f"“{term}”出现在哪个工作场景？",
                f"你想了解“{term}”的具体定义，还是怎样应用？",
            ]
        if query.problem_types or query.question_type == "apply_method":
            return [
                "你希望解决的具体工作问题是什么？",
                "这个方法要应用在哪个技术、产品或美术场景？",
            ]
        return ["你想理解他的术语、判断标准、工作方法，还是协作约定？"]

    def _rerank_clarification_questions(self, query: HandbookQuery) -> list[str]:
        """Ask for one concrete discriminator when semantic ordering is absent."""

        questions = self._clarification_questions(query)
        if questions:
            return questions[:2]
        return ["你更希望优先看哪一种方法或工作场景？"]

    @staticmethod
    def _manifest_owner(manifest: Mapping[str, Any]) -> str:
        owner = str(manifest.get("owner_user_id", ""))
        if owner:
            return owner
        partition = manifest.get("acl_partition", {})
        return str(partition.get("owner_user_id", "")) if isinstance(partition, Mapping) else ""

    @staticmethod
    def _types_for_question(question_type: str) -> set[str]:
        return {
            "interpret_expression": {"user_lexicon_entry"},
            "compare_term_senses": {"user_lexicon_entry", "user_judgment_lens"},
            "understand_judgment": {"user_judgment_lens", "user_lexicon_entry"},
            "apply_method": {"user_method_playbook", "user_judgment_lens", "user_lexicon_entry"},
            "collaborate_with": {"user_collaboration_protocol", "user_lexicon_entry"},
            "compare_methods": {"user_method_playbook"},
        }.get(question_type, set())

    @classmethod
    def _tokens(cls, *values: Any) -> set[str]:
        result: set[str] = set()
        for value in values:
            for match in _TOKEN.finditer(str(value).casefold()):
                normalized = cls._normalize(match.group(0))
                if normalized:
                    result.add(normalized)
                if len(result) >= 1000:
                    return result
        return result

    @classmethod
    def _score_tokens(cls, *values: Any) -> set[str]:
        """Bounded CJK phrase tokens used only for in-memory relevance."""

        result = cls._tokens(*values)
        for value in values:
            for match in _TOKEN.finditer(str(value).casefold()):
                compact = cls._normalize(match.group(0)).replace(" ", "")
                if not re.search(r"[\u4e00-\u9fff]", compact):
                    continue
                for width in range(2, min(4, len(compact)) + 1):
                    for start in range(0, len(compact) - width + 1):
                        result.add(compact[start : start + width])
                        if len(result) >= 1000:
                            return result
        return result

    @staticmethod
    def _normalize(value: Any) -> str:
        return " ".join(str(value or "").strip().casefold().split())[:120]

    @staticmethod
    def _term_matches(term: str, lexical: set[str]) -> bool:
        return term in lexical or any(term in token or token in term for token in lexical)

    @staticmethod
    def _as_list(value: Any) -> list[Any]:
        return list(value) if isinstance(value, (list, tuple, set)) else []

    @classmethod
    def _strings(cls, value: Any, limit: int) -> list[str]:
        values = cls._as_list(value)
        if not values and isinstance(value, str):
            values = [value]
        result: list[str] = []
        seen: set[str] = set()
        for item in values:
            cleaned = " ".join(str(item or "").strip().split())[:300]
            if not cleaned or cleaned.casefold() in seen:
                continue
            seen.add(cleaned.casefold())
            result.append(cleaned)
            if len(result) >= limit:
                break
        return result


def _handbook_document_id(
    canonical_resource_id: str,
    canonical_revision: int,
) -> str:
    digest = sha256_text(
        f"{canonical_resource_id}:{int(canonical_revision)}"
    ).removeprefix("sha256:")
    return f"hdoc_{digest}"


def purge_user_handbook_index(
    paths: ContextPaths | Path,
) -> dict[str, Any]:
    """Physically remove every Handbook pointer and immutable generation."""

    context_paths = (
        paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
    )
    store = JsonStore(context_paths)
    root = context_paths.team_root / "indexes" / "user-handbook"
    with store.lock():
        try:
            root_stat = root.stat()
        except FileNotFoundError:
            return {
                "status": "purged",
                "removed": False,
                "removed_generation_count": 0,
            }
        if not stat.S_ISDIR(root_stat.st_mode):
            raise NotADirectoryError(str(root))
        generation_root = root / "generations"
        try:
            generation_stat = generation_root.stat()
        except FileNotFoundError:
            generation_count = 0
        else:
            if not stat.S_ISDIR(generation_stat.st_mode):
                raise NotADirectoryError(str(generation_root))
            generation_count = sum(
                1
                for item in generation_root.iterdir()
                if stat.S_ISDIR(item.stat().st_mode)
            )
        # Do not suppress OSError.  A caller must remain retryable until every
        # generation is physically absent, including on Windows file sharing
        # failures from an open immutable SQLite reader.
        shutil.rmtree(root)
        return {
            "status": "purged",
            "removed": True,
            "removed_generation_count": generation_count,
        }


def _handbook_search_terms(value: str, *, limit: int) -> list[str]:
    """Produce the shared sparse exact-token and Chinese 2/3/4-gram set."""

    return sparse_search_document_terms([value], max_terms=limit)


def _handbook_dimension_term(prefix: str, value: Any) -> str:
    normalized = " ".join(str(value or "").strip().casefold().split())[:120]
    return f"{prefix}:{normalized}" if normalized else ""


def _handbook_revision_posting_terms(
    resource_type: str,
    revision: Mapping[str, Any],
) -> list[str]:
    component_roles = [
        str(item.get("component_role", ""))
        for item in revision.get("method_component_refs", [])
        if isinstance(item, Mapping)
    ]
    dimensions = [
        _handbook_dimension_term("type", resource_type),
        _handbook_dimension_term("domain", revision.get("work_domain", "")),
        *[
            _handbook_dimension_term("problem", value)
            for value in revision.get("problem_types", [])
        ],
        *[
            _handbook_dimension_term("question", value)
            for value in revision.get("question_types", [])
        ],
        *[
            _handbook_dimension_term("component", value)
            for value in component_roles
        ],
    ]
    dimensions = list(dict.fromkeys(term for term in dimensions if term))
    lexical_budget = max(
        1,
        HANDBOOK_SEARCH_MAX_DOCUMENT_TERMS - len(dimensions),
    )
    lexical = sparse_search_document_terms(
        [
            # Keep the short title in its own semantic field.  A long inferred
            # surface phrase must not consume the title's bounded CJK n-gram
            # budget (for example "阅读心流" must remain searchable by
            # the independently meaningful short term "心流").
            revision.get("title", ""),
            revision.get("surface_terms", []),
            revision.get("transferable_application_contexts", []),
            revision.get("person_specific_delta", ""),
            [
                revision.get("work_domain", ""),
                revision.get("domain_tags", []),
            ],
            revision.get("problem_types", []),
            revision.get("question_types", []),
            revision.get("future_use_questions", []),
            revision.get("lexical_terms", []),
        ],
        max_terms=lexical_budget,
    )
    return list(
        dict.fromkeys(
            [*dimensions, *lexical]
        )
    )[:HANDBOOK_SEARCH_MAX_DOCUMENT_TERMS]


def _handbook_shared_scope_partition(
    scope_ref: str,
    acl_version: int,
    lifecycle_epoch: int,
    *,
    owner_user_id: str = "",
) -> str:
    if not scope_ref or int(acl_version) < 1 or int(lifecycle_epoch) < 1:
        return ""
    prefix = (
        f"shared-owner-scope:{owner_user_id}"
        if owner_user_id
        else "shared-scope"
    )
    return (
        f"{prefix}:{scope_ref}:acl:{int(acl_version)}:"
        f"lifecycle:{int(lifecycle_epoch)}"
    )


def _handbook_search_sqlite_bytes(
    *,
    generation_id: str,
    documents: Sequence[Mapping[str, Any]],
) -> bytes:
    document_partitions: set[tuple[str, str]] = set()
    postings: dict[str, set[str]] = {}
    encoded_documents: list[tuple[str, str]] = []
    seen_document_ids: set[str] = set()
    for raw_document in documents:
        if not isinstance(raw_document, Mapping):
            continue
        try:
            document = dict(raw_document)
            document_id = str(document.get("document_id", ""))
            canonical_id = str(
                document.get("canonical_resource_id", "")
            )
            owner_user_id = str(document.get("owner_user_id", ""))
            resource_type = str(document.get("resource_type", ""))
            revision = document.get("revision")
            partition_keys = document.get("partition_keys")
            indexed_revision = document.get("indexed_revision", 0)
            indexed_content_hash = str(
                document.get("indexed_content_hash", "")
            )
            if (
                _INDEX_DOCUMENT_ID.fullmatch(document_id) is None
                or _INDEX_CANONICAL_RESOURCE_ID.fullmatch(canonical_id) is None
                or isinstance(indexed_revision, bool)
                or not isinstance(indexed_revision, int)
                or indexed_revision < 1
                or document_id
                != _handbook_document_id(canonical_id, indexed_revision)
                or _CONTENT_HASH.fullmatch(indexed_content_hash) is None
                or resource_type not in CARD_TYPES
                or not owner_user_id
                or not isinstance(revision, Mapping)
                or revision.get("canonical_revision") != indexed_revision
                or revision.get("canonical_content_hash")
                != indexed_content_hash
                or not isinstance(partition_keys, list)
                or not partition_keys
                or any(
                    not isinstance(partition, str) or not partition
                    for partition in partition_keys
                )
                or document_id in seen_document_ids
            ):
                continue
            terms = _handbook_revision_posting_terms(
                resource_type,
                revision,
            )
            encoded = json.dumps(
                document,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        except (
            TypeError,
            ValueError,
            OverflowError,
            RecursionError,
        ):
            continue
        if len(encoded.encode("utf-8")) > HANDBOOK_INDEX_DOCUMENT_MAX_BYTES:
            continue
        seen_document_ids.add(document_id)
        encoded_documents.append((document_id, encoded))
        for partition in set(partition_keys):
            document_partitions.add((partition, document_id))
        for term in terms:
            postings.setdefault(term, set()).add(document_id)

    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            PRAGMA temp_store = MEMORY;
            CREATE TABLE search_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE documents (
                document_id TEXT PRIMARY KEY,
                entry_json TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE document_partitions (
                partition_key TEXT NOT NULL,
                document_id TEXT NOT NULL,
                PRIMARY KEY (partition_key, document_id)
            ) WITHOUT ROWID;
            CREATE INDEX document_partition_by_document
                ON document_partitions(document_id, partition_key);
            CREATE TABLE postings (
                term TEXT NOT NULL,
                document_id TEXT NOT NULL,
                PRIMARY KEY (term, document_id)
            ) WITHOUT ROWID;
            CREATE INDEX postings_by_document
                ON postings(document_id, term);
            """
        )
        connection.executemany(
            "INSERT INTO search_meta(key, value) VALUES(?, ?)",
            [
                ("index_schema_version", HANDBOOK_INDEX_SCHEMA),
                ("generation_id", generation_id),
                (
                    "candidate_budget",
                    str(HANDBOOK_SEARCH_CANDIDATE_BUDGET),
                ),
                (
                    "query_term_limit",
                    str(HANDBOOK_SEARCH_MAX_QUERY_TERMS),
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO documents(document_id, entry_json) VALUES(?, ?)",
            encoded_documents,
        )
        connection.executemany(
            "INSERT INTO document_partitions("
            "partition_key, document_id) VALUES(?, ?)",
            sorted(document_partitions),
        )
        connection.executemany(
            "INSERT INTO postings(term, document_id) VALUES(?, ?)",
            [
                (term, document_id)
                for term, document_ids in sorted(postings.items())
                for document_id in sorted(document_ids)
            ],
        )
        connection.commit()
        return bytes(connection.serialize())
    finally:
        connection.close()
