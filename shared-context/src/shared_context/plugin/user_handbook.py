from __future__ import annotations

import json
import re
import sqlite3
import uuid
from pathlib import Path
from typing import Any, Mapping

from ..contracts.handbook import (
    LOCAL_USER_HANDBOOK_INDEX_VERSION,
    USER_HANDBOOK_READ_SELECTOR_VERSION,
    validate_user_handbook_read_selector,
)
from ..contracts.paths import ContextPaths
from ..contracts.query import (
    SEARCH_DOCUMENT_MAX_TERMS,
    SEARCH_QUERY_MAX_TERMS,
    sparse_search_document_terms,
    validate_search_query,
)
from ..contracts.storage import JsonStore, atomic_replace
from ..contracts.utils import now_iso, sha256_text
from ..contracts.user_knowledge import USER_SCOPE_APPLICATION_LIMIT
from .generated_assets import LocalGeneratedAssetRepository
from .user_distillation.models import CARD_TYPES
from .user_distillation.storage import UserDistillationStore


LOCAL_HANDBOOK_CANDIDATE_BUDGET = 128
LOCAL_HANDBOOK_QUERY_LIMIT = 20
LOCAL_HANDBOOK_QUERY_TERM_BUDGET = SEARCH_QUERY_MAX_TERMS
_TOKEN = re.compile(r"[^\W_][\w.+#-]{1,79}", re.UNICODE)
HANDBOOK_CONSUMPTION_INTENTS = frozenset(
    {
        "interpret_expression",
        "understand_judgment",
        "apply_method",
        "collaborate_with",
    }
)
HANDBOOK_INTENT_CARD_TYPES = {
    "interpret_expression": "user_lexicon_entry",
    "understand_judgment": "user_judgment_lens",
    "apply_method": "user_method_playbook",
    "collaborate_with": "user_collaboration_protocol",
}


class LocalUserHandbookIndex:
    """Owner-only compact recall and exact reads over local User cards."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        cards: UserDistillationStore,
        generated: LocalGeneratedAssetRepository,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.cards = cards
        self.generated = generated
        self.store = JsonStore(self.paths)
        self.root = self.paths.cache / "user-handbook-local"
        self.state_path = self.root / "state.json"
        self.index_path = self.root / "index.sqlite3"

    def search(
        self,
        owner_user_id: str,
        query: Mapping[str, Any],
        *,
        limit: int,
    ) -> dict[str, Any]:
        _validate_local_handbook_query(query)
        page_limit = max(1, min(int(limit), LOCAL_HANDBOOK_QUERY_LIMIT))
        try:
            state = self._load_current_state(owner_user_id)
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError):
            try:
                source = self._source_state(owner_user_id)
            except (OSError, sqlite3.DatabaseError, TypeError, ValueError):
                source = {}
            if _local_handbook_source_is_empty(source):
                return {
                    **self._unknown(
                        owner_user_id,
                        "insufficient_owner_specific_evidence",
                    ),
                    "retryable": False,
                    "catalog_version": "local-user-handbook:0:empty",
                }
            return self._unknown(
                owner_user_id,
                "local_handbook_search_index_unavailable",
            )
        terms = _query_terms(query)
        try:
            connection = self._open_index()
        except (OSError, sqlite3.DatabaseError):
            return self._unknown(
                owner_user_id,
                "local_handbook_search_index_unavailable",
            )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            governed_scope_ref = str(query.get("governed_scope_ref", ""))
            if terms:
                marks = ",".join("?" for _ in terms)
                if governed_scope_ref:
                    rows = connection.execute(
                        "SELECT posting.document_id, "
                        "COUNT(DISTINCT posting.term) AS hits "
                        "FROM postings posting JOIN document_scopes scope "
                        "ON scope.owner_user_id=posting.owner_user_id "
                        "AND scope.document_id=posting.document_id "
                        "WHERE posting.owner_user_id=? AND scope.scope_ref=? "
                        f"AND posting.term IN ({marks}) "
                        "GROUP BY posting.document_id "
                        "ORDER BY hits DESC, posting.document_id ASC LIMIT ?",
                        (
                            owner_user_id,
                            governed_scope_ref,
                            *terms,
                            LOCAL_HANDBOOK_CANDIDATE_BUDGET + 1,
                        ),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        "SELECT document_id, COUNT(DISTINCT term) AS hits "
                        "FROM postings WHERE owner_user_id=? "
                        f"AND term IN ({marks}) GROUP BY document_id "
                        "ORDER BY hits DESC, document_id ASC LIMIT ?",
                        (
                            owner_user_id,
                            *terms,
                            LOCAL_HANDBOOK_CANDIDATE_BUDGET + 1,
                        ),
                    ).fetchall()
            else:
                if governed_scope_ref:
                    rows = connection.execute(
                        "SELECT browse.document_id, 0 AS hits "
                        "FROM browse_candidates browse "
                        "JOIN document_scopes scope "
                        "ON scope.owner_user_id=browse.owner_user_id "
                        "AND scope.document_id=browse.document_id "
                        "WHERE browse.owner_user_id=? AND scope.scope_ref=? "
                        "ORDER BY browse.ordinal ASC LIMIT ?",
                        (
                            owner_user_id,
                            governed_scope_ref,
                            LOCAL_HANDBOOK_CANDIDATE_BUDGET + 1,
                        ),
                    ).fetchall()
                else:
                    rows = connection.execute(
                        "SELECT document_id, 0 AS hits FROM browse_candidates "
                        "WHERE owner_user_id=? ORDER BY ordinal ASC LIMIT ?",
                        (
                            owner_user_id,
                            LOCAL_HANDBOOK_CANDIDATE_BUDGET + 1,
                        ),
                    ).fetchall()
            ids = [
                str(row["document_id"])
                for row in rows[:LOCAL_HANDBOOK_CANDIDATE_BUDGET]
            ]
            recall_hits = {
                str(row["document_id"]): int(row["hits"] or 0)
                for row in rows[:LOCAL_HANDBOOK_CANDIDATE_BUDGET]
            }
            documents: list[dict[str, Any]] = []
            if ids:
                marks = ",".join("?" for _ in ids)
                encoded = {
                    str(row["document_id"]): str(row["document_json"])
                    for row in connection.execute(
                        "SELECT document_id, document_json FROM documents "
                        f"WHERE document_id IN ({marks})",
                        ids,
                    )
                }
                for document_id in ids:
                    value = json.loads(encoded[document_id])
                    if _document_matches(value, query):
                        value["rank_score"] = _document_score(
                            value,
                            query,
                            recall_hits.get(document_id, 0),
                        )
                        documents.append(value)
        except (KeyError, TypeError, ValueError, json.JSONDecodeError, sqlite3.DatabaseError):
            return self._unknown(
                owner_user_id,
                "local_handbook_search_index_unavailable",
            )
        finally:
            connection.close()
        documents.sort(
            key=lambda item: (
                int(item.get("rank_score", 0) or 0),
                str(item.get("updated_at", "")),
                str(item.get("local_resource_id", "")),
            ),
            reverse=True,
        )
        has_more = len(documents) > page_limit
        results = documents[:page_limit]
        return {
            "status": "ok" if results else "unknown",
            "reason": "" if results else "insufficient_owner_specific_evidence",
            "owner_user_id": owner_user_id,
            "results": results,
            "count": len(results),
            "candidate_scan_budget": LOCAL_HANDBOOK_CANDIDATE_BUDGET,
            "candidate_scanned": len(ids),
            "truncated": len(rows) > LOCAL_HANDBOOK_CANDIDATE_BUDGET or has_more,
            "index_kind": LOCAL_USER_HANDBOOK_INDEX_VERSION,
            "catalog_version": str(state.get("catalog_version", "")),
            "source": "local",
            "raw_evidence_read": False,
        }

    def read_exact(
        self,
        owner_user_id: str,
        selector: Mapping[str, Any],
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
    ) -> dict[str, Any]:
        selected = validate_user_handbook_read_selector(selector)
        if operation not in {
            "summary",
            "search",
            "line_range",
            "full_text",
        }:
            raise ValueError("handbook_read_operation_invalid")
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="handbook_query",
            )
        if (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or start_line < 1
            or isinstance(line_count, bool)
            or not isinstance(line_count, int)
            or not 1 <= line_count <= 500
        ):
            raise ValueError("handbook_line_range_invalid")
        if selected["source"] != "local":
            raise ValueError("local_user_handbook_selector_required")
        if selected["owner_user_id"] != owner_user_id:
            return {
                "status": "needs_permission",
                "reason": "local_user_handbook_owner_required",
                "handbook_read_selector": selected,
            }
        local_id = str(selected["local_resource_id"])
        control = self.cards.get_card_control(local_id)
        asset = self.generated.get_asset("user_distillation", local_id)
        if (
            control is None
            or asset is None
            or str(control.get("owner_user_id", "")) != owner_user_id
            or str(control.get("lifecycle_status", "")) != "active"
        ):
            return {
                "status": "not_found",
                "reason": "local_user_handbook_card_inactive",
                "handbook_read_selector": selected,
            }
        if (
            int(control.get("local_revision", 0) or 0)
            != int(selected["local_revision"])
            or str(control.get("local_content_hash", ""))
            != str(selected["local_content_hash"])
        ):
            return {
                "status": "stale",
                "reason": "local_user_handbook_selector_stale",
                "handbook_read_selector": selected,
            }
        revision = self.generated.read_local_revision(
            "user_distillation",
            local_id,
            int(selected["local_revision"]),
            str(selected["local_content_hash"]),
        )
        if revision is None:
            return {
                "status": "not_found",
                "reason": "local_user_handbook_revision_missing",
                "handbook_read_selector": selected,
            }
        heads = self.generated.get_heads("user_distillation", local_id)
        if (
            heads.latest_local is None
            or heads.latest_local.revision != int(selected["local_revision"])
            or heads.latest_local.content_hash
            != str(selected["local_content_hash"])
        ):
            return {
                "status": "stale",
                "reason": "local_user_handbook_head_stale",
                "handbook_read_selector": selected,
            }
        manifest = {
            **dict(asset.manifest),
            **dict(revision.route_payload.get("manifest", {})),
        }
        content = _progressive_payload(
            revision.content,
            manifest,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
        )
        return {
            "status": "readable_now",
            "source": "local",
            "owner_user_id": owner_user_id,
            "local_resource_id": local_id,
            "local_revision": revision.local_revision,
            "local_content_hash": revision.local_content_hash,
            "content_hash": revision.local_content_hash,
            "operation": operation,
            "loaded_mode": operation,
            **content,
            "handbook_read_selector": selected,
            "raw_evidence_read": False,
        }

    def maintenance_rebuild_if_needed(
        self,
        owner_user_id: str,
    ) -> dict[str, Any]:
        try:
            state = self._load_current_state(owner_user_id)
            return {
                "status": "current",
                "catalog_version": str(state.get("catalog_version", "")),
                "document_count": int(state.get("document_count", 0) or 0),
            }
        except (OSError, sqlite3.DatabaseError, TypeError, ValueError):
            source = self._source_state(owner_user_id)
            if _local_handbook_source_is_empty(source):
                return {
                    "status": "current",
                    "catalog_version": "local-user-handbook:0:empty",
                    "document_count": 0,
                }
            return self.rebuild(owner_user_id, source_state=source)

    def exact_revision_manifest(
        self,
        owner_user_id: str,
        selector: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Load only the exact local card manifest after selector rechecks."""

        selected = validate_user_handbook_read_selector(selector)
        checked = self.read_exact(
            owner_user_id,
            selected,
            operation="summary",
            query="",
            start_line=1,
            line_count=1,
        )
        if checked.get("status") != "readable_now":
            return checked
        local_id = str(selected["local_resource_id"])
        asset = self.generated.get_asset("user_distillation", local_id)
        revision = self.generated.read_local_revision(
            "user_distillation",
            local_id,
            int(selected["local_revision"]),
            str(selected["local_content_hash"]),
        )
        if asset is None or revision is None:
            return {
                "status": "not_found",
                "reason": "local_user_handbook_revision_missing",
                "handbook_read_selector": selected,
            }
        return {
            "status": "ok",
            "resource_type": asset.resource_type,
            "manifest": {
                **dict(asset.manifest),
                **dict(revision.route_payload.get("manifest", {})),
            },
            "handbook_read_selector": selected,
        }

    def _source_state(self, owner_user_id: str) -> dict[str, Any]:
        return {
            "cards": self.cards.card_catalog_state(owner_user_id),
            "generated": self.generated.catalog_state("user_distillation"),
        }

    def _load_current_state(self, owner_user_id: str) -> dict[str, Any]:
        source = self._source_state(owner_user_id)
        state = self.store.read_json(self.state_path, {})
        if (
            state.get("schema_version") == LOCAL_USER_HANDBOOK_INDEX_VERSION
            and state.get("owner_user_id") == owner_user_id
            and state.get("source_state") == source
            and self.index_path.is_file()
        ):
            return state
        raise ValueError("local_handbook_search_index_unavailable")

    @staticmethod
    def _unknown(owner_user_id: str, reason: str) -> dict[str, Any]:
        return {
            "status": "unknown",
            "reason": reason,
            "retryable": reason
            == "local_handbook_search_index_unavailable",
            "owner_user_id": owner_user_id,
            "results": [],
            "count": 0,
            "candidate_scan_budget": LOCAL_HANDBOOK_CANDIDATE_BUDGET,
            "candidate_scanned": 0,
            "truncated": False,
            "index_kind": LOCAL_USER_HANDBOOK_INDEX_VERSION,
            "catalog_version": "",
            "source": "local",
            "raw_evidence_read": False,
        }

    def rebuild(
        self,
        owner_user_id: str,
        *,
        source_state: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        source = dict(source_state or self._source_state(owner_user_id))
        documents: list[dict[str, Any]] = []
        for control in self.cards.list_card_controls(owner_user_id):
            local_id = str(control.get("local_resource_id", ""))
            try:
                asset = self.generated.get_asset("user_distillation", local_id)
                revision = self.generated.read_local_revision(
                    "user_distillation",
                    local_id,
                    int(control.get("local_revision", 0) or 0),
                    str(control.get("local_content_hash", "")),
                )
                binding = self.generated.get_canonical_binding(
                    "user_distillation", local_id
                )
            except (KeyError, OSError, TypeError, ValueError):
                continue
            if (
                asset is None
                or revision is None
                or asset.owner_user_id != owner_user_id
                or asset.resource_type not in CARD_TYPES
            ):
                continue
            manifest = {
                **dict(asset.manifest),
                **dict(revision.route_payload.get("manifest", {})),
            }
            selector = {
                "selector_version": USER_HANDBOOK_READ_SELECTOR_VERSION,
                "source": "local",
                "owner_user_id": owner_user_id,
                "local_resource_id": local_id,
                "local_revision": revision.local_revision,
                "local_content_hash": revision.local_content_hash,
            }
            canonical_base: dict[str, Any] = {}
            if (
                binding.binding_status == "bound"
                and binding.canonical_resource_id
                and int(binding.accepted_canonical_revision) > 0
                and binding.accepted_canonical_content_hash
                and str(control.get("canonical_resource_id", ""))
                == binding.canonical_resource_id
                and int(control.get("accepted_canonical_revision", 0) or 0)
                == int(binding.accepted_canonical_revision)
                and str(control.get("accepted_canonical_content_hash", ""))
                == binding.accepted_canonical_content_hash
            ):
                canonical_base = {
                    "canonical_resource_id": binding.canonical_resource_id,
                    "exact_revision": binding.accepted_canonical_revision,
                    "expected_content_hash": (
                        binding.accepted_canonical_content_hash
                    ),
                }
            method_components = _compact_method_components(
                manifest.get("method_components", [])
            )
            governed_scope_refs = _governed_scope_refs(
                manifest.get("scope_applications", [])
            )
            if not governed_scope_refs:
                continue
            documents.append(
                {
                    "candidate_ref_id": f"local:{local_id}:{revision.local_revision}",
                    "owner_user_id": owner_user_id,
                    "resource_type": asset.resource_type,
                    "title": str(manifest.get("title", "")),
                    "summary": str(manifest.get("summary", "")),
                    "work_domain": str(manifest.get("work_domain", "")),
                    "candidate_anchor": str(
                        manifest.get("candidate_anchor", "")
                    ),
                    "domain_tags": list(manifest.get("domain_tags", [])),
                    "transferable_application_contexts": list(
                        manifest.get(
                            "transferable_application_contexts", []
                        )
                    ),
                    "origin_examples": list(
                        manifest.get("origin_examples", [])
                    ),
                    "person_specific_delta": str(
                        manifest.get("person_specific_delta", "")
                    ),
                    "problem_types": list(manifest.get("problem_types", [])),
                    "question_types": list(manifest.get("question_types", [])),
                    "future_use_questions": list(
                        manifest.get("future_use_questions", [])
                    ),
                    "governed_scope_refs": governed_scope_refs,
                    "confirmation_state": str(
                        control.get("confirmation_state", "inferred")
                    ),
                    "maintenance_state": str(
                        control.get("maintenance_state", "clean")
                    ),
                    "lifecycle_status": "active",
                    "local_resource_id": local_id,
                    "local_revision": revision.local_revision,
                    "local_content_hash": revision.local_content_hash,
                    "binding_status": str(
                        control.get("binding_status", "local_only")
                    ),
                    "canonical_base": canonical_base,
                    "method_components": method_components,
                    "handbook_read_selector": selector,
                    "updated_at": str(control.get("updated_at", "")),
                    "raw_evidence_read": False,
                }
            )
        documents.sort(
            key=lambda item: (
                str(item.get("updated_at", "")),
                str(item.get("local_resource_id", "")),
            ),
            reverse=True,
        )
        content = _index_bytes(owner_user_id, documents)
        self.root.mkdir(parents=True, exist_ok=True)
        temporary = self.index_path.with_name(
            f".{self.index_path.name}.{uuid.uuid4().hex}.tmp"
        )
        temporary.write_bytes(content)
        atomic_replace(temporary, self.index_path)
        catalog_version = sha256_text(
            json.dumps(source, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        )
        state = {
            "schema_version": LOCAL_USER_HANDBOOK_INDEX_VERSION,
            "owner_user_id": owner_user_id,
            "source_state": source,
            "catalog_version": catalog_version,
            "document_count": len(documents),
            "candidate_scan_budget": LOCAL_HANDBOOK_CANDIDATE_BUDGET,
            "rebuilt_at": now_iso(),
        }
        self.store.write_json(self.state_path, state)
        return {**state, "status": "rebuilt"}

    def _open_index(self) -> sqlite3.Connection:
        return sqlite3.connect(
            self.index_path.resolve().as_uri() + "?mode=ro&immutable=1",
            uri=True,
        )


def _local_handbook_source_is_empty(source: Mapping[str, Any]) -> bool:
    return bool(source) and all(
        int(dict(source.get(kind, {})).get("generation", 0) or 0) == 0
        for kind in ("cards", "generated")
    )


def _index_bytes(owner_user_id: str, documents: list[dict[str, Any]]) -> bytes:
    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
            PRAGMA journal_mode=OFF;
            PRAGMA synchronous=OFF;
            CREATE TABLE documents(
                document_id TEXT PRIMARY KEY,
                owner_user_id TEXT NOT NULL,
                document_json TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE postings(
                owner_user_id TEXT NOT NULL,
                term TEXT NOT NULL,
                document_id TEXT NOT NULL,
                PRIMARY KEY(owner_user_id, term, document_id)
            ) WITHOUT ROWID;
            CREATE TABLE browse_candidates(
                owner_user_id TEXT NOT NULL,
                ordinal INTEGER NOT NULL,
                document_id TEXT NOT NULL,
                PRIMARY KEY(owner_user_id, ordinal)
            ) WITHOUT ROWID;
            CREATE TABLE document_scopes(
                owner_user_id TEXT NOT NULL,
                scope_ref TEXT NOT NULL,
                document_id TEXT NOT NULL,
                PRIMARY KEY(owner_user_id, scope_ref, document_id)
            ) WITHOUT ROWID;
            """
        )
        for ordinal, document in enumerate(documents):
            document_id = str(document["candidate_ref_id"])
            connection.execute(
                "INSERT INTO documents(document_id, owner_user_id, document_json) VALUES(?,?,?)",
                (
                    document_id,
                    owner_user_id,
                    json.dumps(document, ensure_ascii=False, sort_keys=True, separators=(",", ":")),
                ),
            )
            connection.execute(
                "INSERT INTO browse_candidates(owner_user_id, ordinal, document_id) VALUES(?,?,?)",
                (owner_user_id, ordinal, document_id),
            )
            connection.executemany(
                "INSERT INTO document_scopes(owner_user_id, scope_ref, document_id) VALUES(?,?,?)",
                [
                    (owner_user_id, scope_ref, document_id)
                    for scope_ref in document["governed_scope_refs"]
                ],
            )
            connection.executemany(
                "INSERT INTO postings(owner_user_id, term, document_id) VALUES(?,?,?)",
                [
                    (owner_user_id, term, document_id)
                    for term in sorted(_document_terms(document))
                ],
            )
        connection.commit()
        return bytes(connection.serialize())
    finally:
        connection.close()


def _document_terms(document: Mapping[str, Any]) -> set[str]:
    components = [
        item
        for item in document.get("method_components", [])
        if isinstance(item, Mapping)
    ]
    return set(
        sparse_search_document_terms(
            [
                # Preserve bounded n-gram coverage for the short title even
                # when the inferred anchor or summary is a long Chinese
                # sentence.  These are separate semantic fields, not one
                # serialized recall blob.
                document.get("title", ""),
                document.get("candidate_anchor", ""),
                document.get("summary", ""),
                [
                    document.get("resource_type", ""),
                    document.get("work_domain", ""),
                ],
                document.get("domain_tags", []),
                document.get("transferable_application_contexts", []),
                document.get("person_specific_delta", ""),
                document.get("problem_types", []),
                document.get("question_types", []),
                document.get("future_use_questions", []),
                [
                    item.get("component_role", "")
                    for item in components
                ],
                [
                    value
                    for item in components
                    for value in (
                        item.get("component_kind", ""),
                        item.get("step_key", ""),
                    )
                ],
            ],
            max_terms=SEARCH_DOCUMENT_MAX_TERMS,
        )
    )


def _validate_local_handbook_query(query: Mapping[str, Any]) -> None:
    if not isinstance(query, Mapping):
        raise ValueError("handbook_query_object_required")
    text = query.get("text", "")
    raw_terms = query.get("terms", [])
    if not isinstance(text, str):
        raise ValueError("handbook_query_text_string_required")
    if not isinstance(raw_terms, list) or any(
        not isinstance(item, str) for item in raw_terms
    ):
        raise ValueError("handbook_query_terms_string_array_required")
    if not isinstance(query.get("governed_scope_ref", ""), str):
        raise ValueError("handbook_query_governed_scope_ref_string_required")
    validate_search_query(
        " ".join([text, *raw_terms]),
        reason_prefix="handbook_query",
    )


def _query_terms(query: Mapping[str, Any]) -> list[str]:
    explicit_values = [
        *query.get("problem_types", []),
        *query.get("question_types", []),
        *query.get("component_roles", []),
        *query.get("resource_types", []),
        *query.get("work_domains", []),
        query.get("question_type", ""),
        *query.get("terms", []),
    ]
    result: list[str] = []
    seen: set[str] = set()

    def add(values: list[str]) -> None:
        for value in values:
            if value and value not in seen:
                result.append(value)
                seen.add(value)
                if len(result) >= LOCAL_HANDBOOK_QUERY_TERM_BUDGET:
                    return

    for raw in explicit_values:
        add(_ordered_surface_terms(str(raw), include_ngrams=False))
        if len(result) >= LOCAL_HANDBOOK_QUERY_TERM_BUDGET:
            return result
    add(_ordered_surface_terms(str(query.get("text", "")), include_ngrams=True))
    return result[:LOCAL_HANDBOOK_QUERY_TERM_BUDGET]


def _ordered_surface_terms(value: str, *, include_ngrams: bool) -> list[str]:
    text = str(value or "").casefold()
    result: list[str] = []
    seen: set[str] = set()

    def append(item: str) -> None:
        normalized = item.strip()
        if 1 < len(normalized) <= 80 and normalized not in seen:
            result.append(normalized)
            seen.add(normalized)

    for match in _TOKEN.finditer(text):
        token = match.group(0)
        if not re.search(r"[\u4e00-\u9fff]", token):
            append(token)
    if not include_ngrams:
        for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", text):
            append(phrase)
        return result
    for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", text):
        if len(phrase) <= 12:
            append(phrase)
        # Every ordinary question keeps bigram coverage from its whole span;
        # longer 3/4-grams are then sampled uniformly across start/middle/end.
        for index in _uniform_positions(max(0, len(phrase) - 1), 40):
            append(phrase[index : index + 2])
        for index in _uniform_positions(max(0, len(phrase) - 2), 12):
            for size in (4, 3):
                if index + size <= len(phrase):
                    append(phrase[index : index + size])
    return result


def _uniform_positions(length: int, limit: int) -> list[int]:
    if length <= 0:
        return []
    count = min(int(length), max(1, int(limit)))
    if count == 1:
        return [0]
    return sorted(
        {
            round(index * (length - 1) / (count - 1))
            for index in range(count)
        }
    )


def _document_score(
    document: Mapping[str, Any],
    query: Mapping[str, Any],
    recall_hits: int,
) -> int:
    score = max(0, int(recall_hits)) * 10
    for query_name, document_name, weight in (
        ("problem_types", "problem_types", 30),
        ("question_types", "question_types", 24),
        ("resource_types", "resource_type", 16),
        ("work_domains", "work_domain", 12),
    ):
        requested = {str(item) for item in query.get(query_name, [])}
        value = document.get(document_name, [])
        actual = (
            {str(item) for item in value}
            if isinstance(value, list)
            else {str(value)}
        )
        score += weight * len(requested.intersection(actual))
    requested_roles = {
        str(item) for item in query.get("component_roles", [])
    }
    actual_roles = {
        str(item.get("component_role", ""))
        for item in document.get("method_components", [])
        if isinstance(item, Mapping)
    }
    score += 24 * len(requested_roles.intersection(actual_roles))
    question_type = str(query.get("question_type", ""))
    if question_type and question_type in {
        str(item) for item in document.get("question_types", [])
    }:
        score += 20
    return score


def _document_matches(document: Mapping[str, Any], query: Mapping[str, Any]) -> bool:
    governed_scope_ref = str(query.get("governed_scope_ref", ""))
    if governed_scope_ref and governed_scope_ref not in {
        str(item) for item in document.get("governed_scope_refs", [])
    }:
        return False
    for query_name, document_name in (
        ("resource_types", "resource_type"),
        ("work_domains", "work_domain"),
    ):
        expected = {str(item) for item in query.get(query_name, [])}
        if expected and str(document.get(document_name, "")) not in expected:
            return False
    for query_name, document_name in (
        ("problem_types", "problem_types"),
        ("question_types", "question_types"),
    ):
        expected = {str(item) for item in query.get(query_name, [])}
        if expected and not expected.intersection(
            str(item) for item in document.get(document_name, [])
        ):
            return False
    maintenance = {str(item) for item in query.get("maintenance_states", [])}
    if maintenance and str(document.get("maintenance_state", "")) not in maintenance:
        return False
    if not bool(query.get("include_inferred", True)) and document.get(
        "confirmation_state"
    ) != "owner_confirmed":
        return False
    component_roles = {
        str(item) for item in query.get("component_roles", [])
    }
    if component_roles and not component_roles.intersection(
        str(item.get("component_role", ""))
        for item in document.get("method_components", [])
        if isinstance(item, Mapping)
    ):
        return False
    return True


def _compact_method_components(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        {
            key: item.get(key, "")
            for key in (
                "component_ref_id",
                "step_key",
                "component_slot_key",
                "component_role",
                "component_kind",
                "requiredness",
                "content_strategy",
            )
        }
        for item in value[:50]
        if isinstance(item, Mapping)
    ]


def build_handbook_interpretation(
    *,
    question_type: str,
    question_text: str,
    card: Mapping[str, Any],
    content: str,
) -> dict[str, Any]:
    """Project one exact Handbook card into an intent-specific answer shape.

    This is deliberately deterministic: the person abstraction has already
    been governed by the local and central LLM stages.  The usage side selects
    only fields present in the exact authorized revision and never invents a
    missing owner belief, step, exception, or response rule.
    """

    if question_type not in HANDBOOK_CONSUMPTION_INTENTS:
        raise ValueError("handbook_consumption_intent_invalid")
    expected_type = HANDBOOK_INTENT_CARD_TYPES[question_type]
    resource_type = str(card.get("resource_type", ""))
    if resource_type != expected_type:
        raise ValueError("handbook_consumption_card_type_mismatch")
    sections = _handbook_markdown_sections(content)
    person_delta = str(card.get("person_specific_delta", "")).strip()
    if question_type == "interpret_expression":
        senses = _handbook_context_senses(
            sections.get("语境义项", ""),
            question_text,
        )
        selected = [item for item in senses if item["selected"]]
        actions = _unique_strings(
            [
                *(
                    action
                    for sense in selected
                    for action in sense["action_translation"]
                ),
                *_handbook_list(sections.get("行动翻译", "")),
            ]
        )
        clarifications = _handbook_list(
            sections.get("避免误解的澄清问题", "")
        )
        if senses and not selected and not clarifications:
            clarifications = ["这里具体是在什么工作语境中使用这个表达？"]
        answer = {
            "core_meaning": _handbook_text(
                sections.get("核心含义", ""),
                str(card.get("summary", "")),
            ),
            "person_specific_delta": person_delta,
            "context_senses": senses,
            "selected_contexts": [item["context"] for item in selected],
            "selection_basis": _unique_strings(
                signal
                for item in selected
                for signal in item["selection_signals"]
            ),
            "common_misunderstandings": _handbook_list(
                sections.get("常见误解", "")
            ),
            "recommended_actions": actions,
            "boundaries": _handbook_list(
                sections.get("边界与反例", "")
            ),
            "clarifying_questions": clarifications,
            "interpretation_state": (
                "grounded_context_match"
                if selected or not senses
                else "context_clarification_recommended"
            ),
        }
    elif question_type == "understand_judgment":
        answer = {
            "decision_question": _handbook_text(
                sections.get("决策问题", ""),
                str(card.get("summary", "")),
            ),
            "person_specific_delta": person_delta,
            "applicable_situation": _handbook_text(
                sections.get("适用场景", ""), ""
            ),
            "signal_priority": _handbook_list(
                sections.get("判断信号优先级", "")
            ),
            "tradeoffs": _handbook_list(sections.get("权衡方式", "")),
            "exceptions": _handbook_list(
                sections.get("例外与反例", "")
            ),
            "recommended_actions": _handbook_list(
                sections.get("对协作者行动的影响", "")
            ),
            "clarifying_questions": [],
        }
    elif question_type == "apply_method":
        answer = {
            "situation": _handbook_text(
                sections.get("适用场景", ""),
                str(card.get("summary", "")),
            ),
            "person_specific_delta": person_delta,
            "applicability": _handbook_list(
                sections.get("适用条件", "")
            ),
            "non_applicability": _handbook_list(
                sections.get("不适用条件", "")
            ),
            "steps": _handbook_list(sections.get("步骤", "")),
            "decision_points": _handbook_list(
                sections.get("决策点与分支", "")
            ),
            "quality_gates": _handbook_list(
                sections.get("质量门", "")
            ),
            "failure_modes": _handbook_list(
                sections.get("失败模式", "")
            ),
            "stopping_conditions": _handbook_list(
                sections.get("停止条件", "")
            ),
            "ownership_basis": _handbook_text(
                sections.get("个人归属依据", ""), ""
            ),
            "method_components": [
                dict(item)
                for item in card.get("method_components", [])
                if isinstance(item, Mapping)
            ],
            "clarifying_questions": [],
        }
    else:
        clarifications = _handbook_list(sections.get("澄清方式", ""))
        answer = {
            "situation": _handbook_text(
                sections.get("适用场景", ""),
                str(card.get("summary", "")),
            ),
            "person_specific_delta": person_delta,
            "trigger_signals": _handbook_list(
                sections.get("触发信号", "")
            ),
            "collaboration_intent": _handbook_text(
                sections.get("协作意图", ""),
                str(card.get("summary", "")),
            ),
            "recommended_responses": _handbook_list(
                sections.get("推荐响应", "")
            ),
            "prohibited_responses": _handbook_list(
                sections.get("不应采取的动作", "")
            ),
            "invalidation_conditions": _handbook_list(
                sections.get("失效条件", "")
            ),
            "boundaries": _handbook_list(sections.get("边界", "")),
            "clarifying_questions": clarifications,
        }
    return {
        "answer_schema": f"user_handbook_{question_type}.v1",
        "question_type": question_type,
        "resource_type": resource_type,
        "answer": answer,
        "grounded_only_in_exact_card": True,
        "raw_evidence_read": False,
    }


def handbook_consumption_clarifications(question_type: str) -> list[str]:
    return {
        "interpret_expression": [
            "请提供 owner 的具体原话以及它出现的工作语境。"
        ],
        "understand_judgment": [
            "请说明 owner 正在判断的对象、备选方案和关键约束。"
        ],
        "apply_method": [
            "请说明要复用的方法所解决的问题和当前输入条件。"
        ],
        "collaborate_with": [
            "请提供 owner 的具体话术或行为信号以及当前协作阶段。"
        ],
    }.get(question_type, [])


def _handbook_markdown_sections(content: str) -> dict[str, str]:
    sections: dict[str, str] = {}
    current = ""
    lines: list[str] = []
    for raw_line in str(content).splitlines():
        line = raw_line.rstrip()
        if line.startswith("## "):
            if current:
                rendered = "\n".join(lines).strip()
                sections[current] = "\n\n".join(
                    item
                    for item in (sections.get(current, ""), rendered)
                    if item
                )
            current = line[3:].strip()
            lines = []
            continue
        if current:
            lines.append(line)
    if current:
        rendered = "\n".join(lines).strip()
        sections[current] = "\n\n".join(
            item
            for item in (sections.get(current, ""), rendered)
            if item
        )
    return sections


def _handbook_text(value: str, fallback: str) -> str:
    lines = [
        line.strip()
        for line in str(value).splitlines()
        if line.strip()
        and not line.lstrip().startswith(("- ", "* "))
        and not re.match(r"^\d+[.)]\s+", line.lstrip())
        and not line.startswith("### ")
        and not (line.startswith("**") and line.endswith("**"))
    ]
    return " ".join(lines).strip() or str(fallback).strip()


def _handbook_list(value: str) -> list[str]:
    items: list[str] = []
    fallback: list[str] = []
    for raw_line in str(value).splitlines():
        line = raw_line.strip()
        if line.startswith(("- ", "* ")):
            item = line[2:].strip()
        else:
            match = re.match(r"^\d+[.)]\s+(.+)$", line)
            item = match.group(1).strip() if match else ""
        if item and item not in items:
            items.append(item)
        elif (
            line
            and not line.startswith("#")
            and not (line.startswith("**") and line.endswith("**"))
            and line not in fallback
        ):
            fallback.append(line)
    return items or fallback


def _handbook_context_senses(
    value: str,
    question_text: str,
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    mode = "meaning"
    meaning: list[str] = []

    def finish() -> None:
        nonlocal current, meaning
        if current is None:
            return
        current["meaning"] = " ".join(meaning).strip()
        current["selected"] = _handbook_context_matches(
            str(current["context"]),
            question_text,
        )
        result.append(current)
        current = None
        meaning = []

    for raw_line in str(value).splitlines():
        line = raw_line.strip()
        if line.startswith("### "):
            finish()
            current = {
                "context": line[4:].strip(),
                "meaning": "",
                "selection_signals": [],
                "action_translation": [],
                "selected": False,
            }
            mode = "meaning"
            continue
        if current is None or not line:
            continue
        if line == "**语境选择信号**":
            mode = "signals"
            continue
        if line == "**行动翻译**":
            mode = "actions"
            continue
        if line.startswith(("- ", "* ")):
            item = line[2:].strip()
            if mode == "signals" and item:
                current["selection_signals"].append(item)
            elif mode == "actions" and item:
                current["action_translation"].append(item)
            continue
        if mode == "meaning":
            meaning.append(line)
    finish()
    return result


def _handbook_context_matches(context: str, question_text: str) -> bool:
    normalized_context = "".join(context.casefold().split())
    normalized_question = "".join(str(question_text).casefold().split())
    if not normalized_context or not normalized_question:
        return False
    if normalized_context in normalized_question:
        return True
    compact = re.sub(r"[^\w\u4e00-\u9fff]+", "", normalized_context)
    return any(
        compact[index : index + 2] in normalized_question
        for index in range(max(0, len(compact) - 1))
        if len(compact[index : index + 2]) == 2
    )


def _unique_strings(values: Any) -> list[str]:
    result: list[str] = []
    for value in values:
        item = str(value).strip()
        if item and item not in result:
            result.append(item)
    return result


def _governed_scope_refs(value: Any) -> list[str]:
    if (
        not isinstance(value, list)
        or not value
        or len(value) > USER_SCOPE_APPLICATION_LIMIT
    ):
        return []
    refs: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping):
            return []
        scope_ref = str(item.get("scope_ref", ""))
        if not scope_ref or scope_ref in refs:
            return []
        refs.add(scope_ref)
    return sorted(refs)


def _progressive_payload(
    content: str,
    manifest: Mapping[str, Any],
    *,
    operation: str,
    query: str,
    start_line: int,
    line_count: int,
) -> dict[str, Any]:
    if operation not in {
        "summary",
        "search",
        "line_range",
        "full_text",
    }:
        raise ValueError("handbook_read_operation_invalid")
    if operation == "summary":
        return {"content": str(manifest.get("summary", ""))}
    lines = content.splitlines()
    if operation == "line_range":
        start = max(1, int(start_line))
        end = min(len(lines), start + max(1, min(int(line_count), 500)) - 1)
        selected = [
            {"line_number": line_number, "text": lines[line_number - 1]}
            for line_number in range(start, end + 1)
        ]
        return {
            "start_line": start,
            "end_line": end,
            "line_count": len(selected),
            "lines": selected,
        }
    if operation == "search":
        normalized = str(query).strip()
        needle = normalized.casefold()
        matches = [
            {"line_number": index, "text": line}
            for index, line in enumerate(lines, start=1)
            if needle and needle in line.casefold()
        ][:20]
        return {
            "query": normalized,
            "matches": matches,
            "match_count": len(matches),
        }
    if operation == "full_text":
        return {"content": content}
    raise ValueError("handbook_read_operation_invalid")


__all__ = [
    "LOCAL_HANDBOOK_CANDIDATE_BUDGET",
    "LocalUserHandbookIndex",
]
