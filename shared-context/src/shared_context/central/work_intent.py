from __future__ import annotations

import json
import hashlib
import tempfile
import time
from contextlib import closing
from pathlib import Path
from typing import Any, BinaryIO, Callable, Mapping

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
    normalize_recipients,
    normalize_work_intent_payload,
    work_handoff_display_name,
    work_intent_id,
)


class CentralWorkHandoffs:
    def __init__(self, db_path: Path, scopes: GovernedScopeDirectory):
        self.db_path = db_path
        self.scopes = scopes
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
        if not isinstance(names, list) or not 1 <= len(names) <= 16:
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

    def inbox(self, principal: AuthenticatedPrincipal, limit: int, *, include_workspace: bool = False) -> dict[str, Any]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("work_handoff_limit_invalid")
        items = []
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT handoffs.*,
                          COALESCE(hrs.status, 'pending') AS recipient_status,
                          COALESCE(hrs.note, '') AS recipient_note,
                          COALESCE(hrs.updated_at, '') AS recipient_updated_at
                   FROM handoff_recipients
                   JOIN handoffs USING(handoff_id)
                   LEFT JOIN handoff_recipient_status hrs
                     ON hrs.handoff_id = handoffs.handoff_id
                    AND hrs.user_id = handoff_recipients.user_id
                   WHERE handoff_recipients.team_id=? AND handoff_recipients.user_id=?
                   ORDER BY handoffs.created_at DESC, handoffs.handoff_id DESC""",
                (principal.team_id, principal.user_id),
            )
            for row in rows:
                if not self._has_current_access(principal, row):
                    continue
                snapshot = json.loads(row["snapshot_json"])
                intent = snapshot["intent"]
                items.append({
                    **({"workspace_id": snapshot["workspace_id"]} if include_workspace else {}),
                    "handoff_id": row["handoff_id"],
                    "intent_id": snapshot["intent_id"],
                    "intent_revision": snapshot["intent_revision"],
                    "sender_user_id": row["owner_user_id"],
                    "created_at": row["created_at"],
                    "title": intent["title"],
                    "intent_type": intent["intent_type"],
                    "next_action": intent["next_action"],
                    "recipient_status": str(row["recipient_status"] or "pending"),
                    "recipient_note": str(row["recipient_note"] or ""),
                    "recipient_updated_at": str(row["recipient_updated_at"] or ""),
                })
                if len(items) == limit:
                    break
        return {"status": "ok", "items": items, "count": len(items)}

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
                          COALESCE(hrs.updated_at, '') AS recipient_updated_at
                   FROM handoffs
                   LEFT JOIN handoff_recipient_status hrs
                     ON hrs.handoff_id = handoffs.handoff_id
                    AND hrs.user_id = ?
                   WHERE handoffs.handoff_id=? AND handoffs.team_id=?
                   AND (handoffs.owner_user_id=? OR EXISTS(
                       SELECT 1 FROM handoff_recipients
                       WHERE handoff_recipients.handoff_id=handoffs.handoff_id AND user_id=?
                   ))""",
                (principal.user_id, handoff_id, principal.team_id, principal.user_id, principal.user_id),
            ).fetchone()
        if row is None or not self._has_current_access(principal, row):
            return {"status": "not_found", "reason": "work_handoff_not_found"}
        snapshot = json.loads(row["snapshot_json"])
        artifacts = snapshot["intent"]["artifacts"]
        visible = [item for item in artifacts if can_access_artifact(item["exact_selector"])]
        snapshot["intent"]["artifacts"] = visible
        return {
            "status": "ok",
            **snapshot,
            "sender_user_id": row["owner_user_id"],
            "created_at": row["created_at"],
            "recipient_status": str(row["recipient_status"] or "pending"),
            "recipient_note": str(row["recipient_note"] or ""),
            "recipient_updated_at": str(row["recipient_updated_at"] or ""),
            "unavailable_artifact_count": len(artifacts) - len(visible),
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
