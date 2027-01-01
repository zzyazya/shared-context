from __future__ import annotations

from collections import Counter, defaultdict
from contextlib import closing
from pathlib import Path
import json
import threading
import time
from typing import Any, Callable, Mapping, Sequence
from uuid import uuid4

from ..contracts.conflict_review import (
    CONFLICT_CROWD_MIN_PEERS,
    CONFLICT_CROWD_RATIO,
    CONFLICT_HARD_PURGE_HOURS,
    CONFLICT_MAX_BUNDLE_BYTES,
    CONFLICT_MAX_FILES_PER_REPO,
    CONFLICT_MAX_SUMMARY_CHARS,
    CONFLICT_OFFLINE_RETAIN_HOURS,
    CONFLICT_PAYLOAD_TTL_SECONDS,
    CONFLICT_REVIEW_NOTIFICATION_EVENT,
    CONFLICT_REVIEW_RESULT_EVENT,
    CONFLICT_REVIEW_TTL_DAYS,
    CONFLICT_RESPONSE_MODES,
    canonical_path_key,
    is_always_ignored_path,
    is_excel_config_path,
    normalize_rel_path,
    recommended_exchange_mode,
    repo_key_from_git_origin,
    validate_conflict_review_id,
    validate_presence_files,
)
from ..contracts.governance import AuthenticatedPrincipal, GovernedScopeDirectory
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import now_iso

CONFLICT_PRESENCE_SCHEMA_VERSION = "conflict_presence.v1"

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS conflict_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS presence_slots (
        team_id TEXT NOT NULL,
        endpoint_id TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        project_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        display_name TEXT NOT NULL,
        repo_name TEXT NOT NULL,
        repo_root TEXT NOT NULL DEFAULT '',
        origin_url TEXT NOT NULL DEFAULT '',
        branch TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        total_dirty_count INTEGER NOT NULL,
        truncated INTEGER NOT NULL,
        updated_at_epoch REAL NOT NULL,
        expires_at_epoch REAL NOT NULL,
        PRIMARY KEY (team_id, endpoint_id, repo_key)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS presence_files (
        team_id TEXT NOT NULL,
        endpoint_id TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        path_key TEXT NOT NULL,
        project_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        change_kind TEXT NOT NULL,
        hotness TEXT NOT NULL,
        provenance TEXT NOT NULL,
        mtime_epoch REAL NOT NULL,
        size_bytes INTEGER NOT NULL,
        diff_hash TEXT NOT NULL,
        meta_tag TEXT NOT NULL,
        is_excel INTEGER NOT NULL,
        PRIMARY KEY (team_id, endpoint_id, repo_key, path_key)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_presence_files_lookup
        ON presence_files(team_id, repo_key, path_key)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_presence_slots_expiry
        ON presence_slots(expires_at_epoch)
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_presence_slots_repo
        ON presence_slots(team_id, repo_key, expires_at_epoch)
    """,
    """
    CREATE TABLE IF NOT EXISTS conflict_reviews (
        review_id TEXT PRIMARY KEY,
        team_id TEXT NOT NULL,
        project_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        requester_user_id TEXT NOT NULL,
        requester_display_name TEXT NOT NULL,
        requester_endpoint_id TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        repo_name TEXT NOT NULL,
        branch TEXT NOT NULL,
        head_sha TEXT NOT NULL,
        goal TEXT NOT NULL,
        exchange_mode TEXT NOT NULL,
        status TEXT NOT NULL,
        created_at_epoch REAL NOT NULL,
        updated_at_epoch REAL NOT NULL,
        expires_at_epoch REAL NOT NULL
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conflict_reviews_expiry
        ON conflict_reviews(expires_at_epoch)
    """,
    """
    CREATE TABLE IF NOT EXISTS conflict_review_peers (
        review_id TEXT NOT NULL,
        peer_user_id TEXT NOT NULL,
        peer_display_name TEXT NOT NULL,
        peer_endpoint_id TEXT NOT NULL,
        files_json TEXT NOT NULL,
        recommended_mode TEXT NOT NULL,
        status TEXT NOT NULL,
        response_mode TEXT NOT NULL,
        peer_branch TEXT NOT NULL,
        peer_head_sha TEXT NOT NULL,
        summary_text TEXT NOT NULL,
        note TEXT NOT NULL,
        payload_key TEXT NOT NULL,
        payload_bytes INTEGER NOT NULL,
        payload_expires_at_epoch REAL NOT NULL,
        responded_at_epoch REAL NOT NULL,
        updated_at_epoch REAL NOT NULL,
        PRIMARY KEY (review_id, peer_user_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_conflict_review_peers_pending
        ON conflict_review_peers(peer_user_id, status)
    """,
    """
    CREATE TABLE IF NOT EXISTS suppressed_files (
        team_id TEXT NOT NULL,
        user_id TEXT NOT NULL,
        repo_key TEXT NOT NULL,
        path_key TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        repo_name TEXT NOT NULL,
        repo_root TEXT NOT NULL DEFAULT '',
        suppressed_diff_hash TEXT NOT NULL,
        suppressed_mtime_epoch REAL NOT NULL,
        created_at_epoch REAL NOT NULL,
        expires_at_epoch REAL NOT NULL,
        PRIMARY KEY (team_id, user_id, repo_key, path_key)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_suppressed_files_expiry
        ON suppressed_files(expires_at_epoch)
    """,
)


class CentralConflictPresenceService:
    """Soft-state Git WIP presence registry and multi-peer conflict review relay.

    Anti-bloat guarantees:
    1. Presence is slot-replaced per (team_id, endpoint_id, repo_key) — never append-only.
    2. Empty file sets immediately DELETE the slot.
    3. Offline/silent slots physically DELETE after `hard_purge_hours` (default 72h).
    4. Diff patch payloads live only in an ephemeral in-memory relay (burn-after-read or 15m TTL).
    5. Review records automatically purge after `review_ttl_days` (default 7d).
    """

    def __init__(
        self,
        db_path: Path,
        scopes: GovernedScopeDirectory,
        *,
        online_user_ids_getter: Callable[[], set[str]] | None = None,
        member_profile_getter: Callable[[str, str], Mapping[str, str]] | None = None,
        hard_purge_hours: float = CONFLICT_HARD_PURGE_HOURS,
        offline_retain_hours: float = CONFLICT_OFFLINE_RETAIN_HOURS,
        review_ttl_days: int = CONFLICT_REVIEW_TTL_DAYS,
        payload_ttl_seconds: float = CONFLICT_PAYLOAD_TTL_SECONDS,
        crowd_min_peers: int = CONFLICT_CROWD_MIN_PEERS,
        crowd_ratio: float = CONFLICT_CROWD_RATIO,
    ) -> None:
        self.db_path = Path(db_path)
        self.scopes = scopes
        self.online_user_ids_getter = online_user_ids_getter
        self.member_profile_getter = member_profile_getter
        self.hard_purge_hours = max(0.01, float(hard_purge_hours))
        self.offline_retain_hours = max(0.01, float(offline_retain_hours))
        self.review_ttl_days = max(1, int(review_ttl_days))
        self.payload_ttl_seconds = max(1.0, float(payload_ttl_seconds))
        self.crowd_min_peers = max(2, int(crowd_min_peers))
        self.crowd_ratio = max(0.1, min(1.0, float(crowd_ratio)))
        self._payload_lock = threading.Lock()
        self._payload_buffer: dict[str, dict[str, Any]] = {}
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=_SCHEMA_STATEMENTS,
            meta_table="conflict_meta",
            schema_version=CONFLICT_PRESENCE_SCHEMA_VERSION,
            reset_required_error="conflict_presence_schema_reset_required",
        )
        # Idempotently add additive display columns if upgrading an earlier v1 local file.
        with runtime_sqlite_transaction(self.db_path) as db:
            cols = {
                str(r["name"])
                for r in db.execute("PRAGMA table_info(presence_slots)").fetchall()
            }
            if "repo_root" not in cols:
                db.execute("ALTER TABLE presence_slots ADD COLUMN repo_root TEXT NOT NULL DEFAULT ''")
            if "origin_url" not in cols:
                db.execute("ALTER TABLE presence_slots ADD COLUMN origin_url TEXT NOT NULL DEFAULT ''")
            db.execute(
                """
                CREATE INDEX IF NOT EXISTS idx_presence_slots_repo
                    ON presence_slots(team_id, repo_key, expires_at_epoch)
                """
            )

    def _display_name_for(self, team_id: str, user_id: str, fallback: str = "") -> str:
        if fallback.strip():
            return fallback.strip()[:120]
        if self.member_profile_getter is not None:
            try:
                profile = self.member_profile_getter(team_id, user_id) or {}
                name = str(profile.get("display_name") or "").strip()
                if name:
                    return name[:120]
            except Exception:
                pass
        return ""

    def _online_users(self) -> set[str]:
        if self.online_user_ids_getter is None:
            return set()
        try:
            return {str(u).strip() for u in self.online_user_ids_getter() if str(u).strip()}
        except Exception:
            return set()

    def _resolve_project_scope(
        self,
        principal: AuthenticatedPrincipal,
        workspace_id: str,
    ) -> tuple[str, Any | None]:
        ws_id = str(workspace_id or "").strip()
        if not ws_id:
            return "", None
        try:
            scope = self.scopes.resolve_workspace_project_scope(principal, ws_id)
            return str(scope.subject_id), scope
        except Exception:
            return ws_id, None

    def _scope_allows_user(self, scope: Any | None, team_id: str, user_id: str) -> bool:
        if scope is None:
            return True
        principals = set(getattr(scope, "access_principals", ()) or ())
        owners = set(getattr(scope, "owner_user_ids", ()) or ())
        if not principals and not owners:
            return True
        return (
            user_id in owners
            or f"user:{user_id}" in principals
            or f"team:{team_id}" in principals
        )

    def _purge_expired_in_tx(self, db: Any, now: float) -> dict[str, int]:
        expired_slots = db.execute(
            "SELECT team_id, endpoint_id, repo_key FROM presence_slots WHERE expires_at_epoch <= ?",
            (now,),
        ).fetchall()
        for row in expired_slots:
            db.execute(
                "DELETE FROM presence_files WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                (row["team_id"], row["endpoint_id"], row["repo_key"]),
            )
        cur_slots = db.execute(
            "DELETE FROM presence_slots WHERE expires_at_epoch <= ?",
            (now,),
        )
        expired_reviews = db.execute(
            "SELECT review_id FROM conflict_reviews WHERE expires_at_epoch <= ?",
            (now,),
        ).fetchall()
        for row in expired_reviews:
            db.execute(
                "DELETE FROM conflict_review_peers WHERE review_id=?",
                (row["review_id"],),
            )
        cur_reviews = db.execute(
            "DELETE FROM conflict_reviews WHERE expires_at_epoch <= ?",
            (now,),
        )
        db.execute(
            "DELETE FROM suppressed_files WHERE expires_at_epoch <= ?",
            (now,),
        )
        purged_payloads = self._purge_expired_payloads(now)
        return {
            "purged_slots": max(0, int(cur_slots.rowcount or 0)),
            "purged_reviews": max(0, int(cur_reviews.rowcount or 0)),
            "purged_payloads": purged_payloads,
        }

    def _purge_expired_payloads(self, now: float) -> int:
        with self._payload_lock:
            expired_keys = [
                key
                for key, item in self._payload_buffer.items()
                if float(item.get("expires_at_epoch") or 0.0) <= now
            ]
            for key in expired_keys:
                self._payload_buffer.pop(key, None)
            return len(expired_keys)

    def purge_expired(self, *, now_epoch: float | None = None) -> dict[str, int]:
        now = time.time() if now_epoch is None else float(now_epoch)
        with runtime_sqlite_transaction(self.db_path) as db:
            return self._purge_expired_in_tx(db, now)

    def sync_presence(
        self,
        principal: AuthenticatedPrincipal,
        payload: Mapping[str, Any],
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Atomically replace the WIP dirty-file slot for (endpoint_id, repo_key)."""
        now = time.time() if now_epoch is None else float(now_epoch)
        repo_key = str(payload.get("repo_key") or "").strip()
        if not repo_key or len(repo_key) > 128:
            raise ValueError("conflict_repo_key_required")
        workspace_id = str(payload.get("workspace_id") or "").strip()[:192]
        project_id, _ = self._resolve_project_scope(principal, workspace_id)
        files = validate_presence_files(payload.get("files", []))
        repo_name = str(payload.get("repo_name") or workspace_id or repo_key)[:128]
        repo_root = str(payload.get("repo_root") or "").strip().replace("\\", "/")[:260]
        origin_url = str(payload.get("origin_url") or "").strip()[:260]
        branch = str(payload.get("branch") or "HEAD")[:128]
        head_sha = str(payload.get("head_sha") or "")[:64]
        total_dirty_count = max(len(files), int(payload.get("total_dirty_count") or len(files)))
        truncated = 1 if bool(payload.get("truncated", False)) or total_dirty_count > CONFLICT_MAX_FILES_PER_REPO else 0
        display_name = self._display_name_for(
            principal.team_id,
            principal.user_id,
            str(payload.get("display_name") or ""),
        )
        expires_at = now + self.hard_purge_hours * 3600.0

        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)
            # Respect owner-initiated Web deletions until the file is genuinely edited again locally.
            if files:
                suppressed_rows = {
                    str(r["path_key"]): (str(r["suppressed_diff_hash"] or ""), float(r["suppressed_mtime_epoch"] or 0.0))
                    for r in db.execute(
                        """
                        SELECT path_key, suppressed_diff_hash, suppressed_mtime_epoch
                        FROM suppressed_files
                        WHERE team_id=? AND user_id=? AND repo_key=? AND expires_at_epoch > ?
                        """,
                        (principal.team_id, principal.user_id, repo_key, now),
                    ).fetchall()
                }
                if suppressed_rows:
                    kept_files: list[dict[str, Any]] = []
                    re_edited_keys: list[str] = []
                    for item in files:
                        pk = item["path_key"]
                        sup = suppressed_rows.get(pk)
                        if sup is None:
                            kept_files.append(item)
                            continue
                        sup_hash, sup_mtime = sup
                        cur_hash = str(item.get("diff_hash") or "")
                        cur_mtime = float(item.get("mtime_epoch") or 0.0)
                        hash_changed = bool(cur_hash and sup_hash and cur_hash != sup_hash)
                        mtime_advanced = bool(sup_mtime > 0 and cur_mtime > sup_mtime + 1.0)
                        if hash_changed or mtime_advanced:
                            re_edited_keys.append(pk)
                            kept_files.append(item)
                    if re_edited_keys:
                        db.executemany(
                            "DELETE FROM suppressed_files WHERE team_id=? AND user_id=? AND repo_key=? AND path_key=?",
                            [(principal.team_id, principal.user_id, repo_key, pk) for pk in re_edited_keys],
                        )
                    files = kept_files

            db.execute(
                "DELETE FROM presence_files WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                (principal.team_id, principal.endpoint_id, repo_key),
            )
            if not files:
                # Empty dirty set immediately deletes the slot (zero bloat!).
                db.execute(
                    "DELETE FROM presence_slots WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                    (principal.team_id, principal.endpoint_id, repo_key),
                )
                return {
                    "status": "ok",
                    "action": "cleared",
                    "repo_key": repo_key,
                    "file_count": 0,
                }

            db.execute(
                """
                INSERT OR REPLACE INTO presence_slots(
                    team_id, endpoint_id, repo_key, project_id, workspace_id,
                    user_id, display_name, repo_name, repo_root, origin_url, branch, head_sha,
                    total_dirty_count, truncated, updated_at_epoch, expires_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    principal.team_id,
                    principal.endpoint_id,
                    repo_key,
                    project_id,
                    workspace_id,
                    principal.user_id,
                    display_name,
                    repo_name,
                    repo_root,
                    origin_url,
                    branch,
                    head_sha,
                    total_dirty_count,
                    truncated,
                    now,
                    expires_at,
                ),
            )
            db.executemany(
                """
                INSERT INTO presence_files(
                    team_id, endpoint_id, repo_key, path_key, project_id, workspace_id,
                    user_id, rel_path, change_kind, hotness, provenance,
                    mtime_epoch, size_bytes, diff_hash, meta_tag, is_excel
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                [
                    (
                        principal.team_id,
                        principal.endpoint_id,
                        repo_key,
                        item["path_key"],
                        project_id,
                        workspace_id,
                        principal.user_id,
                        item["rel_path"],
                        item["change_kind"],
                        item["hotness"],
                        item["provenance"],
                        item["mtime_epoch"],
                        item["size_bytes"],
                        item["diff_hash"],
                        item["meta_tag"],
                        1 if item["is_excel"] else 0,
                    )
                    for item in files
                ],
            )
        return {
            "status": "ok",
            "action": "synced",
            "repo_key": repo_key,
            "file_count": len(files),
            "expires_at_epoch": round(expires_at, 3),
        }

    def heartbeat_presence(
        self,
        principal: AuthenticatedPrincipal,
        *,
        repo_keys: Sequence[str] = (),
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Renew lease TTL for existing active slots without re-sending file lists."""
        now = time.time() if now_epoch is None else float(now_epoch)
        expires_at = now + self.hard_purge_hours * 3600.0
        cleaned_keys = [str(k).strip() for k in repo_keys if str(k).strip()]
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)
            if cleaned_keys:
                placeholders = ",".join("?" for _ in cleaned_keys)
                cur = db.execute(
                    f"""
                    UPDATE presence_slots
                    SET updated_at_epoch=?, expires_at_epoch=?
                    WHERE team_id=? AND endpoint_id=? AND repo_key IN ({placeholders})
                    """,
                    (now, expires_at, principal.team_id, principal.endpoint_id, *cleaned_keys),
                )
            else:
                cur = db.execute(
                    """
                    UPDATE presence_slots
                    SET updated_at_epoch=?, expires_at_epoch=?
                    WHERE team_id=? AND endpoint_id=?
                    """,
                    (now, expires_at, principal.team_id, principal.endpoint_id),
                )
        return {
            "status": "ok",
            "renewed_slots": max(0, int(cur.rowcount or 0)),
            "expires_at_epoch": round(expires_at, 3),
        }

    def clear_presence(
        self,
        principal: AuthenticatedPrincipal,
        *,
        repo_key: str = "",
        endpoint_id_override: str = "",
    ) -> dict[str, Any]:
        """Immediately remove presence slots on service stop, workspace disable, or revocation."""
        target_endpoint = endpoint_id_override.strip() or principal.endpoint_id
        clean_repo = str(repo_key or "").strip()
        with runtime_sqlite_transaction(self.db_path) as db:
            if clean_repo:
                db.execute(
                    "DELETE FROM presence_files WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                    (principal.team_id, target_endpoint, clean_repo),
                )
                cur = db.execute(
                    "DELETE FROM presence_slots WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                    (principal.team_id, target_endpoint, clean_repo),
                )
            else:
                db.execute(
                    "DELETE FROM presence_files WHERE team_id=? AND endpoint_id=?",
                    (principal.team_id, target_endpoint),
                )
                cur = db.execute(
                    "DELETE FROM presence_slots WHERE team_id=? AND endpoint_id=?",
                    (principal.team_id, target_endpoint),
                )
        return {"status": "ok", "cleared_slots": max(0, int(cur.rowcount or 0))}

    def check_conflicts(
        self,
        principal: AuthenticatedPrincipal,
        payload: Mapping[str, Any],
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Compute file-level WIP intersections across one or more repos with crowd-noise suppression."""
        now = time.time() if now_epoch is None else float(now_epoch)
        raw_repos = payload.get("repos")
        if not isinstance(raw_repos, list) or not raw_repos:
            raise ValueError("conflict_check_repos_required")
        include_stale = bool(payload.get("include_stale", False))
        online_users = self._online_users()

        # Lazy purge on check so expired entries never pollute answers.
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)

        repo_results: list[dict[str, Any]] = []
        peers_rollup: dict[str, dict[str, Any]] = {}
        suppressed_crowd_files: list[dict[str, Any]] = []

        with closing(open_runtime_sqlite(self.db_path)) as db:
            for raw_repo in raw_repos[:64]:
                if not isinstance(raw_repo, Mapping):
                    continue
                repo_key = str(raw_repo.get("repo_key") or "").strip()
                if not repo_key:
                    continue
                workspace_id = str(raw_repo.get("workspace_id") or "").strip()
                project_id, scope = self._resolve_project_scope(principal, workspace_id)
                if scope is not None and not self._scope_allows_user(
                    scope, principal.team_id, principal.user_id
                ):
                    continue
                target_paths_raw = raw_repo.get("target_files") or []
                target_map: dict[str, str] = {}
                for p in target_paths_raw:
                    norm = normalize_rel_path(str(p or ""))
                    if norm:
                        target_map[canonical_path_key(norm)] = norm
                if not target_map:
                    continue
                requester_branch = str(raw_repo.get("branch") or "")
                repo_name = str(raw_repo.get("repo_name") or workspace_id or repo_key)

                # Count active users in this repo for crowd-ratio circuit breaker.
                active_user_rows = db.execute(
                    """
                    SELECT DISTINCT user_id FROM presence_slots
                    WHERE team_id=? AND repo_key=? AND expires_at_epoch > ?
                    """,
                    (principal.team_id, repo_key, now),
                ).fetchall()
                active_users_in_repo = {str(r["user_id"]) for r in active_user_rows}

                placeholders = ",".join("?" for _ in target_map)
                rows = db.execute(
                    f"""
                    SELECT
                        f.path_key, f.rel_path, f.change_kind, f.hotness, f.provenance,
                        f.mtime_epoch, f.diff_hash, f.meta_tag, f.is_excel,
                        s.user_id, s.display_name, s.endpoint_id, s.branch,
                        s.head_sha, s.project_id, s.workspace_id, s.updated_at_epoch
                    FROM presence_files f
                    JOIN presence_slots s
                      ON s.team_id = f.team_id
                     AND s.endpoint_id = f.endpoint_id
                     AND s.repo_key = f.repo_key
                    WHERE f.team_id=?
                      AND f.repo_key=?
                      AND f.path_key IN ({placeholders})
                      AND s.expires_at_epoch > ?
                      AND s.user_id != ?
                    """,
                    (
                        principal.team_id,
                        repo_key,
                        *target_map.keys(),
                        now,
                        principal.user_id,
                    ),
                ).fetchall()

                by_path: dict[str, list[dict[str, Any]]] = defaultdict(list)
                for row in rows:
                    peer_uid = str(row["user_id"])
                    # ACL guard: if requester's scope restricts members, enforce peer visibility.
                    if scope is not None and not self._scope_allows_user(
                        scope, principal.team_id, peer_uid
                    ):
                        continue
                    hotness = str(row["hotness"] or "warm")
                    if hotness == "stale" and not include_stale:
                        continue
                    slot_age_hours = max(0.0, (now - float(row["updated_at_epoch"] or 0.0)) / 3600.0)
                    is_online = peer_uid in online_users
                    if not is_online and slot_age_hours > self.offline_retain_hours:
                        # Beyond offline retention window: skip from active alerts.
                        continue
                    by_path[str(row["path_key"])].append(
                        {
                            "path_key": str(row["path_key"]),
                            "rel_path": str(row["rel_path"]),
                            "change_kind": str(row["change_kind"]),
                            "hotness": hotness,
                            "provenance": str(row["provenance"]),
                            "mtime_epoch": float(row["mtime_epoch"] or 0.0),
                            "diff_hash": str(row["diff_hash"] or ""),
                            "meta_tag": str(row["meta_tag"] or ""),
                            "is_excel": bool(row["is_excel"]),
                            "user_id": peer_uid,
                            "display_name": self._display_name_for(
                                principal.team_id, peer_uid, str(row["display_name"] or "")
                            ),
                            "endpoint_id": str(row["endpoint_id"]),
                            "branch": str(row["branch"]),
                            "head_sha": str(row["head_sha"]),
                            "same_branch": bool(
                                requester_branch and str(row["branch"]) == requester_branch
                            ),
                            "online": is_online,
                            "offline_retained": not is_online,
                            "updated_at_epoch": float(row["updated_at_epoch"] or 0.0),
                        }
                    )

                matched_files: list[dict[str, Any]] = []
                for path_key, entries in sorted(by_path.items()):
                    # Deduplicate by peer user_id (prefer agent_touched & hottest endpoint).
                    dedup_by_user: dict[str, dict[str, Any]] = {}
                    for entry in entries:
                        uid = entry["user_id"]
                        prev = dedup_by_user.get(uid)
                        if prev is None or (
                            (0 if entry["provenance"] == "agent_touched" else 1),
                            -entry["mtime_epoch"],
                        ) < (
                            (0 if prev["provenance"] == "agent_touched" else 1),
                            -prev["mtime_epoch"],
                        ):
                            dedup_by_user[uid] = entry

                    peer_entries = list(dedup_by_user.values())
                    peer_count = len(peer_entries)
                    repo_user_total = max(1, len(active_users_in_repo))
                    is_crowd = (
                        peer_count >= self.crowd_min_peers
                        or (
                            repo_user_total >= self.crowd_min_peers
                            and (peer_count / repo_user_total) >= self.crowd_ratio
                        )
                    )
                    agent_entries = [e for e in peer_entries if e["provenance"] == "agent_touched"]
                    non_agent_entries = [e for e in peer_entries if e["provenance"] != "agent_touched"]

                    crowd_suppressed_users: list[str] = []
                    effective_entries = peer_entries
                    if is_crowd and len(non_agent_entries) > len(agent_entries):
                        # Crowd-noise circuit breaker: keep agent_touched & minority distinct diff hashes.
                        hash_counts = Counter(
                            e["diff_hash"] for e in non_agent_entries if e["diff_hash"]
                        )
                        dominant_hash = ""
                        if hash_counts:
                            top_hash, top_cnt = hash_counts.most_common(1)[0]
                            if top_cnt >= max(3, int(len(non_agent_entries) * 0.6)):
                                dominant_hash = top_hash
                        kept: list[dict[str, Any]] = list(agent_entries)
                        for entry in non_agent_entries:
                            is_crowd_clone = (
                                (dominant_hash and entry["diff_hash"] == dominant_hash)
                                or (not dominant_hash and not entry["diff_hash"])
                                or entry["rel_path"].casefold().endswith(".meta")
                            )
                            if is_crowd_clone:
                                crowd_suppressed_users.append(entry["user_id"])
                            else:
                                kept.append(entry)
                        if crowd_suppressed_users:
                            suppressed_crowd_files.append(
                                {
                                    "repo_key": repo_key,
                                    "repo_name": repo_name,
                                    "rel_path": target_map[path_key],
                                    "suppressed_peer_count": len(crowd_suppressed_users),
                                    "kept_peer_ids": [e["user_id"] for e in kept],
                                    "reason": "crowd_auto_dirty_suspect",
                                }
                            )
                            effective_entries = kept

                    if not effective_entries:
                        continue

                    rel_path = target_map[path_key]
                    is_excel = is_excel_config_path(rel_path)
                    severity = "high" if (
                        is_excel
                        or any(
                            e["hotness"] == "hot" and (e["same_branch"] or e["provenance"] == "agent_touched")
                            for e in effective_entries
                        )
                    ) else "medium"
                    matched_files.append(
                        {
                            "rel_path": rel_path,
                            "is_excel": is_excel,
                            "severity": severity,
                            "involved_peer_count": len(effective_entries),
                            "crowd_suppressed_count": len(crowd_suppressed_users),
                            "peers": effective_entries,
                        }
                    )
                    for entry in effective_entries:
                        uid = entry["user_id"]
                        bucket = peers_rollup.setdefault(
                            uid,
                            {
                                "user_id": uid,
                                "display_name": entry["display_name"],
                                "online": entry["online"],
                                "offline_retained": entry["offline_retained"],
                                "repos": defaultdict(list),
                                "files": [],
                                "has_excel": False,
                                "has_hot": False,
                                "branches": set(),
                            },
                        )
                        bucket["online"] = bucket["online"] or entry["online"]
                        bucket["offline_retained"] = not bucket["online"]
                        bucket["repos"][repo_key].append(rel_path)
                        bucket["files"].append(
                            {
                                "repo_key": repo_key,
                                "repo_name": repo_name,
                                "rel_path": rel_path,
                                "hotness": entry["hotness"],
                                "provenance": entry["provenance"],
                                "branch": entry["branch"],
                                "same_branch": entry["same_branch"],
                                "is_excel": is_excel,
                                "meta_tag": entry["meta_tag"],
                            }
                        )
                        if is_excel:
                            bucket["has_excel"] = True
                        if entry["hotness"] == "hot":
                            bucket["has_hot"] = True
                        if entry["branch"]:
                            bucket["branches"].add(entry["branch"])

                if matched_files:
                    repo_results.append(
                        {
                            "repo_key": repo_key,
                            "repo_name": repo_name,
                            "workspace_id": workspace_id,
                            "project_id": project_id,
                            "branch": requester_branch,
                            "matched_file_count": len(matched_files),
                            "files": matched_files,
                        }
                    )

        peers_summary: list[dict[str, Any]] = []
        for uid, bucket in sorted(
            peers_rollup.items(),
            key=lambda kv: (
                0 if kv[1]["online"] else 1,
                0 if kv[1]["has_excel"] or kv[1]["has_hot"] else 1,
                -len(kv[1]["files"]),
                kv[0],
            ),
        ):
            all_rel = [item["rel_path"] for item in bucket["files"]]
            peers_summary.append(
                {
                    "user_id": uid,
                    "display_name": bucket["display_name"],
                    "online": bucket["online"],
                    "offline_retained": bucket["offline_retained"],
                    "file_count": len(bucket["files"]),
                    "has_excel": bucket["has_excel"],
                    "has_hot": bucket["has_hot"],
                    "branches": sorted(bucket["branches"]),
                    "recommended_mode": recommended_exchange_mode(all_rel, "auto"),
                    "repos": {rk: sorted(set(ps)) for rk, ps in bucket["repos"].items()},
                    "files": bucket["files"],
                }
            )

        return {
            "status": "ok",
            "has_conflicts": bool(peers_summary),
            "peer_count": len(peers_summary),
            "online_peer_count": sum(1 for p in peers_summary if p["online"]),
            "repos": repo_results,
            "peers": peers_summary,
            "suppressed_crowd_files": suppressed_crowd_files,
            "checked_at": now_iso(),
        }

    def create_review(
        self,
        principal: AuthenticatedPrincipal,
        payload: Mapping[str, Any],
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Create a multi-peer conflict pre-review session and return peer notifications to dispatch."""
        now = time.time() if now_epoch is None else float(now_epoch)
        repo_key = str(payload.get("repo_key") or "").strip()
        if not repo_key:
            raise ValueError("conflict_repo_key_required")
        workspace_id = str(payload.get("workspace_id") or "").strip()[:192]
        project_id, scope = self._resolve_project_scope(principal, workspace_id)
        repo_name = str(payload.get("repo_name") or workspace_id or repo_key)[:128]
        branch = str(payload.get("branch") or "HEAD")[:128]
        head_sha = str(payload.get("head_sha") or "")[:64]
        goal = str(payload.get("goal") or "").strip()[:600]
        exchange_mode = str(payload.get("exchange_mode") or "auto").strip().casefold()
        if exchange_mode not in {"auto", "patch", "ask_ai"}:
            exchange_mode = "auto"

        raw_peer_requests = payload.get("peers")
        if not isinstance(raw_peer_requests, list) or not raw_peer_requests:
            raise ValueError("conflict_review_peers_required")

        online_users = self._online_users()
        requester_name = self._display_name_for(
            principal.team_id,
            principal.user_id,
            str(payload.get("requester_display_name") or ""),
        )
        review_id = f"crev_{uuid4().hex[:16]}"
        expires_at = now + self.review_ttl_days * 86400.0

        peer_rows: list[dict[str, Any]] = []
        seen_peers: set[str] = set()
        for item in raw_peer_requests[:32]:
            if not isinstance(item, Mapping):
                continue
            peer_uid = str(item.get("user_id") or "").strip()
            if not peer_uid or peer_uid == principal.user_id or peer_uid in seen_peers:
                continue
            if scope is not None and not self._scope_allows_user(
                scope, principal.team_id, peer_uid
            ):
                continue
            seen_peers.add(peer_uid)
            files = []
            for raw_f in item.get("files") or []:
                norm = normalize_rel_path(str(raw_f or ""))
                if norm and norm not in files:
                    files.append(norm)
            if not files:
                continue
            rec_mode = recommended_exchange_mode(files, exchange_mode)
            is_online = peer_uid in online_users
            peer_rows.append(
                {
                    "peer_user_id": peer_uid,
                    "peer_display_name": self._display_name_for(
                        principal.team_id,
                        peer_uid,
                        str(item.get("display_name") or ""),
                    ),
                    "peer_endpoint_id": str(item.get("endpoint_id") or ""),
                    "files": files[:CONFLICT_MAX_FILES_PER_REPO],
                    "recommended_mode": rec_mode,
                    "status": "pending" if is_online else "offline_unverified",
                    "online": is_online,
                }
            )

        if not peer_rows:
            return {
                "status": "no_eligible_peers",
                "reason": "no_valid_peer_targets",
            }

        has_pending = any(row["status"] == "pending" for row in peer_rows)
        agg_status = "pending" if has_pending else "completed"

        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)
            db.execute(
                """
                INSERT INTO conflict_reviews(
                    review_id, team_id, project_id, workspace_id,
                    requester_user_id, requester_display_name, requester_endpoint_id,
                    repo_key, repo_name, branch, head_sha, goal, exchange_mode,
                    status, created_at_epoch, updated_at_epoch, expires_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    review_id,
                    principal.team_id,
                    project_id,
                    workspace_id,
                    principal.user_id,
                    requester_name,
                    principal.endpoint_id,
                    repo_key,
                    repo_name,
                    branch,
                    head_sha,
                    goal,
                    exchange_mode,
                    agg_status,
                    now,
                    now,
                    expires_at,
                ),
            )
            db.executemany(
                """
                INSERT INTO conflict_review_peers(
                    review_id, peer_user_id, peer_display_name, peer_endpoint_id,
                    files_json, recommended_mode, status, response_mode,
                    peer_branch, peer_head_sha, summary_text, note,
                    payload_key, payload_bytes, payload_expires_at_epoch,
                    responded_at_epoch, updated_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, '', '', '', '', '', '', 0, 0.0, 0.0, ?)
                """,
                [
                    (
                        review_id,
                        row["peer_user_id"],
                        row["peer_display_name"],
                        row["peer_endpoint_id"],
                        json.dumps(row["files"], ensure_ascii=False),
                        row["recommended_mode"],
                        row["status"],
                        now,
                    )
                    for row in peer_rows
                ],
            )

        total_involved = len(peer_rows) + 1  # peers + requester
        notify_peers: list[tuple[str, dict[str, Any]]] = []
        for row in peer_rows:
            if row["status"] != "pending":
                continue
            has_excel = any(is_excel_config_path(p) for p in row["files"])
            notify_peers.append(
                (
                    row["peer_user_id"],
                    {
                        "event_type": CONFLICT_REVIEW_NOTIFICATION_EVENT,
                        "review_id": review_id,
                        "repo_key": repo_key,
                        "repo_name": repo_name,
                        "workspace_id": workspace_id,
                        "requester_user_id": principal.user_id,
                        "requester_display_name": requester_name,
                        "requester_branch": branch,
                        "goal": goal,
                        "files": row["files"],
                        "file_count": len(row["files"]),
                        "has_excel": has_excel,
                        "recommended_mode": row["recommended_mode"],
                        "involved_total_users": total_involved,
                        "created_at": now_iso(),
                    },
                )
            )

        return {
            "status": "ok",
            "review_id": review_id,
            "review_status": agg_status,
            "repo_key": repo_key,
            "repo_name": repo_name,
            "peer_count": len(peer_rows),
            "pending_peer_count": sum(1 for r in peer_rows if r["status"] == "pending"),
            "offline_peer_count": sum(1 for r in peer_rows if r["status"] == "offline_unverified"),
            "peers": peer_rows,
            "notify_peers": notify_peers,
        }

    def list_pending_reviews_for_peer(
        self,
        principal: AuthenticatedPrincipal,
        *,
        limit: int = 20,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Fallback inbox poller for pending conflict review requests addressed to principal."""
        now = time.time() if now_epoch is None else float(now_epoch)
        capped = max(1, min(50, int(limit or 20)))
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """
                SELECT
                    r.review_id, r.repo_key, r.repo_name, r.workspace_id,
                    r.requester_user_id, r.requester_display_name, r.branch,
                    r.goal, r.created_at_epoch,
                    p.files_json, p.recommended_mode, p.status,
                    (SELECT COUNT(*) FROM conflict_review_peers p2 WHERE p2.review_id = r.review_id) AS peer_total
                FROM conflict_review_peers p
                JOIN conflict_reviews r ON r.review_id = p.review_id
                WHERE r.team_id = ?
                  AND p.peer_user_id = ?
                  AND p.status = 'pending'
                  AND r.expires_at_epoch > ?
                ORDER BY r.created_at_epoch DESC
                LIMIT ?
                """,
                (principal.team_id, principal.user_id, now, capped),
            ).fetchall()

        items: list[dict[str, Any]] = []
        for row in rows:
            files = json.loads(str(row["files_json"] or "[]"))
            items.append(
                {
                    "event_type": CONFLICT_REVIEW_NOTIFICATION_EVENT,
                    "review_id": str(row["review_id"]),
                    "repo_key": str(row["repo_key"]),
                    "repo_name": str(row["repo_name"]),
                    "workspace_id": str(row["workspace_id"]),
                    "requester_user_id": str(row["requester_user_id"]),
                    "requester_display_name": str(row["requester_display_name"]),
                    "requester_branch": str(row["branch"]),
                    "goal": str(row["goal"]),
                    "files": files,
                    "file_count": len(files),
                    "has_excel": any(is_excel_config_path(p) for p in files),
                    "recommended_mode": str(row["recommended_mode"]),
                    "involved_total_users": int(row["peer_total"] or 1) + 1,
                    "created_at_epoch": float(row["created_at_epoch"] or 0.0),
                }
            )
        return {"status": "ok", "items": items, "count": len(items)}

    def respond_review(
        self,
        principal: AuthenticatedPrincipal,
        payload: Mapping[str, Any],
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Record a peer's bundled response (patch / ai_summary / declined) with ephemeral patch relay."""
        now = time.time() if now_epoch is None else float(now_epoch)
        review_id = validate_conflict_review_id(str(payload.get("review_id") or ""))
        response_mode = str(payload.get("response_mode") or "").strip().casefold()
        if response_mode not in CONFLICT_RESPONSE_MODES:
            raise ValueError(f"conflict_response_mode_invalid:{response_mode}")

        peer_branch = str(payload.get("branch") or "")[:128]
        peer_head_sha = str(payload.get("head_sha") or "")[:64]
        summary_text = str(payload.get("summary_text") or "").strip()[:CONFLICT_MAX_SUMMARY_CHARS]
        note = str(payload.get("note") or "").strip()[:600]
        patch_text = str(payload.get("patch_text") or "")
        excel_diff_text = str(payload.get("excel_diff_text") or "")
        files_included = [
            normalize_rel_path(str(p))
            for p in (payload.get("files_included") or [])
            if normalize_rel_path(str(p))
        ]
        files_skipped = payload.get("files_skipped") if isinstance(payload.get("files_skipped"), list) else []
        truncated = bool(payload.get("truncated", False))

        ephemeral_text = excel_diff_text if response_mode == "excel_diff" else patch_text
        patch_bytes = len(ephemeral_text.encode("utf-8")) if ephemeral_text else 0
        if patch_bytes > CONFLICT_MAX_BUNDLE_BYTES:
            raise ValueError("conflict_patch_bundle_too_large")

        peer_status = "declined" if response_mode == "declined" else "responded"
        payload_key = ""
        payload_expires_at = 0.0

        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)
            review_row = db.execute(
                """
                SELECT review_id, team_id, requester_user_id, repo_key, repo_name, workspace_id, goal
                FROM conflict_reviews
                WHERE review_id=? AND team_id=? AND expires_at_epoch > ?
                """,
                (review_id, principal.team_id, now),
            ).fetchone()
            if review_row is None:
                return {"status": "not_found", "reason": "conflict_review_not_found"}

            peer_row = db.execute(
                """
                SELECT peer_user_id, peer_display_name, files_json
                FROM conflict_review_peers
                WHERE review_id=? AND peer_user_id=?
                """,
                (review_id, principal.user_id),
            ).fetchone()
            if peer_row is None:
                return {"status": "forbidden", "reason": "not_a_peer_in_conflict_review"}

            if response_mode in {"patch", "excel_diff"} and ephemeral_text:
                payload_key = f"{review_id}:{principal.user_id}"
                payload_expires_at = now + self.payload_ttl_seconds
                with self._payload_lock:
                    self._payload_buffer[payload_key] = {
                        "payload_kind": response_mode,
                        "patch_text": patch_text if response_mode == "patch" else "",
                        "excel_diff_text": excel_diff_text if response_mode == "excel_diff" else "",
                        "files_included": files_included,
                        "files_skipped": files_skipped[:50],
                        "truncated": truncated,
                        "created_at_epoch": now,
                        "expires_at_epoch": payload_expires_at,
                    }

            db.execute(
                """
                UPDATE conflict_review_peers
                SET status=?, response_mode=?, peer_endpoint_id=?, peer_branch=?, peer_head_sha=?,
                    summary_text=?, note=?, payload_key=?, payload_bytes=?, payload_expires_at_epoch=?,
                    responded_at_epoch=?, updated_at_epoch=?
                WHERE review_id=? AND peer_user_id=?
                """,
                (
                    peer_status,
                    response_mode,
                    principal.endpoint_id,
                    peer_branch,
                    peer_head_sha,
                    summary_text,
                    note,
                    payload_key,
                    patch_bytes,
                    payload_expires_at,
                    now,
                    now,
                    review_id,
                    principal.user_id,
                ),
            )

            remaining = db.execute(
                "SELECT COUNT(*) AS cnt FROM conflict_review_peers WHERE review_id=? AND status='pending'",
                (review_id,),
            ).fetchone()
            pending_left = int(remaining["cnt"] or 0) if remaining else 0
            agg_status = "completed" if pending_left == 0 else "partial"
            db.execute(
                "UPDATE conflict_reviews SET status=?, updated_at_epoch=? WHERE review_id=?",
                (agg_status, now, review_id),
            )
            requester_uid = str(review_row["requester_user_id"])
            repo_key = str(review_row["repo_key"])
            repo_name = str(review_row["repo_name"])
            workspace_id = str(review_row["workspace_id"])
            peer_display = self._display_name_for(
                principal.team_id,
                principal.user_id,
                str(peer_row["peer_display_name"] or ""),
            )

        notify_requester = (
            requester_uid,
            {
                "event_type": CONFLICT_REVIEW_RESULT_EVENT,
                "review_id": review_id,
                "repo_key": repo_key,
                "repo_name": repo_name,
                "workspace_id": workspace_id,
                "peer_user_id": principal.user_id,
                "peer_display_name": peer_display,
                "peer_status": peer_status,
                "response_mode": response_mode,
                "review_status": agg_status,
                "pending_left": pending_left,
                "note": note[:240],
                "summary_preview": summary_text[:280],
                "created_at": now_iso(),
            },
        )
        return {
            "status": "ok",
            "review_id": review_id,
            "peer_status": peer_status,
            "response_mode": response_mode,
            "review_status": agg_status,
            "pending_left": pending_left,
            "notify_requester": notify_requester,
        }

    def get_review_status(
        self,
        principal: AuthenticatedPrincipal,
        review_id: str,
        *,
        consume_payloads: bool = True,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Read multi-peer review progress; burn-after-read ephemeral patch payloads for requester."""
        now = time.time() if now_epoch is None else float(now_epoch)
        clean_id = validate_conflict_review_id(review_id)
        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)

        with closing(open_runtime_sqlite(self.db_path)) as db:
            review_row = db.execute(
                """
                SELECT * FROM conflict_reviews
                WHERE review_id=? AND team_id=? AND expires_at_epoch > ?
                """,
                (clean_id, principal.team_id, now),
            ).fetchone()
            if review_row is None:
                return {"status": "not_found", "reason": "conflict_review_not_found"}

            is_requester = str(review_row["requester_user_id"]) == principal.user_id
            peer_rows = db.execute(
                """
                SELECT * FROM conflict_review_peers
                WHERE review_id=?
                ORDER BY peer_user_id ASC
                """,
                (clean_id,),
            ).fetchall()

            is_peer = any(str(r["peer_user_id"]) == principal.user_id for r in peer_rows)
            if not is_requester and not is_peer:
                return {"status": "forbidden", "reason": "conflict_review_access_denied"}

        peers_out: list[dict[str, Any]] = []
        for row in peer_rows:
            peer_uid = str(row["peer_user_id"])
            if not is_requester and peer_uid != principal.user_id:
                continue
            files = json.loads(str(row["files_json"] or "[]"))
            item: dict[str, Any] = {
                "user_id": peer_uid,
                "display_name": str(row["peer_display_name"] or ""),
                "files": files,
                "recommended_mode": str(row["recommended_mode"]),
                "status": str(row["status"]),
                "response_mode": str(row["response_mode"]),
                "branch": str(row["peer_branch"]),
                "head_sha": str(row["peer_head_sha"]),
                "summary_text": str(row["summary_text"]),
                "note": str(row["note"]),
                "responded_at_epoch": float(row["responded_at_epoch"] or 0.0),
            }
            payload_key = str(row["payload_key"] or "")
            if is_requester and payload_key:
                with self._payload_lock:
                    if consume_payloads:
                        blob = self._payload_buffer.pop(payload_key, None)
                    else:
                        blob = self._payload_buffer.get(payload_key)
                if blob and float(blob.get("expires_at_epoch") or 0.0) > now:
                    if str(blob.get("payload_kind") or item["response_mode"]) == "excel_diff":
                        item["excel_diff_text"] = str(blob.get("excel_diff_text") or "")
                    else:
                        item["patch_text"] = str(blob.get("patch_text") or "")
                    item["files_included"] = list(blob.get("files_included") or [])
                    item["files_skipped"] = list(blob.get("files_skipped") or [])
                    item["truncated"] = bool(blob.get("truncated", False))
                    item["payload_consumed"] = bool(consume_payloads)
                else:
                    item["payload_expired_or_consumed"] = True
            peers_out.append(item)

        return {
            "status": "ok",
            "review_id": clean_id,
            "review_status": str(review_row["status"]),
            "repo_key": str(review_row["repo_key"]),
            "repo_name": str(review_row["repo_name"]),
            "workspace_id": str(review_row["workspace_id"]),
            "requester_user_id": str(review_row["requester_user_id"]),
            "requester_display_name": str(review_row["requester_display_name"]),
            "branch": str(review_row["branch"]),
            "head_sha": str(review_row["head_sha"]),
            "goal": str(review_row["goal"]),
            "exchange_mode": str(review_row["exchange_mode"]),
            "created_at_epoch": float(review_row["created_at_epoch"] or 0.0),
            "updated_at_epoch": float(review_row["updated_at_epoch"] or 0.0),
            "peers": peers_out,
        }

    def stats(self, *, now_epoch: float | None = None) -> dict[str, int]:
        """Return lightweight diagnostic counts for monitoring anti-bloat invariants."""
        now = time.time() if now_epoch is None else float(now_epoch)
        self._purge_expired_payloads(now)
        with closing(open_runtime_sqlite(self.db_path)) as db:
            slots = int(db.execute("SELECT COUNT(*) FROM presence_slots").fetchone()[0])
            files = int(db.execute("SELECT COUNT(*) FROM presence_files").fetchone()[0])
            reviews = int(db.execute("SELECT COUNT(*) FROM conflict_reviews").fetchone()[0])
            suppressed = int(db.execute("SELECT COUNT(*) FROM suppressed_files").fetchone()[0])
        with self._payload_lock:
            payloads = len(self._payload_buffer)
        return {
            "presence_slots": slots,
            "presence_files": files,
            "conflict_reviews": reviews,
            "ephemeral_payloads": payloads,
            "suppressed_files": suppressed,
        }

    # --- Web Workspace: Project changed-files view (grouped by Git root) & owner-only mutations ---

    def list_project_changed_files(
        self,
        principal: AuthenticatedPrincipal,
        *,
        project_id: str = "",
        workspace_ids: Sequence[str] = (),
        authorized_project_ids: Sequence[str] = (),
        user_id_filter: str = "",
        repo_key_filter: str = "",
        include_stale: bool = True,
        summary_only: bool = False,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Return changed files visible under an authorized project, grouped by Git repo/root."""
        now = time.time() if now_epoch is None else float(now_epoch)
        clean_pid = str(project_id or "").strip()
        ws_set = {str(w).strip() for w in workspace_ids if str(w).strip()}
        if clean_pid:
            ws_set.add(clean_pid)
        auth_projects = {str(p).strip() for p in authorized_project_ids if str(p).strip()}
        if clean_pid:
            auth_projects.add(clean_pid)
        clean_user = str(user_id_filter or "").strip()
        clean_repo = str(repo_key_filter or "").strip()
        online_users = self._online_users()

        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)

        with closing(open_runtime_sqlite(self.db_path)) as db:
            slot_rows = db.execute(
                """
                SELECT
                    f.path_key, f.rel_path, f.change_kind, f.hotness, f.provenance,
                    f.mtime_epoch, f.size_bytes, f.diff_hash, f.meta_tag, f.is_excel,
                    s.endpoint_id, s.repo_key, s.repo_name, s.repo_root, s.origin_url,
                    s.project_id, s.workspace_id, s.user_id, s.display_name,
                    s.branch, s.head_sha, s.updated_at_epoch
                FROM presence_files f
                JOIN presence_slots s
                  ON s.team_id = f.team_id
                 AND s.endpoint_id = f.endpoint_id
                 AND s.repo_key = f.repo_key
                WHERE f.team_id = ?
                  AND s.expires_at_epoch > ?
                ORDER BY s.repo_name ASC, f.rel_path ASC, f.mtime_epoch DESC
                """,
                (principal.team_id, now),
            ).fetchall()

            suppressed_rows = db.execute(
                """
                SELECT repo_key, repo_name, repo_root, path_key, rel_path, created_at_epoch
                FROM suppressed_files
                WHERE team_id = ? AND user_id = ? AND expires_at_epoch > ?
                ORDER BY created_at_epoch DESC
                """,
                (principal.team_id, principal.user_id, now),
            ).fetchall()

        # Filter rows strictly to the requested authorized project/workspaces.
        scoped_rows: list[dict[str, Any]] = []
        for r in slot_rows:
            r_pid = str(r["project_id"] or "").strip()
            r_ws = str(r["workspace_id"] or "").strip()
            if clean_pid:
                matches_project = (
                    (r_pid and r_pid == clean_pid)
                    or (r_ws and r_ws in ws_set)
                    or (r_pid and r_pid in ws_set)
                )
                if not matches_project:
                    continue
            elif auth_projects and r_pid and r_pid not in auth_projects:
                continue
            if not include_stale and str(r["hotness"] or "") == "stale":
                continue
            uid = str(r["user_id"])
            is_online = uid in online_users
            slot_age_h = max(0.0, (now - float(r["updated_at_epoch"] or 0.0)) / 3600.0)
            if not is_online and uid != principal.user_id and slot_age_h > self.offline_retain_hours:
                continue
            scoped_rows.append(
                {
                    "path_key": str(r["path_key"]),
                    "rel_path": str(r["rel_path"]),
                    "change_kind": str(r["change_kind"] or "M"),
                    "hotness": str(r["hotness"] or "warm"),
                    "provenance": str(r["provenance"] or "substantive_local"),
                    "mtime_epoch": float(r["mtime_epoch"] or 0.0),
                    "size_bytes": int(r["size_bytes"] or 0),
                    "diff_hash": str(r["diff_hash"] or ""),
                    "meta_tag": str(r["meta_tag"] or ""),
                    "is_excel": bool(r["is_excel"]),
                    "endpoint_id": str(r["endpoint_id"]),
                    "repo_key": str(r["repo_key"]),
                    "repo_name": str(r["repo_name"] or r["workspace_id"] or r["repo_key"]),
                    "repo_root": str(r["repo_root"] or ""),
                    "origin_url": str(r["origin_url"] or ""),
                    "project_id": r_pid,
                    "workspace_id": r_ws,
                    "user_id": uid,
                    "display_name": self._display_name_for(
                        principal.team_id, uid, str(r["display_name"] or "")
                    ),
                    "online": is_online,
                    "branch": str(r["branch"] or "HEAD"),
                    "head_sha": str(r["head_sha"] or ""),
                    "is_owner": uid == principal.user_id,
                    "updated_at_epoch": float(r["updated_at_epoch"] or 0.0),
                }
            )

        # Deduplicate same (repo_key, user_id, path_key) across multiple endpoints of one user.
        deduped_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        for item in scoped_rows:
            k = (item["repo_key"], item["user_id"], item["path_key"])
            prev = deduped_map.get(k)
            if prev is None or (
                (0 if item["provenance"] in {"agent_touched", "manual_web"} else 1),
                -item["mtime_epoch"],
            ) < (
                (0 if prev["provenance"] in {"agent_touched", "manual_web"} else 1),
                -prev["mtime_epoch"],
            ):
                deduped_map[k] = item
        deduped = list(deduped_map.values())

        # Group by repo & file across ALL project users to detect crowd auto-generated noise
        # (e.g. multiple teammates having the exact same Unity reimport / auto-dirty file).
        repo_users_all: dict[str, set[str]] = defaultdict(set)
        user_non_meta_paths: dict[tuple[str, str], set[str]] = defaultdict(set)
        entries_by_file: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
        for item in deduped:
            rk = item["repo_key"]
            uid = item["user_id"]
            repo_users_all[rk].add(uid)
            if not item["rel_path"].casefold().endswith(".meta"):
                user_non_meta_paths[(rk, uid)].add(item["path_key"])
            entries_by_file[(rk, item["path_key"])].append(item)

        crowd_noise_keys: set[tuple[str, str, str]] = set()
        for (rk, pk), file_entries in entries_by_file.items():
            peer_count = len(file_entries)
            repo_user_total = max(1, len(repo_users_all[rk]))
            is_crowd = (
                peer_count >= self.crowd_min_peers
                or (
                    repo_user_total >= self.crowd_min_peers
                    and (peer_count / repo_user_total) >= self.crowd_ratio
                )
            )
            protected = [e for e in file_entries if e["provenance"] in {"agent_touched", "manual_web"}]
            local_only = [e for e in file_entries if e["provenance"] not in {"agent_touched", "manual_web"}]
            if is_crowd and len(local_only) > len(protected):
                hash_counts = Counter(e["diff_hash"] for e in local_only if e["diff_hash"])
                dominant_hash = ""
                if hash_counts:
                    top_hash, top_cnt = hash_counts.most_common(1)[0]
                    if top_cnt >= max(3, int(len(local_only) * 0.6)):
                        dominant_hash = top_hash
                for entry in local_only:
                    if (
                        (dominant_hash and entry["diff_hash"] == dominant_hash)
                        or (not dominant_hash and not entry["diff_hash"])
                        or entry["rel_path"].casefold().endswith(".meta")
                    ):
                        crowd_noise_keys.add((rk, pk, entry["user_id"]))

        for item in deduped:
            rk = item["repo_key"]
            pk = item["path_key"]
            uid = item["user_id"]
            is_noise = False
            noise_reason = ""
            if item["provenance"] not in {"agent_touched", "manual_web"}:
                if (rk, pk, uid) in crowd_noise_keys:
                    is_noise = True
                    noise_reason = "crowd_auto_dirty"
                elif item["rel_path"].casefold().endswith(".meta"):
                    comp_key = canonical_path_key(item["rel_path"][:-5])
                    folder_prefix = f"{comp_key}/" if comp_key else ""
                    user_non_meta = user_non_meta_paths[(rk, uid)]
                    has_companion = comp_key in user_non_meta or (
                        bool(folder_prefix) and any(p.startswith(folder_prefix) for p in user_non_meta)
                    )
                    if not has_companion:
                        if item["meta_tag"] == "meta:guid":
                            is_noise = True
                            noise_reason = "meta_guid_only"
                        elif not item["meta_tag"] and item["change_kind"] == "A":
                            is_noise = True
                            noise_reason = "meta_empty_folder"
            item["auto_noise_suspect"] = is_noise
            item["auto_noise_reason"] = noise_reason

        # Compute real overlap users per (repo_key, path_key) excluding crowd/auto-generated noise.
        owners_by_file: dict[tuple[str, str], list[dict[str, str]]] = defaultdict(list)
        for item in deduped:
            if item["auto_noise_suspect"]:
                continue
            owners_by_file[(item["repo_key"], item["path_key"])].append(
                {"user_id": item["user_id"], "display_name": item["display_name"] or item["user_id"]}
            )

        # Build member rollup across the project (unfiltered by user so filter strip always shows everyone).
        users_map: dict[str, dict[str, Any]] = {}
        for item in deduped:
            uid = item["user_id"]
            u = users_map.setdefault(
                uid,
                {
                    "user_id": uid,
                    "display_name": item["display_name"] or uid,
                    "online": item["online"],
                    "is_self": item["is_owner"],
                    "file_count": 0,
                    "substantive_file_count": 0,
                    "auto_noise_file_count": 0,
                    "repos": set(),
                },
            )
            u["file_count"] += 1
            if item["auto_noise_suspect"]:
                u["auto_noise_file_count"] += 1
            else:
                u["substantive_file_count"] += 1
            u["repos"].add(item["repo_key"])

        users_list = sorted(
            [
                {
                    "user_id": u["user_id"],
                    "display_name": u["display_name"],
                    "online": u["online"],
                    "is_self": u["is_self"],
                    "file_count": u["file_count"],
                    "substantive_file_count": u["substantive_file_count"],
                    "auto_noise_file_count": u["auto_noise_file_count"],
                    "repo_count": len(u["repos"]),
                }
                for u in users_map.values()
            ],
            key=lambda x: (0 if x["is_self"] else 1, -x["substantive_file_count"], -x["file_count"], x["user_id"]),
        )

        # Group filtered entries by Git repo / root directory.
        repos_map: dict[str, dict[str, Any]] = {}
        my_file_count = 0
        my_substantive_count = 0
        total_auto_noise = 0
        total_substantive = 0
        total_overlap_paths: set[tuple[str, str]] = set()
        for item in deduped:
            rk = item["repo_key"]
            if clean_repo and rk != clean_repo:
                continue
            if clean_user and item["user_id"] != clean_user:
                continue
            is_noise = bool(item["auto_noise_suspect"])
            if is_noise:
                others_on_file: list[dict[str, str]] = []
                overlap_count = 0
                total_auto_noise += 1
            else:
                peers_on_file = owners_by_file[(rk, item["path_key"])]
                others_on_file = [p for p in peers_on_file if p["user_id"] != item["user_id"]]
                overlap_count = len(peers_on_file) if len(peers_on_file) > 1 else 0
                if overlap_count > 1:
                    total_overlap_paths.add((rk, item["path_key"]))
                total_substantive += 1
            if item["is_owner"]:
                my_file_count += 1
                if not is_noise:
                    my_substantive_count += 1

            grp = repos_map.setdefault(
                rk,
                {
                    "repo_key": rk,
                    "repo_name": item["repo_name"],
                    "origin_url": item["origin_url"],
                    "repo_roots": set(),
                    "branches": set(),
                    "users": set(),
                    "overlap_paths": set(),
                    "has_own_files": False,
                    "auto_noise_count": 0,
                    "substantive_count": 0,
                    "files": [],
                },
            )
            if item["repo_root"]:
                grp["repo_roots"].add(item["repo_root"])
            if item["origin_url"] and not grp["origin_url"]:
                grp["origin_url"] = item["origin_url"]
            if item["branch"]:
                grp["branches"].add(item["branch"])
            grp["users"].add(item["user_id"])
            if overlap_count > 1:
                grp["overlap_paths"].add(item["path_key"])
            if item["is_owner"]:
                grp["has_own_files"] = True
            if is_noise:
                grp["auto_noise_count"] += 1
            else:
                grp["substantive_count"] += 1
            if not summary_only:
                grp["files"].append(
                    {
                        "rel_path": item["rel_path"],
                        "path_key": item["path_key"],
                        "change_kind": item["change_kind"],
                        "hotness": item["hotness"],
                        "provenance": item["provenance"],
                        "mtime_epoch": item["mtime_epoch"],
                        "meta_tag": item["meta_tag"],
                        "is_excel": item["is_excel"],
                        "auto_noise_suspect": is_noise,
                        "auto_noise_reason": item["auto_noise_reason"],
                        "user_id": item["user_id"],
                        "display_name": item["display_name"] or item["user_id"],
                        "online": item["online"],
                        "is_owner": item["is_owner"],
                        "repo_root": item["repo_root"],
                        "branch": item["branch"],
                        "overlap_count": overlap_count,
                        "overlap_others": others_on_file,
                    }
                )

        if summary_only:
            total_files_count = total_substantive + total_auto_noise
            suppressed_count = sum(
                1
                for r in suppressed_rows
                if not clean_repo or str(r["repo_key"]) == clean_repo
            )
            return {
                "status": "ok",
                "viewer": principal.user_id,
                "project_id": clean_pid,
                "repos": [],
                "users": [],
                "suppressed": [],
                "summary": {
                    "total_files": total_files_count,
                    "substantive_files": total_substantive,
                    "auto_noise_files": total_auto_noise,
                    "total_repos": len(repos_map),
                    "substantive_repos": sum(1 for g in repos_map.values() if g["substantive_count"] > 0),
                    "overlap_files": len(total_overlap_paths),
                    "my_files": my_file_count,
                    "my_substantive_files": my_substantive_count,
                    "suppressed_count": suppressed_count,
                    "visible_repo_keys": sorted(repos_map.keys()),
                },
            }

        repos_out: list[dict[str, Any]] = []
        for rk, grp in sorted(
            repos_map.items(),
            key=lambda kv: (
                0 if kv[1]["substantive_count"] > 0 else 1,
                -len(kv[1]["overlap_paths"]),
                kv[1]["repo_name"].casefold(),
                kv[0],
            ),
        ):
            grp["files"].sort(
                key=lambda f: (
                    1 if f["auto_noise_suspect"] else 0,
                    0 if f["overlap_count"] > 1 else 1,
                    0 if f["is_owner"] else 1,
                    f["rel_path"].casefold(),
                    f["user_id"],
                )
            )
            roots_sorted = sorted(grp["repo_roots"])
            repos_out.append(
                {
                    "repo_key": rk,
                    "repo_name": grp["repo_name"],
                    "origin_url": grp["origin_url"],
                    "repo_roots": roots_sorted,
                    "primary_root": roots_sorted[0] if roots_sorted else grp["repo_name"],
                    "branches": sorted(grp["branches"]),
                    "user_count": len(grp["users"]),
                    "file_count": len(grp["files"]),
                    "substantive_count": grp["substantive_count"],
                    "auto_noise_count": grp["auto_noise_count"],
                    "overlap_file_count": len(grp["overlap_paths"]),
                    "has_own_files": grp["has_own_files"],
                    "files": grp["files"],
                }
            )

        visible_repo_keys = {r["repo_key"] for r in repos_out}
        suppressed_out = [
            {
                "repo_key": str(r["repo_key"]),
                "repo_name": str(r["repo_name"]),
                "repo_root": str(r["repo_root"] or ""),
                "rel_path": str(r["rel_path"]),
                "created_at_epoch": float(r["created_at_epoch"] or 0.0),
            }
            for r in suppressed_rows
            if not clean_repo or str(r["repo_key"]) == clean_repo
        ]

        return {
            "status": "ok",
            "viewer": principal.user_id,
            "project_id": clean_pid,
            "repos": repos_out,
            "users": users_list,
            "suppressed": suppressed_out,
            "summary": {
                "total_files": sum(r["file_count"] for r in repos_out),
                "substantive_files": total_substantive,
                "auto_noise_files": total_auto_noise,
                "total_repos": len(repos_out),
                "substantive_repos": sum(1 for r in repos_out if r["substantive_count"] > 0),
                "overlap_files": len(total_overlap_paths),
                "my_files": my_file_count,
                "my_substantive_files": my_substantive_count,
                "suppressed_count": len(suppressed_out),
                "visible_repo_keys": sorted(visible_repo_keys),
            },
        }

    def mutate_own_changed_files(
        self,
        principal: AuthenticatedPrincipal,
        payload: Mapping[str, Any],
        *,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Owner-only add/remove/clear/restore on the authenticated user's own changed files."""
        now = time.time() if now_epoch is None else float(now_epoch)
        action = str(payload.get("action") or "").strip().casefold()
        if action not in {"remove_file", "add_file", "clear_repo", "restore_suppressed"}:
            raise ValueError(f"web_conflict_mutation_invalid:{action}")

        web_endpoint_id = f"web:{principal.user_id}"
        suppress_expires = now + self.review_ttl_days * 86400.0
        slot_expires = now + self.hard_purge_hours * 3600.0

        with runtime_sqlite_transaction(self.db_path) as db:
            self._purge_expired_in_tx(db, now)

            if action == "remove_file":
                repo_key = str(payload.get("repo_key") or "").strip()
                rel_path = normalize_rel_path(str(payload.get("rel_path") or ""))
                if not repo_key or not rel_path:
                    raise ValueError("remove_file_repo_and_path_required")
                path_key = canonical_path_key(rel_path)
                # Inspect viewer's own matching rows across ALL of viewer's endpoints (never touches other users!).
                own_rows = db.execute(
                    """
                    SELECT f.endpoint_id, f.rel_path, f.diff_hash, f.mtime_epoch,
                           s.repo_name, s.repo_root
                    FROM presence_files f
                    JOIN presence_slots s
                      ON s.team_id = f.team_id
                     AND s.endpoint_id = f.endpoint_id
                     AND s.repo_key = f.repo_key
                    WHERE f.team_id = ? AND f.user_id = ? AND f.repo_key = ? AND f.path_key = ?
                    """,
                    (principal.team_id, principal.user_id, repo_key, path_key),
                ).fetchall()
                if not own_rows:
                    # Check whether the path belongs to someone else -> return explicit forbidden.
                    other = db.execute(
                        """
                        SELECT 1 FROM presence_files
                        WHERE team_id = ? AND repo_key = ? AND path_key = ? AND user_id != ?
                        LIMIT 1
                        """,
                        (principal.team_id, repo_key, path_key, principal.user_id),
                    ).fetchone()
                    if other is not None:
                        raise PermissionError("conflict_file_owner_required")
                    return {"status": "not_found", "reason": "own_changed_file_not_found"}

                db.execute(
                    """
                    DELETE FROM presence_files
                    WHERE team_id = ? AND user_id = ? AND repo_key = ? AND path_key = ?
                    """,
                    (principal.team_id, principal.user_id, repo_key, path_key),
                )
                # Clean up any slots that became empty & record suppression for device-synced entries.
                device_rows = [r for r in own_rows if not str(r["endpoint_id"]).startswith("web:")]
                if device_rows:
                    best = device_rows[0]
                    db.execute(
                        """
                        INSERT OR REPLACE INTO suppressed_files(
                            team_id, user_id, repo_key, path_key, rel_path,
                            repo_name, repo_root, suppressed_diff_hash, suppressed_mtime_epoch,
                            created_at_epoch, expires_at_epoch
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            principal.team_id,
                            principal.user_id,
                            repo_key,
                            path_key,
                            str(best["rel_path"] or rel_path),
                            str(best["repo_name"] or repo_key),
                            str(best["repo_root"] or ""),
                            str(best["diff_hash"] or ""),
                            float(best["mtime_epoch"] or now),
                            now,
                            suppress_expires,
                        ),
                    )
                for ep in {str(r["endpoint_id"]) for r in own_rows}:
                    rem = db.execute(
                        "SELECT COUNT(*) FROM presence_files WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                        (principal.team_id, ep, repo_key),
                    ).fetchone()[0]
                    if int(rem or 0) == 0:
                        db.execute(
                            "DELETE FROM presence_slots WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                            (principal.team_id, ep, repo_key),
                        )
                return {
                    "status": "ok",
                    "action": "remove_file",
                    "repo_key": repo_key,
                    "rel_path": rel_path,
                    "suppressed": bool(device_rows),
                }

            if action == "clear_repo":
                repo_key = str(payload.get("repo_key") or "").strip()
                if not repo_key:
                    raise ValueError("clear_repo_key_required")
                own_rows = db.execute(
                    """
                    SELECT f.endpoint_id, f.path_key, f.rel_path, f.diff_hash, f.mtime_epoch,
                           s.repo_name, s.repo_root
                    FROM presence_files f
                    JOIN presence_slots s
                      ON s.team_id = f.team_id
                     AND s.endpoint_id = f.endpoint_id
                     AND s.repo_key = f.repo_key
                    WHERE f.team_id = ? AND f.user_id = ? AND f.repo_key = ?
                    """,
                    (principal.team_id, principal.user_id, repo_key),
                ).fetchall()
                for r in own_rows:
                    if not str(r["endpoint_id"]).startswith("web:"):
                        db.execute(
                            """
                            INSERT OR REPLACE INTO suppressed_files(
                                team_id, user_id, repo_key, path_key, rel_path,
                                repo_name, repo_root, suppressed_diff_hash, suppressed_mtime_epoch,
                                created_at_epoch, expires_at_epoch
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                principal.team_id,
                                principal.user_id,
                                repo_key,
                                str(r["path_key"]),
                                str(r["rel_path"]),
                                str(r["repo_name"] or repo_key),
                                str(r["repo_root"] or ""),
                                str(r["diff_hash"] or ""),
                                float(r["mtime_epoch"] or now),
                                now,
                                suppress_expires,
                            ),
                        )
                db.execute(
                    "DELETE FROM presence_files WHERE team_id=? AND user_id=? AND repo_key=?",
                    (principal.team_id, principal.user_id, repo_key),
                )
                db.execute(
                    "DELETE FROM presence_slots WHERE team_id=? AND user_id=? AND repo_key=?",
                    (principal.team_id, principal.user_id, repo_key),
                )
                return {
                    "status": "ok",
                    "action": "clear_repo",
                    "repo_key": repo_key,
                    "removed_count": len(own_rows),
                }

            if action == "restore_suppressed":
                repo_key = str(payload.get("repo_key") or "").strip()
                rel_path = normalize_rel_path(str(payload.get("rel_path") or ""))
                if not repo_key or not rel_path:
                    raise ValueError("restore_suppressed_repo_and_path_required")
                path_key = canonical_path_key(rel_path)
                cur = db.execute(
                    """
                    DELETE FROM suppressed_files
                    WHERE team_id=? AND user_id=? AND repo_key=? AND path_key=?
                    """,
                    (principal.team_id, principal.user_id, repo_key, path_key),
                )
                return {
                    "status": "ok",
                    "action": "restore_suppressed",
                    "repo_key": repo_key,
                    "rel_path": rel_path,
                    "restored": int(cur.rowcount or 0) > 0,
                }

            # action == "add_file" (supports single rel_path or list of rel_paths)
            raw_paths = payload.get("rel_paths")
            if isinstance(raw_paths, list):
                paths_to_add = [normalize_rel_path(str(p)) for p in raw_paths]
            else:
                paths_to_add = [normalize_rel_path(str(payload.get("rel_path") or ""))]
            paths_to_add = [p for p in paths_to_add if p and not is_always_ignored_path(p)][:50]
            if not paths_to_add:
                raise ValueError("add_file_valid_path_required")

            project_id = str(payload.get("project_id") or "").strip()[:192]
            workspace_id = str(payload.get("workspace_id") or project_id).strip()[:192]
            repo_root = str(payload.get("repo_root") or "").strip().replace("\\", "/")[:260]
            repo_name = str(payload.get("repo_name") or (Path(repo_root).name if repo_root else "") or workspace_id or "manual").strip()[:128]
            repo_key = str(payload.get("repo_key") or "").strip()[:128]
            origin_url = str(payload.get("origin_url") or "").strip()[:260]
            branch = str(payload.get("branch") or "HEAD").strip()[:128]
            change_kind = str(payload.get("change_kind") or "M").strip().upper()[:4] or "M"
            if change_kind not in {"M", "A", "D", "R"}:
                change_kind = "M"

            if not repo_key:
                # Reuse existing slot repo_key matching repo_root/repo_name if present in this project.
                existing_slot = db.execute(
                    """
                    SELECT repo_key, repo_name, repo_root, origin_url
                    FROM presence_slots
                    WHERE team_id=? AND (repo_root=? OR repo_name=?)
                    ORDER BY updated_at_epoch DESC LIMIT 1
                    """,
                    (principal.team_id, repo_root, repo_name),
                ).fetchone()
                if existing_slot is not None:
                    repo_key = str(existing_slot["repo_key"])
                    repo_name = str(existing_slot["repo_name"] or repo_name)
                    repo_root = str(existing_slot["repo_root"] or repo_root)
                    origin_url = str(existing_slot["origin_url"] or origin_url)
                else:
                    repo_key = repo_key_from_git_origin(origin_url, fallback_name=repo_name or repo_root)

            display_name = self._display_name_for(principal.team_id, principal.user_id)
            db.execute(
                """
                INSERT OR REPLACE INTO presence_slots(
                    team_id, endpoint_id, repo_key, project_id, workspace_id,
                    user_id, display_name, repo_name, repo_root, origin_url, branch, head_sha,
                    total_dirty_count, truncated, updated_at_epoch, expires_at_epoch
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '', ?, 0, ?, ?)
                """,
                (
                    principal.team_id,
                    web_endpoint_id,
                    repo_key,
                    project_id,
                    workspace_id,
                    principal.user_id,
                    display_name,
                    repo_name,
                    repo_root,
                    origin_url,
                    branch,
                    len(paths_to_add),
                    now,
                    slot_expires,
                ),
            )
            added: list[str] = []
            for rel in paths_to_add:
                pk = canonical_path_key(rel)
                db.execute(
                    "DELETE FROM suppressed_files WHERE team_id=? AND user_id=? AND repo_key=? AND path_key=?",
                    (principal.team_id, principal.user_id, repo_key, pk),
                )
                db.execute(
                    """
                    INSERT OR REPLACE INTO presence_files(
                        team_id, endpoint_id, repo_key, path_key, project_id, workspace_id,
                        user_id, rel_path, change_kind, hotness, provenance,
                        mtime_epoch, size_bytes, diff_hash, meta_tag, is_excel
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'hot', 'manual_web', ?, 0, '', '', ?)
                    """,
                    (
                        principal.team_id,
                        web_endpoint_id,
                        repo_key,
                        pk,
                        project_id,
                        workspace_id,
                        principal.user_id,
                        rel,
                        change_kind,
                        now,
                        1 if is_excel_config_path(rel) else 0,
                    ),
                )
                added.append(rel)
            cnt = int(
                db.execute(
                    "SELECT COUNT(*) FROM presence_files WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                    (principal.team_id, web_endpoint_id, repo_key),
                ).fetchone()[0]
            )
            db.execute(
                "UPDATE presence_slots SET total_dirty_count=? WHERE team_id=? AND endpoint_id=? AND repo_key=?",
                (cnt, principal.team_id, web_endpoint_id, repo_key),
            )
            return {
                "status": "ok",
                "action": "add_file",
                "repo_key": repo_key,
                "repo_name": repo_name,
                "repo_root": repo_root,
                "added": added,
                "added_count": len(added),
            }

    def migrate_user(self, old_user_id: str, new_user_id: str) -> dict[str, int]:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return {"slots": 0, "files": 0, "reviews": 0, "suppressed": 0}
        out = {"slots": 0, "files": 0, "reviews": 0, "suppressed": 0}
        with runtime_sqlite_transaction(self.db_path) as db:
            out["slots"] = int(
                db.execute(
                    "UPDATE presence_slots SET user_id=? WHERE user_id=?",
                    (new_id, old_id),
                ).rowcount
                or 0
            )
            out["files"] = int(
                db.execute(
                    "UPDATE presence_files SET user_id=? WHERE user_id=?",
                    (new_id, old_id),
                ).rowcount
                or 0
            )
            out["reviews"] += int(
                db.execute(
                    "UPDATE conflict_reviews SET requester_user_id=? WHERE requester_user_id=?",
                    (new_id, old_id),
                ).rowcount
                or 0
            )
            p_rows = db.execute(
                "SELECT * FROM conflict_review_peers WHERE peer_user_id=?",
                (old_id,),
            ).fetchall()
            for r in p_rows:
                db.execute(
                    """INSERT OR REPLACE INTO conflict_review_peers(
                        review_id, peer_user_id, peer_display_name, peer_endpoint_id,
                        files_json, recommended_mode, status, response_mode,
                        peer_branch, peer_head_sha, summary_text, note,
                        payload_key, payload_bytes, payload_expires_at_epoch,
                        responded_at_epoch, updated_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        r["review_id"], new_id, r["peer_display_name"], r["peer_endpoint_id"],
                        r["files_json"], r["recommended_mode"], r["status"], r["response_mode"],
                        r["peer_branch"], r["peer_head_sha"], r["summary_text"], r["note"],
                        r["payload_key"], r["payload_bytes"], r["payload_expires_at_epoch"],
                        r["responded_at_epoch"], r["updated_at_epoch"],
                    ),
                )
                out["reviews"] += 1
            if p_rows:
                db.execute("DELETE FROM conflict_review_peers WHERE peer_user_id=?", (old_id,))

            s_rows = db.execute(
                "SELECT * FROM suppressed_files WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for r in s_rows:
                db.execute(
                    """INSERT OR REPLACE INTO suppressed_files(
                        team_id, user_id, repo_key, path_key, rel_path,
                        repo_name, repo_root, suppressed_diff_hash,
                        suppressed_mtime_epoch, created_at_epoch, expires_at_epoch
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        r["team_id"], new_id, r["repo_key"], r["path_key"], r["rel_path"],
                        r["repo_name"], r["repo_root"], r["suppressed_diff_hash"],
                        r["suppressed_mtime_epoch"], r["created_at_epoch"], r["expires_at_epoch"],
                    ),
                )
                out["suppressed"] += 1
            if s_rows:
                db.execute("DELETE FROM suppressed_files WHERE user_id=?", (old_id,))
        return out
