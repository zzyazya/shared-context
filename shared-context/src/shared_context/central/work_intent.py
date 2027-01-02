from __future__ import annotations

import json
import hashlib
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping

from ..contracts.change_bundle import CHANGE_BUNDLE_TTL_DAYS, is_change_bundle_media
from ..contracts.http_server import BinaryFileResponse
from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
    GovernanceConflictError,
    GovernedScopeDirectory,
    GovernedScopeRecord,
)
from ..contracts.identity import normalize_identity_profile
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import now_iso
from ..contracts.work_media import receive_media, validate_media_id
from ..contracts.work_intent import (
    WORK_HANDOFF_FIELDS,
    WORK_INTENT_MAX_BYTES,
    WORK_INTENT_MAX_RECIPIENTS,
    WORK_INTENT_REPLY_MAX_BYTES,
    format_human_readable_intent,
    normalize_recipients,
    normalize_work_intent_payload,
    normalize_work_reply_payload,
    work_handoff_display_name,
    work_intent_id,
)


class CentralWorkHandoffs:
    def __init__(
        self,
        db_path: Path,
        scopes: GovernedScopeDirectory,
        *,
        endpoint_credentials: Any = None,
        online_user_ids_getter: Callable[[], set[str]] | None = None,
    ):
        self.db_path = db_path
        self.scopes = scopes
        self.endpoint_credentials = endpoint_credentials
        self.online_user_ids_getter = online_user_ids_getter
        initialize_runtime_sqlite(
            db_path,
            meta_table="handoff_meta",
            schema_version="work_handoff.v1",
            reset_required_error="work_handoff_schema_reset_required",
            foreign_keys=True,
            schema_statements=(
                "CREATE TABLE IF NOT EXISTS handoff_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                """CREATE TABLE IF NOT EXISTS handoffs(
                    handoff_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    scope_ref TEXT NOT NULL,
                    lifecycle_epoch INTEGER NOT NULL,
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )""",
                """CREATE TABLE IF NOT EXISTS handoff_recipients(
                    handoff_id TEXT NOT NULL REFERENCES handoffs(handoff_id),
                    team_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    PRIMARY KEY(handoff_id, user_id)
                )""",
                """CREATE INDEX IF NOT EXISTS handoff_inbox
                   ON handoff_recipients(team_id, user_id, handoff_id)""",
                """CREATE INDEX IF NOT EXISTS handoff_owner
                   ON handoffs(team_id, owner_user_id, created_at)""",
                """CREATE TABLE IF NOT EXISTS handoff_display_names(
                    team_id TEXT NOT NULL, user_id TEXT NOT NULL, normalized_name TEXT NOT NULL,
                    PRIMARY KEY(team_id, user_id)
                )""",
                """CREATE INDEX IF NOT EXISTS handoff_display_name_lookup
                   ON handoff_display_names(team_id, normalized_name)""",
                """CREATE TABLE IF NOT EXISTS member_profiles(
                    team_id TEXT NOT NULL, user_id TEXT NOT NULL,
                    display_name TEXT, job_title TEXT,
                    PRIMARY KEY(team_id, user_id)
                )""",
                """CREATE TABLE IF NOT EXISTS handoff_recipient_status(
                    handoff_id TEXT NOT NULL REFERENCES handoffs(handoff_id),
                    team_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(handoff_id, user_id)
                )""",
                """CREATE TABLE IF NOT EXISTS handoff_replies(
                    reply_id TEXT PRIMARY KEY,
                    handoff_id TEXT NOT NULL REFERENCES handoffs(handoff_id),
                    thread_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    author_user_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )""",
                """CREATE INDEX IF NOT EXISTS handoff_replies_lookup
                   ON handoff_replies(team_id, handoff_id, created_at)""",
                """CREATE INDEX IF NOT EXISTS handoff_replies_thread
                   ON handoff_replies(team_id, thread_id, created_at)""",
                """CREATE TABLE IF NOT EXISTS handoff_user_archive(
                    handoff_id TEXT NOT NULL REFERENCES handoffs(handoff_id),
                    team_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    archived_at TEXT NOT NULL,
                    PRIMARY KEY(handoff_id, user_id)
                )""",
                """CREATE INDEX IF NOT EXISTS handoff_user_archive_lookup
                   ON handoff_user_archive(team_id, user_id, archived_at)""",
            ),
        )

    def set_member_profile(
        self,
        principal: AuthenticatedPrincipal,
        *,
        display_name: str | None = None,
        job_title: str | None = None,
    ) -> dict[str, Any]:
        name, title = normalize_identity_profile(
            "" if display_name is None else display_name,
            "" if job_title is None else job_title,
        )
        with runtime_sqlite_transaction(self.db_path) as db:
            db.execute(
                """INSERT INTO member_profiles VALUES(?,?,?,?)
                   ON CONFLICT(team_id, user_id) DO UPDATE SET
                       display_name=COALESCE(excluded.display_name, member_profiles.display_name),
                       job_title=COALESCE(excluded.job_title, member_profiles.job_title)""",
                (principal.team_id, principal.user_id, name if display_name is not None else None,
                 title if job_title is not None else None),
            )
            if display_name is None:
                return {"status": "ok"}
            if name:
                db.execute(
                    """INSERT INTO handoff_display_names VALUES(?,?,?)
                       ON CONFLICT(team_id, user_id)
                       DO UPDATE SET normalized_name=excluded.normalized_name""",
                    (principal.team_id, principal.user_id, work_handoff_display_name(name)),
                )
            else:
                db.execute(
                    "DELETE FROM handoff_display_names WHERE team_id=? AND user_id=?",
                    (principal.team_id, principal.user_id),
                )
        return {"status": "ok"}

    def member_profile(self, team_id: str, user_id: str) -> dict[str, str]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT display_name, job_title FROM member_profiles
                   WHERE team_id=? AND user_id=?""",
                (team_id, user_id),
            ).fetchone()
        return {name: value for name, value in dict(row).items() if value is not None} if row else {}

    def resolve_recipients(
        self, principal: AuthenticatedPrincipal, workspace_id: str, names: list[str]
    ) -> dict[str, Any]:
        if not isinstance(names, list) or not 1 <= len(names) <= WORK_INTENT_MAX_RECIPIENTS:
            raise ValueError("work_handoff_names_invalid")
        scope = self.scopes.resolve_workspace_project_scope(principal, workspace_id)
        resolved = []
        with closing(open_runtime_sqlite(self.db_path)) as db:
            for index, name in enumerate(names):
                normalized = work_handoff_display_name(name)
                if not normalized:
                    raise ValueError("work_handoff_name_required")
                matches = []
                for row in db.execute(
                    """SELECT user_id FROM handoff_display_names
                       WHERE team_id=? AND normalized_name=?""",
                    (principal.team_id, normalized),
                ):
                    if self._recipient_has_access(principal, scope, row["user_id"]):
                        matches.append(row["user_id"])
                if len(matches) != 1:
                    return {
                        "status": "needs_recipient",
                        "reason": "ambiguous_recipient" if matches else "recipient_not_found",
                        "recipient_index": index,
                    }
                resolved.append({"kind": "user", "ref": matches[0]})
        return {"status": "ok", "recipients": resolved}

    def list_eligible_recipients(
        self,
        principal: AuthenticatedPrincipal,
        workspace_id: str,
        *,
        include_self: bool = False,
    ) -> dict[str, Any]:
        """List all members authorized to receive a handoff in this workspace's project scope."""

        ws_id = str(workspace_id or "").strip()
        if not ws_id or len(ws_id) > 192:
            raise ValueError("work_intent_workspace_invalid")
        scope = self.scopes.resolve_workspace_project_scope(principal, ws_id)

        candidates: set[str] = set()
        revoked_only_users: set[str] = set()
        if self.endpoint_credentials is not None:
            endpoints = self.endpoint_credentials.list_endpoints()
            active_users: set[str] = set()
            known_users: set[str] = set()
            for ep in endpoints:
                if str(ep.get("team_id") or "") != principal.team_id:
                    continue
                uid = str(ep.get("user_id") or "").strip()
                if not uid:
                    continue
                known_users.add(uid)
                if str(ep.get("status") or "") == "active":
                    active_users.add(uid)
            revoked_only_users = known_users - active_users
            candidates.update(active_users)

        # Include explicit user principals and project owners unless all their endpoints are revoked.
        for principal_ref in scope.access_principals:
            if principal_ref.startswith("user:"):
                uid = principal_ref[5:].strip()
                if uid and uid not in revoked_only_users:
                    candidates.add(uid)
        for uid in scope.owner_user_ids:
            cleaned = str(uid or "").strip()
            if cleaned and cleaned not in revoked_only_users:
                candidates.add(cleaned)

        profiles: dict[str, dict[str, str]] = {}
        with closing(open_runtime_sqlite(self.db_path)) as db:
            for row in db.execute(
                """SELECT user_id, display_name, job_title FROM member_profiles
                   WHERE team_id=?""",
                (principal.team_id,),
            ):
                uid = str(row["user_id"] or "").strip()
                if not uid:
                    continue
                profiles[uid] = {
                    "display_name": str(row["display_name"] or ""),
                    "job_title": str(row["job_title"] or ""),
                }
                if self.endpoint_credentials is None and uid not in revoked_only_users:
                    candidates.add(uid)

        online_users: set[str] = set()
        if self.online_user_ids_getter is not None:
            try:
                online_users = set(self.online_user_ids_getter())
            except Exception:
                online_users = set()

        members: list[dict[str, Any]] = []
        for uid in sorted(candidates):
            if not include_self and uid == principal.user_id:
                continue
            if not self._recipient_has_access(principal, scope, uid):
                continue
            prof = profiles.get(uid, {})
            members.append(
                {
                    "user_id": uid,
                    "display_name": prof.get("display_name", ""),
                    "job_title": prof.get("job_title", ""),
                    "online": uid in online_users,
                    "is_self": uid == principal.user_id,
                }
            )
            if len(members) >= WORK_INTENT_MAX_RECIPIENTS:
                break

        return {
            "status": "ok",
            "workspace_id": ws_id,
            "project_id": str(scope.subject_id),
            "scope_ref": str(scope.scope_ref),
            "members": members,
            "count": len(members),
        }

    def publish(
        self,
        principal: AuthenticatedPrincipal,
        raw: Mapping[str, Any],
        can_access_artifact: Callable[[dict[str, Any]], bool],
        *,
        stream: BinaryIO | None = None,
        stream_size: int = 0,
    ) -> dict[str, Any]:
        if not isinstance(raw, Mapping) or set(raw) != WORK_HANDOFF_FIELDS:
            raise ValueError("work_handoff_payload_invalid")
        handoff_id = work_intent_id(raw["handoff_id"])
        intent_id = work_intent_id(raw["intent_id"])
        workspace_id = raw["workspace_id"]
        if not isinstance(workspace_id, str) or not 1 <= len(workspace_id) <= 192:
            raise ValueError("work_intent_workspace_invalid")
        revision = raw["intent_revision"]
        if type(revision) is not int or revision < 1 or not isinstance(raw["intent"], Mapping):
            raise ValueError("work_handoff_intent_invalid")
        recipients = normalize_recipients(raw["recipients"])
        if not recipients or any(item["kind"] != "user" for item in recipients):
            raise ValueError("work_handoff_requires_named_users")
        intent = normalize_work_intent_payload(
            raw["intent"], owner_user_id=principal.user_id, workspace_id=workspace_id
        )
        if not intent["next_action"]:
            raise ValueError("work_intent_next_action_required")
        media = intent.get("media", [])
        if (stream is not None) != bool(media) or sum(item["size_bytes"] for item in media) != stream_size:
            raise ValueError("work_handoff_media_length_mismatch")
        snapshot = {
            "handoff_id": handoff_id,
            "intent_id": intent_id,
            "intent_revision": revision,
            "workspace_id": workspace_id,
            "intent": intent,
            "recipients": recipients,
        }
        encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > WORK_INTENT_MAX_BYTES:
            raise ValueError("work_handoff_snapshot_too_large")
        scope = self.scopes.resolve_workspace_project_scope(principal, workspace_id)
        self.scopes.authorize_governed_scope(
            principal, scope.scope_ref, "propose", scope.acl_version, scope.lifecycle_epoch
        )
        with closing(open_runtime_sqlite(self.db_path)) as db:
            existing = db.execute(
                "SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)
            ).fetchone()
        if existing is not None and not media:
            return self._receipt(existing, principal, encoded, scope.scope_ref, scope.lifecycle_epoch)

        for item in intent["artifacts"]:
            selector = item["exact_selector"]
            if selector["scope_ref"] != scope.scope_ref or not can_access_artifact(selector):
                raise GovernanceAuthorizationError("work_handoff_artifact_unavailable")
        for recipient in recipients:
            if not self._recipient_has_access(principal, scope, recipient["ref"]):
                raise GovernanceAuthorizationError("work_handoff_recipient_access_required")
        if stream is not None:
            self.purge_expired_change_bundle_media()
            with tempfile.TemporaryDirectory(dir=self.db_path.parent) as temporary:
                stage = Path(temporary)
                deadline = time.monotonic() + 120

                for item in media:
                    receive_media(stream, stage, item["size_bytes"], item["media_id"], deadline=deadline)
                target = self._media_directory(principal.team_id, handoff_id)
                return self._commit(principal, scope, snapshot, encoded, stage=stage, target=target)
        return self._commit(principal, scope, snapshot, encoded)

    def _commit(
        self, principal: AuthenticatedPrincipal, scope: GovernedScopeRecord,
        snapshot: dict[str, Any], encoded: str, *, stage: Path | None = None, target: Path | None = None,
    ) -> dict[str, Any]:
        handoff_id = snapshot["handoff_id"]
        recipients = snapshot["recipients"]
        if stage is not None:
            self.scopes.authorize_governed_scope(
                principal, scope.scope_ref, "propose", scope.acl_version, scope.lifecycle_epoch
            )
            for recipient in recipients:
                if not self._recipient_has_access(principal, scope, recipient["ref"]):
                    raise GovernanceAuthorizationError("work_handoff_recipient_access_required")
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            existing = db.execute(
                "SELECT * FROM handoffs WHERE handoff_id=?", (handoff_id,)
            ).fetchone()
            if existing is not None:
                return self._receipt(
                    existing, principal, encoded, scope.scope_ref, scope.lifecycle_epoch
                )
            if stage is not None and target is not None:
                target.mkdir(parents=True, exist_ok=True)
                for attachment in stage.iterdir():
                    attachment.replace(target / attachment.name)
            db.execute(
                "INSERT INTO handoffs VALUES(?,?,?,?,?,?,?)",
                (handoff_id, principal.user_id, principal.team_id, scope.scope_ref,
                 scope.lifecycle_epoch, encoded, now_iso()),
            )
            db.executemany(
                "INSERT INTO handoff_recipients VALUES(?,?,?)",
                ((handoff_id, principal.team_id, recipient["ref"]) for recipient in recipients),
            )
        return {"status": "ok", "handoff_id": handoff_id, "handoff_status": "delivered"}

    def _media_directory(self, team_id: str, handoff_id: str) -> Path:
        key = hashlib.sha256(f"{team_id}\n{handoff_id}".encode()).hexdigest()
        return self.db_path.parent / "media" / key

    def purge_expired_change_bundle_media(
        self, *, ttl_days: float = CHANGE_BUNDLE_TTL_DAYS
    ) -> int:
        """Delete expired change-bundle.zip files on disk while keeping handoff metadata intact."""
        media_base = self.db_path.parent / "media"
        if not media_base.is_dir():
            return 0
        cutoff = time.time() - max(1.0, float(ttl_days)) * 86400.0
        removed = 0
        try:
            with closing(open_runtime_sqlite(self.db_path)) as db:
                rows = db.execute(
                    "SELECT handoff_id, team_id, snapshot_json FROM handoffs"
                ).fetchall()
            for row in rows:
                try:
                    snap = json.loads(str(row["snapshot_json"] or "{}"))
                    intent = snap.get("intent") if isinstance(snap, dict) else {}
                    media_list = intent.get("media") if isinstance(intent, dict) else []
                    if not media_list:
                        continue
                    mdir = self._media_directory(str(row["team_id"]), str(row["handoff_id"]))
                    for item in media_list:
                        if not isinstance(item, dict) or not is_change_bundle_media(item):
                            continue
                        mid = str(item.get("media_id") or "")
                        if not mid:
                            continue
                        fpath = mdir / mid
                        if fpath.is_file() and fpath.stat().st_mtime < cutoff:
                            fpath.unlink(missing_ok=True)
                            removed += 1
                except (OSError, ValueError, TypeError):
                    continue
        except Exception:
            return removed
        return removed

    def download(
        self, principal: AuthenticatedPrincipal, handoff_id: str, media_id: str,
    ) -> dict[str, Any] | BinaryFileResponse:
        validate_media_id(media_id)
        result = self.read(principal, handoff_id, lambda _: False)
        if result["status"] != "ok":
            return result
        for item in result["intent"].get("media", []):
            if item["media_id"] != media_id:
                continue
            path = self._media_directory(principal.team_id, handoff_id) / media_id
            if path.is_file() and path.stat().st_size == item["size_bytes"]:
                return BinaryFileResponse(path, item["size_bytes"])
        return {"status": "not_found", "reason": "work_handoff_media_not_found"}

    def _recipient_has_access(
        self, principal: AuthenticatedPrincipal, scope: GovernedScopeRecord, user_id: str
    ) -> bool:
        recipient = AuthenticatedPrincipal(
            user_id=user_id, endpoint_id=principal.endpoint_id, team_id=principal.team_id
        )
        try:
            self.scopes.authorize_governed_scope(
                recipient, scope.scope_ref, "read", scope.acl_version, scope.lifecycle_epoch,
            )
        except (GovernanceAuthorizationError, GovernanceConflictError):
            return False
        return True

    @staticmethod
    def _summarize_recipients(
        recipients: list[dict[str, Any]],
    ) -> tuple[dict[str, int], str]:
        counts = {"total": len(recipients), "pending": 0, "acknowledged": 0, "resolved": 0}
        for rec in recipients:
            st = str(rec.get("status") or "pending").lower()
            if st in counts:
                counts[st] += 1
            else:
                counts["pending"] += 1
        if counts["total"] > 0 and counts["resolved"] == counts["total"]:
            agg = "resolved"
        elif counts["acknowledged"] > 0 or counts["resolved"] > 0:
            agg = "acknowledged"
        else:
            agg = "pending"
        return counts, agg

    @staticmethod
    def _batch_load_recipients(
        db: Any, team_id: str, handoff_ids: list[str]
    ) -> dict[str, list[dict[str, Any]]]:
        result: dict[str, list[dict[str, Any]]] = {hid: [] for hid in handoff_ids}
        if not handoff_ids:
            return result
        chunk_size = 400
        for idx in range(0, len(handoff_ids), chunk_size):
            chunk = handoff_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"""SELECT hr.handoff_id,
                           hr.user_id,
                           COALESCE(mp.display_name, '') AS display_name,
                           COALESCE(hrs.status, 'pending') AS status,
                           COALESCE(hrs.note, '') AS note,
                           COALESCE(hrs.updated_at, '') AS updated_at
                    FROM handoff_recipients hr
                    LEFT JOIN handoff_recipient_status hrs
                      ON hrs.handoff_id = hr.handoff_id
                     AND hrs.user_id = hr.user_id
                    LEFT JOIN member_profiles mp
                      ON mp.team_id = hr.team_id
                     AND mp.user_id = hr.user_id
                    WHERE hr.team_id=? AND hr.handoff_id IN ({placeholders})
                    ORDER BY hr.handoff_id ASC, hr.user_id ASC""",
                (team_id, *chunk),
            ).fetchall()
            for row in rows:
                hid = str(row["handoff_id"])
                result.setdefault(hid, []).append(
                    {
                        "user_id": str(row["user_id"]),
                        "display_name": str(row["display_name"] or ""),
                        "status": str(row["status"] or "pending"),
                        "note": str(row["note"] or ""),
                        "updated_at": str(row["updated_at"] or ""),
                    }
                )
        return result

    @staticmethod
    def _batch_load_reply_stats(
        db: Any, team_id: str, handoff_ids: list[str]
    ) -> tuple[dict[str, int], dict[str, dict[str, Any]]]:
        counts: dict[str, int] = {}
        latest: dict[str, dict[str, Any]] = {}
        if not handoff_ids:
            return counts, latest
        chunk_size = 400
        for idx in range(0, len(handoff_ids), chunk_size):
            chunk = handoff_ids[idx : idx + chunk_size]
            placeholders = ",".join("?" for _ in chunk)
            rows = db.execute(
                f"""SELECT hr.reply_id,
                           hr.handoff_id,
                           hr.thread_id,
                           hr.author_user_id,
                           hr.payload_json,
                           hr.created_at,
                           COALESCE(mp.display_name, '') AS author_display_name
                    FROM handoff_replies hr
                    LEFT JOIN member_profiles mp
                      ON mp.team_id = hr.team_id
                     AND mp.user_id = hr.author_user_id
                    WHERE hr.team_id=? AND hr.handoff_id IN ({placeholders})
                    ORDER BY hr.created_at DESC, hr.rowid DESC, hr.reply_id DESC""",
                (team_id, *chunk),
            ).fetchall()
            for row in rows:
                hid = str(row["handoff_id"])
                counts[hid] = counts.get(hid, 0) + 1
                if hid not in latest:
                    try:
                        payload = json.loads(str(row["payload_json"] or "{}"))
                    except ValueError:
                        payload = {}
                    latest[hid] = {
                        "reply_id": str(row["reply_id"]),
                        "handoff_id": hid,
                        "thread_id": str(row["thread_id"]),
                        "author_user_id": str(row["author_user_id"]),
                        "author_display_name": str(row["author_display_name"] or ""),
                        "summary": str(payload.get("summary") or payload.get("details") or "")[:300],
                        "status_hint": str(payload.get("status_hint") or "replied"),
                        "execution_agent": str(payload.get("execution_agent") or ""),
                        "created_at": str(row["created_at"] or ""),
                    }
        return counts, latest

    def inbox(
        self,
        principal: AuthenticatedPrincipal,
        limit: int,
        *,
        include_workspace: bool = False,
        offset: int = 0,
        status_filter: str = "",
        query: str = "",
        summary_only: bool = False,
        direction: str = "received",
        has_replies: bool = False,
        archived: str = "active",
    ) -> dict[str, Any]:
        if type(limit) is not int or (not summary_only and not 1 <= limit <= 50) or (summary_only and not 0 <= limit <= 50):
            raise ValueError("work_handoff_limit_invalid")
        safe_offset = max(0, int(offset or 0))
        clean_status = str(status_filter or "").strip().lower()
        if clean_status not in {"", "pending", "acknowledged", "resolved"}:
            clean_status = ""
        clean_direction = str(direction or "received").strip().lower()
        if clean_direction not in {"received", "sent", "all"}:
            clean_direction = "received"
        clean_archived = str(archived or "active").strip().lower()
        if clean_archived not in {"active", "archived", "all"}:
            clean_archived = "active"
        clean_query = str(query or "").strip().casefold()
        query_tokens = [tok for tok in clean_query.split() if tok]
        want_replies_only = bool(has_replies)

        access_cache: dict[tuple[str, int], bool] = {}

        def _can_access_row(row: Mapping[str, Any]) -> bool:
            key = (str(row["scope_ref"]), int(row["lifecycle_epoch"]))
            cached = access_cache.get(key)
            if cached is not None:
                return cached
            allowed = self._has_current_access(principal, row)
            access_cache[key] = allowed
            return allowed

        with closing(open_runtime_sqlite(self.db_path)) as db:
            raw_rows = db.execute(
                """WITH viewer_handoffs AS (
                       SELECT handoff_id, 1 AS is_recipient, 0 AS is_sender
                       FROM handoff_recipients
                       WHERE team_id=? AND user_id=?
                       UNION ALL
                       SELECT handoff_id, 0 AS is_recipient, 1 AS is_sender
                       FROM handoffs
                       WHERE team_id=? AND owner_user_id=?
                   ),
                   merged AS (
                       SELECT handoff_id,
                              MAX(is_recipient) AS is_recipient,
                              MAX(is_sender) AS is_sender
                       FROM viewer_handoffs
                       GROUP BY handoff_id
                   )
                   SELECT h.*,
                          m.is_recipient,
                          m.is_sender,
                          COALESCE(hrs.status, 'pending') AS my_recipient_status,
                          COALESCE(hrs.note, '') AS my_recipient_note,
                          COALESCE(hrs.updated_at, '') AS my_recipient_updated_at,
                          COALESCE(hua.archived_at, '') AS my_archived_at,
                          COALESCE(mp.display_name, '') AS sender_display_name
                   FROM merged m
                   JOIN handoffs h ON h.handoff_id = m.handoff_id
                   LEFT JOIN handoff_recipient_status hrs
                     ON hrs.handoff_id = h.handoff_id
                    AND hrs.user_id = ?
                   LEFT JOIN handoff_user_archive hua
                     ON hua.handoff_id = h.handoff_id
                    AND hua.user_id = ?
                   LEFT JOIN member_profiles mp
                     ON mp.team_id = h.team_id
                    AND mp.user_id = h.owner_user_id
                   ORDER BY h.created_at DESC, h.rowid DESC, h.handoff_id DESC""",
                (
                    principal.team_id,
                    principal.user_id,
                    principal.team_id,
                    principal.user_id,
                    principal.user_id,
                    principal.user_id,
                ),
            ).fetchall()

            accessible_rows = [row for row in raw_rows if _can_access_row(row)]
            accessible_ids = [str(row["handoff_id"]) for row in accessible_rows]
            recipients_by_hid = self._batch_load_recipients(db, principal.team_id, accessible_ids)
            reply_counts_by_hid, latest_reply_by_hid = self._batch_load_reply_stats(
                db, principal.team_id, accessible_ids
            )

        # Parse snapshots once to compute thread-level chain stats & direction counts.
        parsed_entries: list[dict[str, Any]] = []
        thread_handoff_counts: dict[str, int] = {}
        thread_reply_counts: dict[str, int] = {}
        thread_latest_reply: dict[str, dict[str, Any]] = {}
        direction_counts = {"all": 0, "received": 0, "sent": 0}
        received_pending_count = 0

        for row in accessible_rows:
            hid = str(row["handoff_id"])
            is_recipient = bool(row["is_recipient"])
            is_sender = bool(row["is_sender"])
            archived_at = str(row["my_archived_at"] or "")
            is_archived = bool(archived_at)
            if not is_archived:
                direction_counts["all"] += 1
                if is_recipient:
                    direction_counts["received"] += 1
                    if str(row["my_recipient_status"] or "pending") == "pending":
                        received_pending_count += 1
                if is_sender:
                    direction_counts["sent"] += 1

            snapshot = json.loads(row["snapshot_json"])
            intent = snapshot["intent"]
            thread_id = str(intent.get("thread_id") or hid)
            thread_handoff_counts[thread_id] = thread_handoff_counts.get(thread_id, 0) + 1
            direct_rc = int(reply_counts_by_hid.get(hid, 0))
            thread_reply_counts[thread_id] = thread_reply_counts.get(thread_id, 0) + direct_rc
            direct_latest = latest_reply_by_hid.get(hid)
            if direct_latest is not None:
                prev_latest = thread_latest_reply.get(thread_id)
                if prev_latest is None or (
                    str(direct_latest["created_at"]),
                    str(direct_latest["reply_id"]),
                ) > (str(prev_latest["created_at"]), str(prev_latest["reply_id"])):
                    thread_latest_reply[thread_id] = direct_latest

            rec_list = recipients_by_hid.get(hid, [])
            rec_summary, agg_status = self._summarize_recipients(rec_list)
            effective_status = (
                str(row["my_recipient_status"] or "pending")
                if is_recipient
                else agg_status
            )
            item_direction = (
                "both"
                if (is_sender and is_recipient)
                else ("sent" if is_sender else "received")
            )
            parsed_entries.append(
                {
                    "row": row,
                    "hid": hid,
                    "snapshot": snapshot,
                    "intent": intent,
                    "thread_id": thread_id,
                    "is_sender": is_sender,
                    "is_recipient": is_recipient,
                    "direction": item_direction,
                    "recipients": rec_list,
                    "recipient_summary": rec_summary,
                    "effective_status": effective_status,
                    "direct_reply_count": direct_rc,
                    "direct_latest_reply": direct_latest,
                    "archived": is_archived,
                    "archived_at": archived_at,
                }
            )

        # Scope to active direction, attach thread stats, sort by latest activity, and paginate.
        scoped_entries: list[dict[str, Any]] = []
        status_counts = {"pending": 0, "acknowledged": 0, "resolved": 0}
        replied_count = 0
        archived_count = 0
        active_total_in_direction = 0

        for entry in parsed_entries:
            if clean_direction == "received" and not entry["is_recipient"]:
                continue
            if clean_direction == "sent" and not entry["is_sender"]:
                continue
            tid = entry["thread_id"]
            t_reply_count = int(thread_reply_counts.get(tid, 0))
            t_handoff_count = int(thread_handoff_counts.get(tid, 1))
            latest_reply = entry["direct_latest_reply"] or thread_latest_reply.get(tid)
            created_at = str(entry["row"]["created_at"] or "")
            last_activity_at = max(
                created_at,
                str(latest_reply["created_at"]) if latest_reply else "",
            )
            entry["thread_reply_count"] = t_reply_count
            entry["thread_handoff_count"] = t_handoff_count
            entry["latest_reply"] = latest_reply
            entry["last_activity_at"] = last_activity_at

            if entry["archived"]:
                archived_count += 1
            else:
                active_total_in_direction += 1
                eff_st = entry["effective_status"]
                if eff_st in status_counts:
                    status_counts[eff_st] += 1
                if entry["direct_reply_count"] > 0 or t_reply_count > 0:
                    replied_count += 1

            if clean_archived == "active" and entry["archived"]:
                continue
            if clean_archived == "archived" and not entry["archived"]:
                continue
            scoped_entries.append(entry)

        scoped_entries.sort(
            key=lambda e: (e["last_activity_at"], str(e["row"]["created_at"] or ""), e["hid"]),
            reverse=True,
        )

        total_in_direction = active_total_in_direction
        matched_entries: list[dict[str, Any]] = []
        for entry in scoped_entries:
            if clean_status and entry["effective_status"] != clean_status:
                continue
            if want_replies_only and not (
                entry["direct_reply_count"] > 0 or entry["thread_reply_count"] > 0
            ):
                continue
            if query_tokens:
                row = entry["row"]
                intent = entry["intent"]
                latest_rep = entry["latest_reply"]
                recipient_names = " ".join(
                    f"{r['user_id']} {r['display_name']}" for r in entry["recipients"]
                )
                hay = " ".join(
                    [
                        entry["hid"],
                        str(intent.get("title") or ""),
                        str(row["owner_user_id"] or ""),
                        str(row["sender_display_name"] or ""),
                        recipient_names,
                        str(intent.get("next_action") or ""),
                        str(intent.get("goal") or ""),
                        str(latest_rep.get("summary") or "") if latest_rep else "",
                    ]
                ).casefold()
                if not all(tok in hay for tok in query_tokens):
                    continue
            matched_entries.append(entry)

        matched_total = len(matched_entries)
        page_slice = matched_entries[safe_offset : safe_offset + limit]
        items: list[dict[str, Any]] = []
        for entry in page_slice:
            row = entry["row"]
            snapshot = entry["snapshot"]
            intent = entry["intent"]
            collaboration_mode = str(intent.get("collaboration_mode") or "handoff")
            items.append(
                {
                    **({"workspace_id": snapshot["workspace_id"]} if include_workspace else {}),
                    "handoff_id": entry["hid"],
                    "intent_id": snapshot["intent_id"],
                    "intent_revision": snapshot["intent_revision"],
                    "sender_user_id": row["owner_user_id"],
                    "sender_display_name": str(row["sender_display_name"] or ""),
                    "direction": entry["direction"],
                    "is_sender": entry["is_sender"],
                    "is_recipient": entry["is_recipient"],
                    "recipients": entry["recipients"],
                    "recipient_summary": entry["recipient_summary"],
                    "created_at": row["created_at"],
                    "last_activity_at": entry["last_activity_at"],
                    "title": intent["title"],
                    "intent_type": intent["intent_type"],
                    "collaboration_mode": collaboration_mode,
                    "thread_id": entry["thread_id"],
                    "goal": str(intent.get("goal") or "")[:400],
                    **(
                        {"body_text": format_human_readable_intent(intent)[:12000]}
                        if (collaboration_mode == "notify" and not summary_only)
                        else {}
                    ),
                    "next_action": intent["next_action"],
                    **({"change_bundle": intent["change_bundle"]} if intent.get("change_bundle") else {}),
                    "recipient_status": entry["effective_status"],
                    "recipient_note": (
                        str(row["my_recipient_note"] or "") if entry["is_recipient"] else ""
                    ),
                    "recipient_updated_at": (
                        str(row["my_recipient_updated_at"] or "") if entry["is_recipient"] else ""
                    ),
                    "reply_count": entry["direct_reply_count"],
                    "thread_reply_count": entry["thread_reply_count"],
                    "thread_handoff_count": entry["thread_handoff_count"],
                    "latest_reply": entry["latest_reply"],
                    "archived": bool(entry["archived"]),
                    "archived_at": str(entry["archived_at"] or ""),
                }
            )

        return {
            "status": "ok",
            "direction": clean_direction,
            "archived_filter": clean_archived,
            "items": items,
            "count": len(items),
            "total": matched_total,
            "total_all": total_in_direction,
            "pending_count": status_counts["pending"],
            "acknowledged_count": status_counts["acknowledged"],
            "resolved_count": status_counts["resolved"],
            "replied_count": replied_count,
            "archived_count": archived_count,
            "received_pending_count": received_pending_count,
            "direction_counts": direction_counts,
            "offset": safe_offset,
            "limit": limit,
            "has_more": (safe_offset + len(items)) < matched_total,
        }

    def set_archive_state(
        self,
        principal: AuthenticatedPrincipal,
        handoff_ids: list[str],
        *,
        archived: bool,
    ) -> dict[str, Any]:
        """Archive or unarchive one or more handoffs strictly for the calling user."""
        if not isinstance(handoff_ids, list) or not 1 <= len(handoff_ids) <= 100:
            raise ValueError("work_handoff_archive_ids_invalid")
        clean_ids: list[str] = []
        seen: set[str] = set()
        for raw_id in handoff_ids:
            hid = str(raw_id or "").strip()
            work_intent_id(hid)
            if hid not in seen:
                seen.add(hid)
                clean_ids.append(hid)

        updated_ids: list[str] = []
        archived_at = now_iso() if archived else ""
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            for hid in clean_ids:
                row = db.execute(
                    """SELECT handoffs.* FROM handoffs
                       WHERE handoffs.handoff_id=? AND handoffs.team_id=?
                         AND (handoffs.owner_user_id=? OR EXISTS(
                             SELECT 1 FROM handoff_recipients
                             WHERE handoff_recipients.handoff_id=handoffs.handoff_id
                               AND handoff_recipients.team_id=handoffs.team_id
                               AND handoff_recipients.user_id=?
                         ))""",
                    (hid, principal.team_id, principal.user_id, principal.user_id),
                ).fetchone()
                if row is None or not self._has_current_access(principal, row):
                    if len(clean_ids) == 1:
                        raise GovernanceAuthorizationError("work_handoff_archive_forbidden")
                    continue
                if archived:
                    db.execute(
                        """INSERT INTO handoff_user_archive(
                               handoff_id, team_id, user_id, archived_at
                           ) VALUES(?,?,?,?)
                           ON CONFLICT(handoff_id, user_id) DO UPDATE SET
                               archived_at=excluded.archived_at""",
                        (hid, principal.team_id, principal.user_id, archived_at),
                    )
                else:
                    db.execute(
                        """DELETE FROM handoff_user_archive
                           WHERE handoff_id=? AND team_id=? AND user_id=?""",
                        (hid, principal.team_id, principal.user_id),
                    )
                updated_ids.append(hid)
        return {
            "status": "ok",
            "archived": bool(archived),
            "archived_at": archived_at,
            "handoff_ids": updated_ids,
            "updated_count": len(updated_ids),
        }

    def archive_resolved(
        self,
        principal: AuthenticatedPrincipal,
        *,
        direction: str = "all",
    ) -> dict[str, Any]:
        """Batch-archive all currently unarchived resolved handoffs visible to caller."""
        clean_direction = str(direction or "all").strip().lower()
        if clean_direction not in {"received", "sent", "all"}:
            clean_direction = "all"
        target_ids: list[str] = []
        offset = 0
        while len(target_ids) < 100:
            page = self.inbox(
                principal,
                50,
                offset=offset,
                status_filter="resolved",
                direction=clean_direction,
                archived="active",
            )
            batch = [str(it.get("handoff_id") or "") for it in (page.get("items") or []) if it.get("handoff_id")]
            if not batch:
                break
            target_ids.extend(batch)
            if not page.get("has_more"):
                break
            offset += len(batch)
        target_ids = list(dict.fromkeys(target_ids))[:100]
        if not target_ids:
            return {
                "status": "ok",
                "archived": True,
                "archived_at": "",
                "handoff_ids": [],
                "updated_count": 0,
            }
        return self.set_archive_state(principal, target_ids, archived=True)

    def update_recipient_status(
        self,
        principal: AuthenticatedPrincipal,
        handoff_id: str,
        status: str,
        note: str = "",
    ) -> dict[str, Any]:
        work_intent_id(handoff_id)
        normalized_status = str(status or "").strip().lower()
        if normalized_status not in {"pending", "acknowledged", "resolved"}:
            raise ValueError("work_handoff_recipient_status_invalid")
        cleaned_note = str(note or "").strip()[:1000]
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            row = db.execute(
                """SELECT handoffs.* FROM handoff_recipients
                   JOIN handoffs USING(handoff_id)
                   WHERE handoffs.handoff_id=?
                     AND handoff_recipients.team_id=?
                     AND handoff_recipients.user_id=?""",
                (handoff_id, principal.team_id, principal.user_id),
            ).fetchone()
            if row is None or not self._has_current_access(principal, row):
                raise GovernanceAuthorizationError("work_handoff_recipient_not_found")
            updated_at = now_iso()
            db.execute(
                """INSERT INTO handoff_recipient_status(
                       handoff_id, team_id, user_id, status, note, updated_at
                   ) VALUES(?,?,?,?,?,?)
                   ON CONFLICT(handoff_id, user_id) DO UPDATE SET
                       status=excluded.status,
                       note=excluded.note,
                       updated_at=excluded.updated_at""",
                (
                    handoff_id,
                    principal.team_id,
                    principal.user_id,
                    normalized_status,
                    cleaned_note,
                    updated_at,
                ),
            )
        return {
            "status": "ok",
            "handoff_id": handoff_id,
            "recipient_status": normalized_status,
            "recipient_note": cleaned_note,
            "updated_at": updated_at,
        }

    def read(
        self,
        principal: AuthenticatedPrincipal,
        handoff_id: str,
        can_access_artifact: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Any]:
        work_intent_id(handoff_id)
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT handoffs.*,
                          COALESCE(hrs.status, 'pending') AS recipient_status,
                          COALESCE(hrs.note, '') AS recipient_note,
                          COALESCE(hrs.updated_at, '') AS recipient_updated_at,
                          COALESCE(hua.archived_at, '') AS my_archived_at,
                          COALESCE(mp.display_name, '') AS sender_display_name
                   FROM handoffs
                   LEFT JOIN handoff_recipient_status hrs
                     ON hrs.handoff_id = handoffs.handoff_id
                    AND hrs.user_id = ?
                   LEFT JOIN handoff_user_archive hua
                     ON hua.handoff_id = handoffs.handoff_id
                    AND hua.user_id = ?
                   LEFT JOIN member_profiles mp
                     ON mp.team_id = handoffs.team_id
                    AND mp.user_id = handoffs.owner_user_id
                   WHERE handoffs.handoff_id=? AND handoffs.team_id=?
                   AND (handoffs.owner_user_id=? OR EXISTS(
                       SELECT 1 FROM handoff_recipients
                       WHERE handoff_recipients.handoff_id=handoffs.handoff_id AND user_id=?
                   ))""",
                (principal.user_id, principal.user_id, handoff_id, principal.team_id, principal.user_id, principal.user_id),
            ).fetchone()
            reply_rows = (
                db.execute(
                    """SELECT hr.*, COALESCE(mp.display_name, '') AS author_display_name
                       FROM handoff_replies hr
                       LEFT JOIN member_profiles mp
                         ON mp.team_id = hr.team_id AND mp.user_id = hr.author_user_id
                       WHERE hr.team_id=? AND hr.handoff_id=?
                       ORDER BY hr.created_at ASC, hr.rowid ASC, hr.reply_id ASC""",
                    (principal.team_id, handoff_id),
                ).fetchall()
                if row is not None
                else []
            )
            recipient_statuses = (
                self._batch_load_recipients(db, principal.team_id, [handoff_id]).get(handoff_id, [])
                if row is not None
                else []
            )
        if row is None or not self._has_current_access(principal, row):
            return {"status": "not_found", "reason": "work_handoff_not_found"}
        snapshot = json.loads(row["snapshot_json"])
        artifacts = snapshot["intent"]["artifacts"]
        visible = [item for item in artifacts if can_access_artifact(item["exact_selector"])]
        snapshot["intent"]["artifacts"] = visible
        replies = [self._format_reply_row(reply_row, can_access_artifact) for reply_row in reply_rows]
        is_sender = str(row["owner_user_id"]) == principal.user_id
        is_recipient = any(r["user_id"] == principal.user_id for r in recipient_statuses)
        direction = (
            "both"
            if (is_sender and is_recipient)
            else ("sent" if is_sender else "received")
        )
        recipient_summary, agg_status = self._summarize_recipients(recipient_statuses)
        effective_status = str(row["recipient_status"] or "pending") if is_recipient else agg_status
        return {
            "status": "ok",
            **snapshot,
            "sender_user_id": row["owner_user_id"],
            "sender_display_name": str(row["sender_display_name"] or ""),
            "is_sender": is_sender,
            "is_recipient": is_recipient,
            "direction": direction,
            "recipient_statuses": recipient_statuses,
            "recipient_summary": recipient_summary,
            "collaboration_mode": str(snapshot["intent"].get("collaboration_mode") or "handoff"),
            "thread_id": str(snapshot["intent"].get("thread_id") or handoff_id),
            "created_at": row["created_at"],
            "recipient_status": effective_status,
            "recipient_note": str(row["recipient_note"] or "") if is_recipient else "",
            "recipient_updated_at": str(row["recipient_updated_at"] or "") if is_recipient else "",
            "archived": bool(row["my_archived_at"]),
            "archived_at": str(row["my_archived_at"] or ""),
            "replies": replies,
            "reply_count": len(replies),
            "unavailable_artifact_count": len(artifacts) - len(visible),
        }

    def reply(
        self,
        principal: AuthenticatedPrincipal,
        raw: Mapping[str, Any],
        can_access_artifact: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Any]:
        normalized = normalize_work_reply_payload(raw)
        handoff_id = normalized["handoff_id"]
        reply_id = normalized["reply_id"]
        encoded = json.dumps(normalized, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > WORK_INTENT_REPLY_MAX_BYTES:
            raise ValueError("work_intent_reply_too_large")
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            row = db.execute(
                """SELECT handoffs.* FROM handoffs
                   WHERE handoffs.handoff_id=? AND handoffs.team_id=?
                   AND (handoffs.owner_user_id=? OR EXISTS(
                       SELECT 1 FROM handoff_recipients
                       WHERE handoff_recipients.handoff_id=handoffs.handoff_id AND user_id=?
                   ))""",
                (handoff_id, principal.team_id, principal.user_id, principal.user_id),
            ).fetchone()
            if row is None or not self._has_current_access(principal, row):
                raise GovernanceAuthorizationError("work_handoff_reply_forbidden")
            snapshot = json.loads(row["snapshot_json"])
            thread_id = str(snapshot["intent"].get("thread_id") or handoff_id)
            for item in normalized.get("artifacts", []):
                selector = item["exact_selector"]
                if selector["scope_ref"] != row["scope_ref"] or not can_access_artifact(selector):
                    raise GovernanceAuthorizationError("work_handoff_artifact_unavailable")
            existing = db.execute(
                "SELECT * FROM handoff_replies WHERE reply_id=?",
                (reply_id,),
            ).fetchone()
            if existing is not None:
                if (
                    existing["team_id"] != principal.team_id
                    or existing["author_user_id"] != principal.user_id
                    or existing["handoff_id"] != handoff_id
                    or existing["payload_json"] != encoded
                ):
                    raise GovernanceConflictError("work_intent_reply_id_conflict")
                created_at = str(existing["created_at"])
            else:
                created_at = now_iso()
                db.execute(
                    """INSERT INTO handoff_replies(
                           reply_id, handoff_id, thread_id, team_id,
                           author_user_id, payload_json, created_at
                       ) VALUES(?,?,?,?,?,?,?)""",
                    (
                        reply_id,
                        handoff_id,
                        thread_id,
                        principal.team_id,
                        principal.user_id,
                        encoded,
                        created_at,
                    ),
                )
                # Auto-unarchive for other participants when a new reply arrives so follow-ups surface.
                db.execute(
                    """DELETE FROM handoff_user_archive
                       WHERE team_id=? AND handoff_id=? AND user_id<>?""",
                    (principal.team_id, handoff_id, principal.user_id),
                )
            # If a recipient replied, also keep recipient_status up to date.
            if principal.user_id != row["owner_user_id"]:
                next_status = "resolved" if normalized["status_hint"] == "resolved" else "acknowledged"
                db.execute(
                    """INSERT INTO handoff_recipient_status(
                           handoff_id, team_id, user_id, status, note, updated_at
                       ) VALUES(?,?,?,?,?,?)
                       ON CONFLICT(handoff_id, user_id) DO UPDATE SET
                           status=excluded.status,
                           note=excluded.note,
                           updated_at=excluded.updated_at""",
                    (
                        handoff_id,
                        principal.team_id,
                        principal.user_id,
                        next_status,
                        normalized["summary"][:1000],
                        created_at,
                    ),
                )
            author_profile = db.execute(
                """SELECT display_name FROM member_profiles
                   WHERE team_id=? AND user_id=?""",
                (principal.team_id, principal.user_id),
            ).fetchone()
            author_display_name = str(author_profile["display_name"] or "") if author_profile else ""
            recipient_rows = db.execute(
                """SELECT user_id FROM handoff_recipients
                   WHERE team_id=? AND handoff_id=?""",
                (principal.team_id, handoff_id),
            ).fetchall()
            # On multi-recipient broadcasts, recipient replies notify the sender
            # (avoiding reply-all popup storms across N other recipients), while
            # follow-ups from the sender notify all recipients.
            if len(recipient_rows) > 1 and str(row["owner_user_id"]) != principal.user_id:
                notify_targets = [str(row["owner_user_id"])]
            else:
                notify_targets = [
                    str(r["user_id"])
                    for r in recipient_rows
                    if str(r["user_id"]) != principal.user_id
                ]
                if str(row["owner_user_id"]) != principal.user_id:
                    notify_targets.append(str(row["owner_user_id"]))
        return {
            "status": "ok",
            "reply_id": reply_id,
            "handoff_id": handoff_id,
            "thread_id": thread_id,
            "workspace_id": str(snapshot.get("workspace_id") or ""),
            "handoff_title": str(snapshot["intent"].get("title") or ""),
            "collaboration_mode": str(snapshot["intent"].get("collaboration_mode") or "handoff"),
            "author_user_id": principal.user_id,
            "author_display_name": author_display_name,
            "summary": normalized["summary"],
            "status_hint": normalized["status_hint"],
            "origin_session": snapshot["intent"].get("origin_session") or {},
            "notify_user_ids": sorted(set(notify_targets)),
            "created_at": created_at,
        }

    def list_replies(self, principal: AuthenticatedPrincipal, limit: int = 20) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("work_handoff_limit_invalid")
        items: list[dict[str, Any]] = []
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT hr.*,
                          h.owner_user_id AS handoff_owner_user_id,
                          h.scope_ref AS scope_ref,
                          h.lifecycle_epoch AS lifecycle_epoch,
                          h.snapshot_json AS handoff_snapshot_json,
                          COALESCE(mp.display_name, '') AS author_display_name
                   FROM handoff_replies hr
                   JOIN handoffs h ON h.handoff_id = hr.handoff_id
                   LEFT JOIN member_profiles mp
                     ON mp.team_id = hr.team_id AND mp.user_id = hr.author_user_id
                   WHERE hr.team_id=?
                     AND hr.author_user_id != ?
                     AND (
                         h.owner_user_id=?
                         OR (
                             EXISTS(
                                 SELECT 1 FROM handoff_recipients r
                                 WHERE r.handoff_id = h.handoff_id AND r.user_id=?
                             )
                             AND (
                                 hr.author_user_id = h.owner_user_id
                                 OR (
                                     SELECT COUNT(1) FROM handoff_recipients rc
                                     WHERE rc.handoff_id = h.handoff_id AND rc.team_id = h.team_id
                                 ) <= 1
                             )
                         )
                     )
                   ORDER BY hr.created_at DESC, hr.rowid DESC, hr.reply_id DESC""",
                (principal.team_id, principal.user_id, principal.user_id, principal.user_id),
            )
            for row in rows:
                if not self._has_current_access(principal, row):
                    continue
                payload = json.loads(row["payload_json"])
                snapshot = json.loads(row["handoff_snapshot_json"])
                intent = snapshot["intent"]
                items.append(
                    {
                        "reply_id": str(row["reply_id"]),
                        "handoff_id": str(row["handoff_id"]),
                        "thread_id": str(row["thread_id"]),
                        "workspace_id": str(snapshot.get("workspace_id") or ""),
                        "handoff_title": str(intent.get("title") or ""),
                        "handoff_goal": str(intent.get("goal") or "")[:400],
                        "collaboration_mode": str(intent.get("collaboration_mode") or "handoff"),
                        "origin_session": intent.get("origin_session") or {},
                        "author_user_id": str(row["author_user_id"]),
                        "author_display_name": str(row["author_display_name"] or ""),
                        "summary": str(payload.get("summary") or ""),
                        "details": str(payload.get("details") or ""),
                        "status_hint": str(payload.get("status_hint") or "replied"),
                        "execution_agent": str(payload.get("execution_agent") or ""),
                        "execution_mode": str(payload.get("execution_mode") or ""),
                        "remote_session_id": str(payload.get("remote_session_id") or ""),
                        "audit_prompt_sha256": str(payload.get("audit_prompt_sha256") or ""),
                        "created_at": str(row["created_at"]),
                    }
                )
                if len(items) == limit:
                    break
        return {"status": "ok", "items": items, "count": len(items)}

    def thread(
        self,
        principal: AuthenticatedPrincipal,
        handoff_or_thread_id: str,
        can_access_artifact: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Any]:
        work_intent_id(handoff_or_thread_id)
        with closing(open_runtime_sqlite(self.db_path)) as db:
            # Resolve canonical thread_id if caller passed a handoff_id.
            seed = db.execute(
                """SELECT handoffs.* FROM handoffs
                   WHERE handoffs.handoff_id=? AND handoffs.team_id=?
                   AND (handoffs.owner_user_id=? OR EXISTS(
                       SELECT 1 FROM handoff_recipients
                       WHERE handoff_recipients.handoff_id=handoffs.handoff_id AND user_id=?
                   ))""",
                (handoff_or_thread_id, principal.team_id, principal.user_id, principal.user_id),
            ).fetchone()
            target_thread_id = handoff_or_thread_id
            if seed is not None:
                seed_snapshot = json.loads(seed["snapshot_json"])
                target_thread_id = str(seed_snapshot["intent"].get("thread_id") or seed["handoff_id"])
            candidate_rows = db.execute(
                """SELECT handoffs.*, COALESCE(mp.display_name, '') AS sender_display_name
                   FROM handoffs
                   LEFT JOIN member_profiles mp
                     ON mp.team_id = handoffs.team_id AND mp.user_id = handoffs.owner_user_id
                   WHERE handoffs.team_id=?
                     AND (handoffs.owner_user_id=? OR EXISTS(
                         SELECT 1 FROM handoff_recipients
                         WHERE handoff_recipients.handoff_id=handoffs.handoff_id AND user_id=?
                     ))
                   ORDER BY handoffs.created_at ASC, handoffs.rowid ASC, handoffs.handoff_id ASC""",
                (principal.team_id, principal.user_id, principal.user_id),
            ).fetchall()
            matched_handoffs: list[dict[str, Any]] = []
            matched_ids: set[str] = set()
            for row in candidate_rows:
                if not self._has_current_access(principal, row):
                    continue
                snapshot = json.loads(row["snapshot_json"])
                row_thread = str(snapshot["intent"].get("thread_id") or row["handoff_id"])
                if row_thread != target_thread_id and row["handoff_id"] != target_thread_id:
                    continue
                artifacts = snapshot["intent"]["artifacts"]
                snapshot["intent"]["artifacts"] = [
                    item for item in artifacts if can_access_artifact(item["exact_selector"])
                ]
                matched_ids.add(str(row["handoff_id"]))
                matched_handoffs.append(
                    {
                        "handoff_id": str(row["handoff_id"]),
                        "thread_id": row_thread,
                        "workspace_id": str(snapshot["workspace_id"]),
                        "sender_user_id": str(row["owner_user_id"]),
                        "sender_display_name": str(row["sender_display_name"] or ""),
                        "recipients": snapshot["recipients"],
                        "collaboration_mode": str(snapshot["intent"].get("collaboration_mode") or "handoff"),
                        "intent": snapshot["intent"],
                        "created_at": str(row["created_at"]),
                    }
                )
            if not matched_handoffs:
                return {"status": "not_found", "reason": "work_handoff_thread_not_found"}
            recipients_by_hid = self._batch_load_recipients(
                db, principal.team_id, sorted(matched_ids)
            )
            for mh in matched_handoffs:
                hid = mh["handoff_id"]
                rec_list = recipients_by_hid.get(hid, [])
                rec_summary, agg_status = self._summarize_recipients(rec_list)
                is_sender = mh["sender_user_id"] == principal.user_id
                my_rec = next((r for r in rec_list if r["user_id"] == principal.user_id), None)
                is_recipient = my_rec is not None
                mh["is_sender"] = is_sender
                mh["is_recipient"] = is_recipient
                mh["direction"] = (
                    "both"
                    if (is_sender and is_recipient)
                    else ("sent" if is_sender else "received")
                )
                mh["recipient_statuses"] = rec_list
                mh["recipient_summary"] = rec_summary
                mh["effective_status"] = (
                    str(my_rec["status"]) if my_rec is not None else agg_status
                )
                mh["has_change_bundle"] = bool(
                    (mh.get("intent") or {}).get("change_bundle")
                )
            placeholders = ",".join("?" for _ in matched_ids)
            reply_rows = db.execute(
                f"""SELECT hr.*, COALESCE(mp.display_name, '') AS author_display_name
                    FROM handoff_replies hr
                    LEFT JOIN member_profiles mp
                      ON mp.team_id = hr.team_id AND mp.user_id = hr.author_user_id
                    WHERE hr.team_id=? AND hr.handoff_id IN ({placeholders})
                    ORDER BY hr.created_at ASC, hr.rowid ASC, hr.reply_id ASC""",
                (principal.team_id, *sorted(matched_ids)),
            ).fetchall()
        replies = [self._format_reply_row(r, can_access_artifact) for r in reply_rows]
        return {
            "status": "ok",
            "thread_id": target_thread_id,
            "handoffs": matched_handoffs,
            "replies": replies,
            "handoff_count": len(matched_handoffs),
            "reply_count": len(replies),
        }

    @staticmethod
    def _format_reply_row(
        row: Mapping[str, Any],
        can_access_artifact: Callable[[dict[str, Any]], bool],
    ) -> dict[str, Any]:
        payload = json.loads(row["payload_json"])
        artifacts = payload.get("artifacts", [])
        if artifacts:
            payload["artifacts"] = [
                item for item in artifacts if can_access_artifact(item["exact_selector"])
            ]
        return {
            **payload,
            "thread_id": str(row["thread_id"]),
            "author_user_id": str(row["author_user_id"]),
            "author_display_name": str(row["author_display_name"] or ""),
            "created_at": str(row["created_at"]),
        }

    def _has_current_access(
        self, principal: AuthenticatedPrincipal, row: Mapping[str, Any]
    ) -> bool:
        scope = self.scopes.get_governed_scope(row["scope_ref"])
        if scope is None:
            return False
        try:
            self.scopes.authorize_governed_scope(
                principal, scope.scope_ref, "read", scope.acl_version, row["lifecycle_epoch"]
            )
        except (GovernanceAuthorizationError, GovernanceConflictError):
            return False
        return True

    @staticmethod
    def _receipt(
        row: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
        encoded: str,
        scope_ref: str,
        lifecycle_epoch: int,
    ) -> dict[str, Any]:
        if row["team_id"] != principal.team_id or row["owner_user_id"] != principal.user_id:
            raise GovernanceAuthorizationError("work_handoff_id_unavailable")
        if (
            row["snapshot_json"] != encoded or row["scope_ref"] != scope_ref
            or row["lifecycle_epoch"] != lifecycle_epoch
        ):
            raise GovernanceConflictError("work_handoff_id_conflict")
        return {"status": "ok", "handoff_id": row["handoff_id"], "handoff_status": "delivered"}

    def has_user_profile(self, user_id: str) -> bool:
        uid = str(user_id or "").strip()
        if not uid:
            return False
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT 1 FROM member_profiles WHERE user_id=? LIMIT 1",
                (uid,),
            ).fetchone()
            return row is not None

    def count_user_records(self, user_id: str) -> dict[str, int]:
        uid = str(user_id or "").strip()
        if not uid:
            return {"sent_handoffs": 0, "received_handoffs": 0, "replies": 0}
        with closing(open_runtime_sqlite(self.db_path)) as db:
            sent = int(db.execute("SELECT COUNT(*) FROM handoffs WHERE owner_user_id=?", (uid,)).fetchone()[0])
            rec = int(db.execute("SELECT COUNT(*) FROM handoff_recipients WHERE user_id=?", (uid,)).fetchone()[0])
            rep = int(db.execute("SELECT COUNT(*) FROM handoff_replies WHERE author_user_id=?", (uid,)).fetchone()[0])
        return {"sent_handoffs": sent, "received_handoffs": rec, "replies": rep}

    def migrate_user(self, old_user_id: str, new_user_id: str) -> dict[str, int]:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return {"handoffs": 0, "recipients": 0, "replies": 0, "profiles": 0}
        counts = {"handoffs": 0, "recipients": 0, "replies": 0, "profiles": 0}
        with runtime_sqlite_transaction(self.db_path, foreign_keys=True) as db:
            # 1. handoffs (owner_user_id + snapshot_json owner/recipient refs)
            rows = db.execute(
                "SELECT handoff_id, owner_user_id, snapshot_json FROM handoffs"
            ).fetchall()
            for row in rows:
                hid = str(row["handoff_id"])
                owner = str(row["owner_user_id"])
                raw_snap = str(row["snapshot_json"])
                changed = False
                next_owner = new_id if owner == old_id else owner
                if next_owner != owner:
                    changed = True
                next_snap_str = raw_snap
                if old_id in raw_snap:
                    try:
                        snap = json.loads(raw_snap)
                        if isinstance(snap, dict):
                            if snap.get("owner_user_id") == old_id:
                                snap["owner_user_id"] = new_id
                                changed = True
                            intent = snap.get("intent")
                            if isinstance(intent, dict):
                                if intent.get("owner_user_id") == old_id:
                                    intent["owner_user_id"] = new_id
                                    changed = True
                                recs = intent.get("recipients")
                                if isinstance(recs, list):
                                    for r in recs:
                                        if isinstance(r, dict) and r.get("kind") == "user" and r.get("ref") == old_id:
                                            r["ref"] = new_id
                                            changed = True
                            next_snap_str = json.dumps(snap, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
                    except ValueError:
                        pass
                if changed:
                    db.execute(
                        "UPDATE handoffs SET owner_user_id=?, snapshot_json=? WHERE handoff_id=?",
                        (next_owner, next_snap_str, hid),
                    )
                    counts["handoffs"] += 1

            # 2. handoff_recipients
            rec_rows = db.execute(
                "SELECT handoff_id, team_id FROM handoff_recipients WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for row in rec_rows:
                db.execute(
                    "INSERT OR IGNORE INTO handoff_recipients(handoff_id, team_id, user_id) VALUES (?, ?, ?)",
                    (row["handoff_id"], row["team_id"], new_id),
                )
                counts["recipients"] += 1
            if rec_rows:
                db.execute("DELETE FROM handoff_recipients WHERE user_id=?", (old_id,))

            # 3. handoff_recipient_status
            st_rows = db.execute(
                "SELECT handoff_id, team_id, status, note, updated_at FROM handoff_recipient_status WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for row in st_rows:
                db.execute(
                    "INSERT OR REPLACE INTO handoff_recipient_status(handoff_id, team_id, user_id, status, note, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (row["handoff_id"], row["team_id"], new_id, row["status"], row["note"], row["updated_at"]),
                )
            if st_rows:
                db.execute("DELETE FROM handoff_recipient_status WHERE user_id=?", (old_id,))

            # 3b. handoff_user_archive
            arch_rows = db.execute(
                "SELECT handoff_id, team_id, archived_at FROM handoff_user_archive WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for row in arch_rows:
                db.execute(
                    "INSERT OR REPLACE INTO handoff_user_archive(handoff_id, team_id, user_id, archived_at) "
                    "VALUES (?, ?, ?, ?)",
                    (row["handoff_id"], row["team_id"], new_id, row["archived_at"]),
                )
            if arch_rows:
                db.execute("DELETE FROM handoff_user_archive WHERE user_id=?", (old_id,))

            # 4. handoff_replies
            cur = db.execute(
                "UPDATE handoff_replies SET author_user_id=? WHERE author_user_id=?",
                (new_id, old_id),
            )
            counts["replies"] = int(cur.rowcount or 0)

            # 5. member_profiles & handoff_display_names
            prof_rows = db.execute(
                "SELECT team_id, display_name, job_title FROM member_profiles WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for row in prof_rows:
                db.execute(
                    "INSERT OR REPLACE INTO member_profiles(team_id, user_id, display_name, job_title) VALUES (?, ?, ?, ?)",
                    (row["team_id"], new_id, row["display_name"], row["job_title"]),
                )
                counts["profiles"] += 1
            if prof_rows:
                db.execute("DELETE FROM member_profiles WHERE user_id=?", (old_id,))

            dn_rows = db.execute(
                "SELECT team_id, normalized_name FROM handoff_display_names WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for row in dn_rows:
                db.execute(
                    "INSERT OR REPLACE INTO handoff_display_names(team_id, user_id, normalized_name) VALUES (?, ?, ?)",
                    (row["team_id"], new_id, row["normalized_name"]),
                )
            if dn_rows:
                db.execute("DELETE FROM handoff_display_names WHERE user_id=?", (old_id,))

        return counts
