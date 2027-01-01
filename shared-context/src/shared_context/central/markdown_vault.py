"""MD-First storage engine with a disposable, auto-reconciling SQLite search index.

Source of Truth:
    Human-readable Markdown files with YAML frontmatter under ``vault_root``.
    Admins can inspect, edit, move, or delete any ``.md`` file directly on disk.

Derived Cache:
    ``<vault_root>/_index.sqlite3`` accelerates listing and hybrid search.
    Deleting ``_index.sqlite3`` is always safe: it rebuilds from ``.md`` files
    in milliseconds on the next read or explicit ``reindex()``.
"""

from __future__ import annotations

from contextlib import closing
from dataclasses import dataclass
import json
from pathlib import Path
import shutil
import sqlite3
import threading
import time
from typing import Any, Callable, Mapping

from ..contracts.hybrid_search import expand_query_terms, hybrid_rerank_candidates
from ..contracts.playbooks import (
    parse_markdown_document,
    render_markdown_document,
    safe_path_segment,
    validate_doc_id,
)
from ..contracts.query import sparse_search_document_terms
from ..contracts.sqlite_runtime import (
    ensure_runtime_sqlite_wal,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.storage import atomic_write_bytes, process_file_lock
from ..contracts.utils import now_iso, sha256_bytes, sha256_text


VAULT_INDEX_VERSION = "md_vault_index.v1"
SYNC_THROTTLE_SECONDS = 3.0


class VaultConflictError(RuntimeError):
    """Optimistic-lock revision mismatch when writing a Markdown document."""


class VaultNotFoundError(KeyError):
    """Requested document does not exist in the vault."""


@dataclass(frozen=True)
class VaultDocument:
    doc_id: str
    rel_path: str
    frontmatter: dict[str, Any]
    body: str
    content_sha256: str
    mtime_ns: int
    size_bytes: int
    revision: int

    def as_dict(self, *, include_body: bool = True) -> dict[str, Any]:
        out: dict[str, Any] = {
            **self.frontmatter,
            "id": self.doc_id,
            "rel_path": self.rel_path,
            "content_hash": self.content_sha256,
            "revision": self.revision,
        }
        if include_body:
            out["body"] = self.body
        return out


def _derive_title_from_markdown(body: str, path: Path) -> str:
    for line in str(body or "").splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            title = stripped.lstrip("#").strip()
            if title:
                return title[:160]
    return path.stem[:160]


def _derive_id_from_path(rel_path: str) -> str:
    stem = Path(rel_path).stem
    if "__" in stem:
        candidate = stem.rsplit("__", 1)[-1].strip()
        try:
            return validate_doc_id(candidate)
        except ValueError:
            pass
    return f"doc_{sha256_text(rel_path)[-12:]}"


def _extract_index_terms(meta: Mapping[str, Any], body: str) -> list[str]:
    parts: list[str] = []
    for key in (
        "title",
        "summary",
        "canonical_name",
        "design_object_key",
        "owner_name",
        "owner_role",
        "owner_user_id",
        "kind",
        "design_domain",
        "project_id",
    ):
        val = meta.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val)
    for key in (
        "triggers",
        "tools_used",
        "skills_used",
        "touched_patterns",
        "error_signatures",
        "tags",
        "intents",
        "module_terms",
        "object_aliases",
    ):
        vals = meta.get(key)
        if isinstance(vals, list):
            parts.extend(str(item) for item in vals if item)
    if body:
        parts.append(body[:6000])
    return sparse_search_document_terms(" ".join(parts))


class MarkdownVault:
    """Thread- and process-safe Markdown-first repository with disposable SQLite index."""

    def __init__(
        self,
        root: Path,
        *,
        vault_name: str,
        sync_throttle_seconds: float = SYNC_THROTTLE_SECONDS,
    ) -> None:
        self.root = Path(root).expanduser().resolve()
        self.vault_name = str(vault_name or "vault").strip()
        self.index_path = self.root / "_index.sqlite3"
        self.lock_path = self.root / ".vault.lock"
        self._thread_lock = threading.RLock()
        self._last_sync_monotonic = 0.0
        self._sync_throttle_seconds = max(0.0, float(sync_throttle_seconds))
        self.root.mkdir(parents=True, exist_ok=True)
        self._ensure_index_schema()

    def _ensure_index_schema(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        needs_recreate = False
        if self.index_path.exists():
            try:
                with closing(open_runtime_sqlite(self.index_path)) as db:
                    row = db.execute(
                        "SELECT value FROM vault_meta WHERE key='index_version'"
                    ).fetchone()
                    if row is None or str(row["value"]) != VAULT_INDEX_VERSION:
                        needs_recreate = True
            except sqlite3.DatabaseError:
                needs_recreate = True
        if needs_recreate:
            self._unlink_index_files()
        ensure_runtime_sqlite_wal(self.index_path)
        with runtime_sqlite_transaction(self.index_path, foreign_keys=True) as db:
            db.executescript(
                """
                CREATE TABLE IF NOT EXISTS vault_meta(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS docs(
                    doc_id TEXT PRIMARY KEY,
                    rel_path TEXT NOT NULL UNIQUE,
                    mtime_ns INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    project_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    status TEXT NOT NULL,
                    visibility TEXT NOT NULL,
                    title TEXT NOT NULL,
                    summary TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL,
                    meta_json TEXT NOT NULL,
                    body_text TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_vault_docs_project
                    ON docs(project_id, status, visibility);
                CREATE INDEX IF NOT EXISTS idx_vault_docs_owner
                    ON docs(owner_user_id, status);
                CREATE TABLE IF NOT EXISTS postings(
                    doc_id TEXT NOT NULL REFERENCES docs(doc_id) ON DELETE CASCADE,
                    term TEXT NOT NULL,
                    PRIMARY KEY(doc_id, term)
                );
                CREATE INDEX IF NOT EXISTS idx_vault_postings_term
                    ON postings(term, doc_id);
                """
            )
            db.execute(
                "INSERT INTO vault_meta(key, value) VALUES('index_version', ?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (VAULT_INDEX_VERSION,),
            )

    def _unlink_index_files(self) -> None:
        for suffix in ("", "-wal", "-shm"):
            candidate = Path(str(self.index_path) + suffix)
            try:
                if candidate.exists():
                    candidate.unlink()
            except OSError:
                pass

    def _iter_disk_markdown_files(self) -> list[tuple[str, Path, int, int]]:
        results: list[tuple[str, Path, int, int]] = []
        if not self.root.is_dir():
            return results
        for path in self.root.rglob("*.md"):
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(self.root)
            except ValueError:
                continue
            # Ignore internal files/dirs prefixed with '.' or '_index'
            if any(part.startswith(".") for part in rel.parts) or rel.name.startswith("_"):
                continue
            try:
                stat = path.stat()
            except OSError:
                continue
            results.append((rel.as_posix(), path, int(stat.st_mtime_ns), int(stat.st_size)))
        results.sort(key=lambda item: item[0])
        return results

    def _parse_disk_file(self, rel_path: str, path: Path, mtime_ns: int, size_bytes: int) -> VaultDocument:
        raw_bytes = path.read_bytes()
        content_sha256 = sha256_bytes(raw_bytes)
        raw_text = raw_bytes.decode("utf-8", errors="replace")
        meta, body = parse_markdown_document(raw_text)
        doc_id_raw = str(meta.get("id") or meta.get("canonical_resource_id") or "").strip()
        try:
            doc_id = validate_doc_id(doc_id_raw) if doc_id_raw else _derive_id_from_path(rel_path)
        except ValueError:
            doc_id = _derive_id_from_path(rel_path)

        rel_parts = Path(rel_path).parts
        inferred_project = ""
        if len(rel_parts) >= 2 and not rel_parts[0].startswith("_"):
            inferred_project = rel_parts[0]

        frontmatter = dict(meta)
        frontmatter["id"] = doc_id
        if not str(frontmatter.get("project_id") or "").strip() and inferred_project:
            frontmatter["project_id"] = inferred_project
        if not str(frontmatter.get("title") or "").strip():
            frontmatter["title"] = _derive_title_from_markdown(body, path)
        if not str(frontmatter.get("summary") or "").strip():
            first = next(
                (
                    line.lstrip("#- ").strip()
                    for line in body.splitlines()
                    if line.strip() and not line.strip().startswith("#")
                ),
                str(frontmatter["title"]),
            )
            frontmatter["summary"] = first[:400]
        revision = max(1, int(frontmatter.get("revision", 1) or 1))
        frontmatter["revision"] = revision
        if not str(frontmatter.get("updated_at") or "").strip():
            frontmatter["updated_at"] = now_iso()

        return VaultDocument(
            doc_id=doc_id,
            rel_path=rel_path,
            frontmatter=frontmatter,
            body=body,
            content_sha256=content_sha256,
            mtime_ns=mtime_ns,
            size_bytes=size_bytes,
            revision=revision,
        )

    def _upsert_doc_in_tx(self, db: sqlite3.Connection, doc: VaultDocument) -> None:
        meta = doc.frontmatter
        # Remove any stale row holding the same rel_path with a different doc_id
        db.execute(
            "DELETE FROM docs WHERE rel_path=? AND doc_id<>?",
            (doc.rel_path, doc.doc_id),
        )
        db.execute(
            """
            INSERT INTO docs(
                doc_id, rel_path, mtime_ns, size_bytes, content_sha256,
                project_id, owner_user_id, kind, status, visibility,
                title, summary, revision, updated_at, meta_json, body_text
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(doc_id) DO UPDATE SET
                rel_path=excluded.rel_path,
                mtime_ns=excluded.mtime_ns,
                size_bytes=excluded.size_bytes,
                content_sha256=excluded.content_sha256,
                project_id=excluded.project_id,
                owner_user_id=excluded.owner_user_id,
                kind=excluded.kind,
                status=excluded.status,
                visibility=excluded.visibility,
                title=excluded.title,
                summary=excluded.summary,
                revision=excluded.revision,
                updated_at=excluded.updated_at,
                meta_json=excluded.meta_json,
                body_text=excluded.body_text
            """,
            (
                doc.doc_id,
                doc.rel_path,
                doc.mtime_ns,
                doc.size_bytes,
                doc.content_sha256,
                str(meta.get("project_id") or ""),
                str(meta.get("owner_user_id") or ""),
                str(meta.get("kind") or meta.get("design_domain") or ""),
                str(meta.get("status") or meta.get("lifecycle_status") or "active"),
                str(meta.get("visibility") or "project"),
                str(meta.get("title") or ""),
                str(meta.get("summary") or ""),
                int(doc.revision),
                str(meta.get("updated_at") or ""),
                json.dumps(meta, ensure_ascii=False, separators=(",", ":")),
                doc.body,
            ),
        )
        db.execute("DELETE FROM postings WHERE doc_id=?", (doc.doc_id,))
        terms = _extract_index_terms(meta, doc.body)
        if terms:
            db.executemany(
                "INSERT OR IGNORE INTO postings(doc_id, term) VALUES(?, ?)",
                [(doc.doc_id, term) for term in terms],
            )

    def sync_index(self, *, force: bool = False) -> dict[str, int]:
        """Incrementally reconcile ``_index.sqlite3`` with ``.md`` files on disk."""

        with self._thread_lock:
            now = time.monotonic()
            if (
                not force
                and self.index_path.exists()
                and (now - self._last_sync_monotonic) < self._sync_throttle_seconds
            ):
                return {"added": 0, "updated": 0, "removed": 0}
            if not self.index_path.exists():
                self._ensure_index_schema()
            try:
                return self._sync_index_locked()
            except sqlite3.DatabaseError:
                self._unlink_index_files()
                self._ensure_index_schema()
                return self._sync_index_locked()

    def _sync_index_locked(self) -> dict[str, int]:
        disk_files = self._iter_disk_markdown_files()
        disk_by_rel = {rel: (path, mtime_ns, size) for rel, path, mtime_ns, size in disk_files}
        with closing(open_runtime_sqlite(self.index_path)) as db:
            indexed: dict[str, tuple[str, int, int]] = {
                str(row["rel_path"]): (
                    str(row["doc_id"]),
                    int(row["mtime_ns"]),
                    int(row["size_bytes"]),
                )
                for row in db.execute(
                    "SELECT doc_id, rel_path, mtime_ns, size_bytes FROM docs"
                ).fetchall()
            }
        to_remove = [
            doc_id
            for rel_path, (doc_id, _, _) in indexed.items()
            if rel_path not in disk_by_rel
        ]
        to_upsert: list[tuple[str, Path, int, int, bool]] = []
        for rel_path, (path, mtime_ns, size) in disk_by_rel.items():
            existing = indexed.get(rel_path)
            if existing is not None and existing[1] == mtime_ns and existing[2] == size:
                continue
            to_upsert.append((rel_path, path, mtime_ns, size, existing is None))

        if not to_remove and not to_upsert:
            self._last_sync_monotonic = time.monotonic()
            return {"added": 0, "updated": 0, "removed": 0}

        parsed_docs: list[tuple[VaultDocument, bool]] = []
        for rel_path, path, mtime_ns, size, is_new in to_upsert:
            try:
                doc = self._parse_disk_file(rel_path, path, mtime_ns, size)
            except OSError:
                continue
            parsed_docs.append((doc, is_new))

        added = 0
        updated = 0
        removed = 0
        with runtime_sqlite_transaction(self.index_path, foreign_keys=True) as db:
            for doc_id in to_remove:
                db.execute("DELETE FROM docs WHERE doc_id=?", (doc_id,))
                removed += 1
            for doc, is_new in parsed_docs:
                self._upsert_doc_in_tx(db, doc)
                if is_new:
                    added += 1
                else:
                    updated += 1
        self._last_sync_monotonic = time.monotonic()
        return {"added": added, "updated": updated, "removed": removed}

    def _reindex_locked(self) -> dict[str, Any]:
        self._unlink_index_files()
        self._ensure_index_schema()
        delta = self._sync_index_locked()
        count = self.count_docs()
        return {
            "status": "ok",
            "vault": self.vault_name,
            "doc_count": count,
            "indexed": delta,
            "rebuilt_at": now_iso(),
        }

    def reindex(self) -> dict[str, Any]:
        """Delete ``_index.sqlite3`` and rebuild it completely from disk ``.md`` files."""

        with self._thread_lock, process_file_lock(self.lock_path):
            return self._reindex_locked()

    def count_docs(self) -> int:
        self.sync_index()
        with closing(open_runtime_sqlite(self.index_path)) as db:
            row = db.execute("SELECT COUNT(*) AS cnt FROM docs").fetchone()
            return int(row["cnt"] if row else 0)

    def put(
        self,
        *,
        doc_id: str,
        rel_path: str,
        frontmatter: Mapping[str, Any],
        body: str,
        expected_revision: int | None = None,
    ) -> VaultDocument:
        clean_id = validate_doc_id(doc_id)
        normalized_rel = str(rel_path or "").replace("\\", "/").strip("/")
        if not normalized_rel or not normalized_rel.endswith(".md") or ".." in Path(normalized_rel).parts:
            raise ValueError("vault_rel_path_invalid")

        with self._thread_lock, process_file_lock(self.lock_path):
            self.sync_index(force=True)
            existing = self._get_locked(clean_id)
            if expected_revision is not None:
                actual_rev = existing.revision if existing is not None else 0
                if int(expected_revision) != actual_rev:
                    raise VaultConflictError(
                        f"revision_conflict:expected={expected_revision}:actual={actual_rev}"
                    )

            stamp = now_iso()
            next_revision = (existing.revision + 1) if existing is not None else max(
                1, int(frontmatter.get("revision", 1) or 1)
            )
            merged_fm = dict(frontmatter)
            merged_fm["id"] = clean_id
            merged_fm["revision"] = next_revision
            merged_fm["created_at"] = (
                str(existing.frontmatter.get("created_at") or stamp)
                if existing is not None
                else str(merged_fm.get("created_at") or stamp)
            )
            merged_fm["updated_at"] = stamp

            rendered = render_markdown_document(merged_fm, body)
            target_path = (self.root / normalized_rel).resolve()
            if not target_path.is_relative_to(self.root):
                raise ValueError("vault_path_escape_forbidden")
            target_path.parent.mkdir(parents=True, exist_ok=True)
            atomic_write_bytes(target_path, rendered.encode("utf-8"))

            # If document moved to a new path (e.g. slug or visibility changed), remove old file.
            if existing is not None and existing.rel_path != normalized_rel:
                old_path = (self.root / existing.rel_path).resolve()
                if old_path.is_file() and old_path.is_relative_to(self.root):
                    try:
                        old_path.unlink()
                    except OSError:
                        pass
                    self._prune_empty_parents(old_path.parent)

            stat = target_path.stat()
            doc = self._parse_disk_file(
                normalized_rel,
                target_path,
                int(stat.st_mtime_ns),
                int(stat.st_size),
            )
            with runtime_sqlite_transaction(self.index_path, foreign_keys=True) as db:
                self._upsert_doc_in_tx(db, doc)
            self._last_sync_monotonic = time.monotonic()
            return doc

    def delete(self, doc_id: str) -> bool:
        clean_id = validate_doc_id(doc_id)
        with self._thread_lock, process_file_lock(self.lock_path):
            self.sync_index(force=True)
            existing = self._get_locked(clean_id)
            if existing is None:
                return False
            target = (self.root / existing.rel_path).resolve()
            if target.is_file() and target.is_relative_to(self.root):
                target.unlink()
                self._prune_empty_parents(target.parent)
            with runtime_sqlite_transaction(self.index_path, foreign_keys=True) as db:
                db.execute("DELETE FROM docs WHERE doc_id=?", (clean_id,))
            self._last_sync_monotonic = time.monotonic()
            return True

    def _prune_empty_parents(self, directory: Path) -> None:
        current = directory
        while current != self.root and current.is_relative_to(self.root):
            try:
                current.rmdir()
            except OSError:
                break
            current = current.parent

    def migrate_project(
        self,
        source_project_id: str,
        target_project_id: str,
    ) -> int:
        """Move all Markdown documents belonging to ``source_project_id`` into ``target_project_id``."""

        src_id = str(source_project_id or "").strip()
        dst_id = str(target_project_id or "").strip()
        if not src_id or not dst_id or src_id == dst_id:
            return 0
        src_seg = safe_path_segment(src_id, fallback="project")
        dst_seg = safe_path_segment(dst_id, fallback="project")
        migrated = 0
        with self._thread_lock, process_file_lock(self.lock_path):
            self.sync_index(force=True)
            with closing(open_runtime_sqlite(self.index_path)) as db:
                rows = db.execute(
                    "SELECT doc_id, rel_path FROM docs WHERE project_id=?",
                    (src_id,),
                ).fetchall()
            for row in rows:
                doc_id = str(row["doc_id"])
                existing = self._get_locked(doc_id)
                if existing is None:
                    continue
                old_rel = existing.rel_path.replace("\\", "/").strip("/")
                parts = old_rel.split("/")
                if parts and parts[0] in {src_seg, src_id}:
                    new_rel = "/".join([dst_seg, *parts[1:]])
                else:
                    new_rel = old_rel
                merged_fm = dict(existing.frontmatter)
                merged_fm["project_id"] = dst_id
                merged_fm["revision"] = existing.revision + 1
                merged_fm["updated_at"] = now_iso()
                rendered = render_markdown_document(merged_fm, existing.body)
                target_path = (self.root / new_rel).resolve()
                if not target_path.is_relative_to(self.root):
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target_path, rendered.encode("utf-8"))
                if new_rel != old_rel:
                    old_path = (self.root / old_rel).resolve()
                    if old_path.is_file() and old_path.is_relative_to(self.root):
                        try:
                            old_path.unlink()
                        except OSError:
                            pass
                        self._prune_empty_parents(old_path.parent)
                stat = target_path.stat()
                updated_doc = self._parse_disk_file(
                    new_rel,
                    target_path,
                    int(stat.st_mtime_ns),
                    int(stat.st_size),
                )
                with runtime_sqlite_transaction(self.index_path, foreign_keys=True) as db:
                    self._upsert_doc_in_tx(db, updated_doc)
                migrated += 1
            if migrated:
                self._last_sync_monotonic = time.monotonic()
        return migrated

    def migrate_user(
        self,
        old_user_id: str,
        new_user_id: str,
    ) -> int:
        """Rewrite ``owner_user_id`` and user directory segment for all Markdown docs owned by ``old_user_id``."""

        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return 0
        old_seg = safe_path_segment(old_id, fallback="user")
        new_seg = safe_path_segment(new_id, fallback="user")
        migrated = 0
        with self._thread_lock, process_file_lock(self.lock_path):
            self.sync_index(force=True)
            with closing(open_runtime_sqlite(self.index_path)) as db:
                rows = db.execute(
                    "SELECT doc_id, rel_path FROM docs WHERE owner_user_id=?",
                    (old_id,),
                ).fetchall()
            for row in rows:
                doc_id = str(row["doc_id"])
                existing = self._get_locked(doc_id)
                if existing is None:
                    continue
                old_rel = existing.rel_path.replace("\\", "/").strip("/")
                parts = old_rel.split("/")
                # Replace any directory segment (never the filename) matching old_seg / old_id
                if len(parts) > 1:
                    new_dirs = [
                        new_seg if seg in {old_seg, old_id} else seg
                        for seg in parts[:-1]
                    ]
                    new_rel = "/".join([*new_dirs, parts[-1]])
                else:
                    new_rel = old_rel
                merged_fm = dict(existing.frontmatter)
                merged_fm["owner_user_id"] = new_id
                merged_fm["revision"] = existing.revision + 1
                merged_fm["updated_at"] = now_iso()
                rendered = render_markdown_document(merged_fm, existing.body)
                target_path = (self.root / new_rel).resolve()
                if not target_path.is_relative_to(self.root):
                    continue
                target_path.parent.mkdir(parents=True, exist_ok=True)
                atomic_write_bytes(target_path, rendered.encode("utf-8"))
                if new_rel != old_rel:
                    old_path = (self.root / old_rel).resolve()
                    if old_path.is_file() and old_path.is_relative_to(self.root):
                        try:
                            old_path.unlink()
                        except OSError:
                            pass
                        self._prune_empty_parents(old_path.parent)
                stat = target_path.stat()
                updated_doc = self._parse_disk_file(
                    new_rel,
                    target_path,
                    int(stat.st_mtime_ns),
                    int(stat.st_size),
                )
                with runtime_sqlite_transaction(self.index_path, foreign_keys=True) as db:
                    self._upsert_doc_in_tx(db, updated_doc)
                migrated += 1
            if migrated:
                self._last_sync_monotonic = time.monotonic()
        return migrated

    def _get_locked(self, doc_id: str) -> VaultDocument | None:
        with closing(open_runtime_sqlite(self.index_path)) as db:
            row = db.execute(
                "SELECT rel_path FROM docs WHERE doc_id=?",
                (doc_id,),
            ).fetchone()
        if row is None:
            return None
        rel_path = str(row["rel_path"])
        target = (self.root / rel_path).resolve()
        if not target.is_file() or not target.is_relative_to(self.root):
            return None
        stat = target.stat()
        return self._parse_disk_file(
            rel_path, target, int(stat.st_mtime_ns), int(stat.st_size)
        )

    def get(self, doc_id: str) -> VaultDocument | None:
        clean_id = validate_doc_id(doc_id)
        self.sync_index()
        with self._thread_lock:
            doc = self._get_locked(clean_id)
            if doc is not None:
                return doc
            # Re-sync once in case file was just created externally
            self.sync_index(force=True)
            return self._get_locked(clean_id)

    def list_docs(
        self,
        *,
        filter_fn: Callable[[dict[str, Any]], bool] | None = None,
        include_body: bool = False,
        project_id: str = "",
        include_team_visibility: bool = False,
        owner_user_id: str = "",
        kind: str = "",
        status: str = "",
        exclude_archived: bool = False,
    ) -> list[dict[str, Any]]:
        self.sync_index()
        cols = (
            "doc_id, rel_path, content_sha256, revision, updated_at, meta_json, body_text"
            if include_body
            else "doc_id, rel_path, content_sha256, revision, updated_at, meta_json"
        )
        clauses: list[str] = []
        params: list[Any] = []
        clean_proj = str(project_id or "").strip()
        if clean_proj:
            if include_team_visibility:
                clauses.append("(project_id=? OR visibility='team')")
                params.append(clean_proj)
            else:
                clauses.append("project_id=?")
                params.append(clean_proj)
        clean_owner = str(owner_user_id or "").strip()
        if clean_owner:
            clauses.append("owner_user_id=?")
            params.append(clean_owner)
        clean_kind = str(kind or "").strip().casefold()
        if clean_kind:
            clauses.append("LOWER(kind)=?")
            params.append(clean_kind)
        clean_status = str(status or "").strip().casefold()
        if clean_status:
            clauses.append("LOWER(status)=?")
            params.append(clean_status)
        elif exclude_archived:
            clauses.append("LOWER(status)<>'archived'")
        where_sql = f" WHERE {' AND '.join(clauses)}" if clauses else ""
        with closing(open_runtime_sqlite(self.index_path)) as db:
            rows = db.execute(
                f"SELECT {cols} FROM docs{where_sql} ORDER BY updated_at DESC, doc_id ASC",
                tuple(params),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            meta = json.loads(str(row["meta_json"]))
            item = {
                **meta,
                "id": str(row["doc_id"]),
                "rel_path": str(row["rel_path"]),
                "content_hash": str(row["content_sha256"]),
                "revision": int(row["revision"]),
                "updated_at": str(row["updated_at"]),
            }
            if include_body:
                item["body"] = str(row["body_text"])
            if filter_fn is None or filter_fn(item):
                items.append(item)
        return items

    def search(
        self,
        query: str,
        *,
        filter_fn: Callable[[dict[str, Any]], bool] | None = None,
        limit: int = 8,
        boost_fn: Callable[[dict[str, Any]], float] | None = None,
        include_body: bool = False,
    ) -> list[dict[str, Any]]:
        """ACL-first hybrid search over Markdown documents."""

        self.sync_index()
        cleaned_query = " ".join(str(query or "").split()).strip()
        cap = max(1, min(int(limit or 8), 50))
        query_terms = list(
            dict.fromkeys(
                [
                    *sparse_search_document_terms(cleaned_query),
                    *expand_query_terms(cleaned_query),
                ]
            )
        )[:48]

        with closing(open_runtime_sqlite(self.index_path)) as db:
            if query_terms:
                marks = ",".join("?" for _ in query_terms)
                posting_hits = {
                    str(row["doc_id"]): int(row["hits"])
                    for row in db.execute(
                        f"SELECT doc_id, COUNT(DISTINCT term) AS hits "
                        f"FROM postings WHERE term IN ({marks}) "
                        f"GROUP BY doc_id",
                        query_terms,
                    ).fetchall()
                }
            else:
                posting_hits = {}
            rows = db.execute(
                "SELECT doc_id, rel_path, content_sha256, revision, updated_at, meta_json, body_text "
                "FROM docs ORDER BY updated_at DESC, doc_id ASC"
            ).fetchall()

        authorized: list[dict[str, Any]] = []
        for row in rows:
            meta = json.loads(str(row["meta_json"]))
            doc_id = str(row["doc_id"])
            body_text = str(row["body_text"])
            item: dict[str, Any] = {
                **meta,
                "id": doc_id,
                "rel_path": str(row["rel_path"]),
                "content_hash": str(row["content_sha256"]),
                "revision": int(row["revision"]),
                "updated_at": str(row["updated_at"]),
                "_body_preview": body_text[:1500],
            }
            if include_body:
                item["body"] = body_text
            # ACL filter strictly BEFORE scoring or ranking!
            if filter_fn is not None and not filter_fn(item):
                continue
            lexical_hits = posting_hits.get(doc_id, 0)
            # Build compact searchable text for hybrid semantic scorer
            extra_tags = []
            for k in ("triggers", "tools_used", "skills_used", "touched_patterns", "tags", "intents", "module_terms"):
                vals = item.get(k)
                if isinstance(vals, list):
                    extra_tags.extend(str(v) for v in vals if v)
            item["_search_tags"] = extra_tags
            item["score"] = float(lexical_hits * 10)
            authorized.append(item)

        if not authorized:
            return []

        if not cleaned_query:
            scored = authorized
            for item in scored:
                bonus = float(boost_fn(item)) if boost_fn is not None else 0.0
                item["search_score"] = round(bonus, 4)
            scored.sort(
                key=lambda x: (float(x.get("search_score", 0.0)), str(x.get("updated_at", ""))),
                reverse=True,
            )
        else:
            def _candidate_text(entry: dict[str, Any]) -> str:
                parts = [
                    str(entry.get("title") or ""),
                    str(entry.get("summary") or ""),
                    " ".join(entry.get("_search_tags") or []),
                    str(entry.get("_body_preview") or "")[:600],
                ]
                return " ".join(p for p in parts if p)

            reranked = hybrid_rerank_candidates(
                cleaned_query,
                authorized,
                text_fn=_candidate_text,
                sparse_score_fn=lambda entry: float(entry.get("score", 0.0)),
            )
            scored = []
            for fused_score, semantic_score, item in reranked:
                bonus = float(boost_fn(item)) if boost_fn is not None else 0.0
                lexical_hits = posting_hits.get(item["id"], 0)
                if lexical_hits <= 0 and semantic_score < 0.08:
                    continue
                item["hybrid_score"] = round(float(fused_score), 6)
                item["semantic_score"] = round(float(semantic_score), 6)
                item["search_score"] = round(float(fused_score) + bonus, 6)
                scored.append(item)
            scored.sort(
                key=lambda x: (
                    float(x.get("search_score", 0.0)),
                    str(x.get("updated_at", "")),
                ),
                reverse=True,
            )

        results: list[dict[str, Any]] = []
        for item in scored[:cap]:
            cleaned = {
                k: v
                for k, v in item.items()
                if k not in {"_body_preview", "_search_tags", "resource_id"}
            }
            results.append(cleaned)
        return results

    def reset(self, *, project_id: str | None = None) -> dict[str, Any]:
        """Delete Markdown files in this vault (all or one project) and rebuild index."""

        with self._thread_lock, process_file_lock(self.lock_path):
            removed_files = 0
            if project_id:
                seg = safe_path_segment(project_id)
                target_dir = (self.root / seg).resolve()
                if target_dir.is_dir() and target_dir.is_relative_to(self.root):
                    removed_files = sum(1 for p in target_dir.rglob("*.md") if p.is_file())
                    shutil.rmtree(target_dir, ignore_errors=True)
            else:
                for child in list(self.root.iterdir()):
                    if child.name.startswith(".") or child.name.startswith("_index"):
                        continue
                    if child.is_dir():
                        removed_files += sum(1 for p in child.rglob("*.md") if p.is_file())
                        shutil.rmtree(child, ignore_errors=True)
                    elif child.is_file() and child.suffix.lower() == ".md":
                        removed_files += 1
                        child.unlink(missing_ok=True)
            reindexed = self._reindex_locked()
            return {
                "status": "ok",
                "vault": self.vault_name,
                "project_id": project_id or "",
                "removed_files": removed_files,
                "remaining_docs": reindexed["doc_count"],
            }

    def stats(self) -> dict[str, Any]:
        self.sync_index()
        by_project: dict[str, int] = {}
        total = 0
        with closing(open_runtime_sqlite(self.index_path)) as db:
            for row in db.execute(
                "SELECT project_id, COUNT(*) AS cnt FROM docs GROUP BY project_id"
            ).fetchall():
                pid = str(row["project_id"] or "_team")
                cnt = int(row["cnt"] or 0)
                by_project[pid] = cnt
                total += cnt
        index_bytes = self.index_path.stat().st_size if self.index_path.exists() else 0
        return {
            "vault": self.vault_name,
            "root": str(self.root),
            "doc_count": total,
            "by_project": by_project,
            "index_exists": self.index_path.exists(),
            "index_bytes": int(index_bytes),
        }


__all__ = [
    "MarkdownVault",
    "VAULT_INDEX_VERSION",
    "VaultConflictError",
    "VaultDocument",
    "VaultNotFoundError",
]
