from __future__ import annotations

import json
import sqlite3
from contextlib import closing
from pathlib import Path
from typing import Any, Callable, Mapping

from ..contracts.paths import ContextPaths
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
    sqlite_schema_statements,
)
from ..contracts.utils import now_iso, sha256_text, stable_id
from ..contracts.work_intent import (
    WORK_INTENT_ATTACHMENT_ROLES,
    WORK_INTENT_MAX_BYTES,
    WORK_INTENT_STATUSES,
    normalize_recipients,
    normalize_work_intent_payload,
    work_intent_id,
)


WORK_INTENT_SCHEMA_VERSION = "work_intent.v1"


class WorkIntentService:
    """Persist drafts and freeze each handoff in the same transaction."""

    def __init__(self, paths: ContextPaths):
        self.db_path = paths.runtime / "work-intents" / "state.db"
        initialize_runtime_sqlite(
            self.db_path,
            schema_statements=sqlite_schema_statements(
                """
                CREATE TABLE IF NOT EXISTS work_intent_meta(
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_intents(
                    intent_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    workspace_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS work_intents_owner_status
                    ON work_intents(owner_user_id, status, updated_at);
                CREATE TABLE IF NOT EXISTS work_intent_commands(
                    command_id TEXT PRIMARY KEY,
                    intent_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS work_intent_handoffs(
                    handoff_id TEXT PRIMARY KEY,
                    intent_id TEXT NOT NULL,
                    intent_revision INTEGER NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    failure_reason TEXT NOT NULL DEFAULT '',
                    snapshot_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS work_intent_handoffs_recipient
                    ON work_intent_handoffs(owner_user_id, status, updated_at);
                """
            ),
            meta_table="work_intent_meta",
            schema_version=WORK_INTENT_SCHEMA_VERSION,
            reset_required_error="work_intent_schema_reset_required",
        )

    def media_root(self, owner_user_id: str) -> Path:
        return self.db_path.parent / "media-outgoing" / stable_id("owner", owner_user_id)

    def create_or_update(
        self,
        *,
        command_id: str,
        owner_user_id: str,
        payload: Mapping[str, Any],
        intent_id: str = "",
        expected_revision: int = 0,
        demo_paths: list[str] | None = None,
        evidence_paths: list[dict[str, str]] | None = None,
        extra_media: list[dict[str, Any]] | None = None,
        resolve_attachments: Callable[
            [list[dict[str, str]]], tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]
        ] | None = None,
    ) -> dict[str, Any]:
        work_intent_id(command_id)
        if intent_id:
            work_intent_id(intent_id)
        if bool(intent_id) != (expected_revision > 0):
            raise ValueError("work_intent_update_requires_exact_revision")
        if "media" in payload:
            raise ValueError("work_intent_media_requires_local_path")
        normalized = normalize_work_intent_payload(
            payload,
            owner_user_id=owner_user_id,
            workspace_id=str(payload.get("workspace_id", "")),
        )
        demos = [] if demo_paths is None else demo_paths
        if not isinstance(demos, list) or len(demos) > 8 or any(
            not isinstance(path, str) or not 1 <= len(path.strip()) <= 1024 for path in demos
        ):
            raise ValueError("work_intent_demo_paths_invalid")
        evidence = [] if evidence_paths is None else evidence_paths
        if not isinstance(evidence, list) or len(evidence) > 8 or any(
            not isinstance(item, dict) or set(item) != {"path", "role"}
            or not isinstance(item["path"], str) or not 1 <= len(item["path"].strip()) <= 1024
            or item["role"] not in WORK_INTENT_ATTACHMENT_ROLES
            for item in evidence
        ):
            raise ValueError("work_intent_evidence_paths_invalid")
        if len(demos) + len(evidence) > 8:
            raise ValueError("work_intent_attachment_paths_limit")
        staged_extra_media = list(extra_media or [])
        command_payload = ["upsert", owner_user_id, intent_id, expected_revision, normalized, demos]
        if evidence:
            command_payload.append(evidence)
        if staged_extra_media:
            command_payload.append(staged_extra_media)
        payload_hash = sha256_text(_json(command_payload))
        with closing(open_runtime_sqlite(self.db_path)) as db:
            replay = self._command_replay(db, command_id, payload_hash)
        if replay is not None:
            return replay
        if normalized["intent_type"] == "bug_diagnosis" and any(
            item["status"] not in {"confirmed", "demo_observed"}
            for section in normalized["sections"] if section["kind"] == "reproduction"
            for item in section["items"]
        ):
            raise ValueError("work_intent_reproduction_requires_observation")
        paths = [{"path": path, "role": "demo"} for path in demos] + evidence
        unresolved = list(range(len(paths)))
        merged_media: list[dict[str, Any]] = []
        if paths and resolve_attachments is not None:
            attachments, media, unresolved = resolve_attachments(paths)
            merged_media.extend(media)
            for item in attachments:
                if not any(
                    existing["exact_selector"] == item["exact_selector"]
                    for existing in normalized["artifacts"]
                ):
                    normalized["artifacts"].append(item)
        if staged_extra_media:
            seen_ids = {str(item.get("media_id") or "") for item in merged_media}
            for item in staged_extra_media:
                mid = str(item.get("media_id") or "")
                if mid and mid not in seen_ids:
                    seen_ids.add(mid)
                    merged_media.append(item)
        if merged_media or (paths and resolve_attachments is not None):
            if merged_media:
                normalized["media"] = merged_media
            normalized = normalize_work_intent_payload(
                normalized, owner_user_id=owner_user_id, workspace_id=normalized["workspace_id"]
            )
        if len(_json(normalized).encode("utf-8")) > WORK_INTENT_MAX_BYTES:
            raise ValueError("work_intent_payload_too_large")
        with runtime_sqlite_transaction(self.db_path) as db:
            replay = self._command_replay(db, command_id, payload_hash)
            if replay is not None:
                return replay
            existing = (
                db.execute(
                    "SELECT * FROM work_intents WHERE intent_id=?",
                    (intent_id,),
                ).fetchone()
                if intent_id
                else None
            )
            if existing is not None:
                if str(existing["owner_user_id"]) != owner_user_id:
                    raise FileNotFoundError("work_intent_not_found")
                if existing["workspace_id"] != normalized["workspace_id"]:
                    raise ValueError("work_intent_workspace_conflict")
                if int(existing["revision"]) != expected_revision:
                    raise RuntimeError("work_intent_revision_conflict")
                next_revision = int(existing["revision"]) + 1
                intent_id = str(existing["intent_id"])
                status = "intent_structured"
                created_at = str(existing["created_at"])
            else:
                if intent_id:
                    raise FileNotFoundError("work_intent_not_found")
                intent_id = stable_id(
                    "work-intent",
                    f"{owner_user_id}:{command_id}",
                )
                next_revision = 1
                status = "intent_structured"
                created_at = now_iso()
            updated_at = now_iso()
            db.execute(
                """
                INSERT INTO work_intents(
                    intent_id, owner_user_id, workspace_id, status, revision,
                    payload_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?)
                ON CONFLICT(intent_id) DO UPDATE SET
                    workspace_id=excluded.workspace_id,
                    status=excluded.status,
                    revision=excluded.revision,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    intent_id,
                    owner_user_id,
                    normalized["workspace_id"],
                    status,
                    next_revision,
                    _json(normalized),
                    created_at,
                    updated_at,
                ),
            )
            result = self._public_intent(
                intent_id,
                owner_user_id,
                normalized["workspace_id"],
                status,
                next_revision,
                normalized,
                created_at,
                updated_at,
            )
            result["unresolved_demo_indices"] = [index for index in unresolved if index < len(demos)]
            if evidence:
                result["unresolved_evidence_indices"] = [
                    index - len(demos) for index in unresolved if index >= len(demos)
                ]
            db.execute(
                """
                INSERT INTO work_intent_commands(
                    command_id, intent_id, operation, payload_hash, result_json, created_at
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    command_id,
                    intent_id,
                    "upsert",
                    payload_hash,
                    _json(result),
                    updated_at,
                ),
            )
            return result

    def handoff(
        self,
        *,
        command_id: str,
        owner_user_id: str,
        intent_id: str,
        recipients: Any,
        expected_revision: int = 0,
        next_action: str = "",
        resolve_recipients: Callable[[list[dict[str, str]]], list[dict[str, str]]] | None = None,
    ) -> dict[str, Any]:
        work_intent_id(command_id)
        work_intent_id(intent_id)
        if expected_revision < 1:
            raise ValueError("work_intent_handoff_requires_exact_revision")
        requested_recipients = normalize_recipients(recipients)
        if not requested_recipients:
            raise ValueError("work_intent_handoff_recipient_required")
        if len(next_action) > 1600:
            raise ValueError("work_intent_next_action_invalid")
        payload_hash = sha256_text(_json(
            ["handoff", owner_user_id, intent_id, expected_revision, next_action, requested_recipients]
        ))
        with closing(open_runtime_sqlite(self.db_path)) as db:
            replay = self._command_replay(db, command_id, payload_hash)
            if replay is not None:
                return replay
        if resolve_recipients is not None:
            resolved_recipients = normalize_recipients(resolve_recipients(requested_recipients))
        else:
            resolved_recipients = requested_recipients
        if not resolved_recipients or any(item["kind"] != "user" for item in resolved_recipients):
            raise ValueError("work_handoff_requires_named_users")
        with runtime_sqlite_transaction(self.db_path) as db:
            replay = self._command_replay(db, command_id, payload_hash)
            if replay is not None:
                return replay
            row = db.execute(
                "SELECT * FROM work_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
            if row is None:
                raise FileNotFoundError("work_intent_not_found")
            if str(row["owner_user_id"]) != owner_user_id:
                raise FileNotFoundError("work_intent_not_found")
            payload = json.loads(str(row["payload_json"]))
            current_revision = int(row["revision"])
            if current_revision != expected_revision:
                raise RuntimeError("work_intent_revision_conflict")
            updated_at = now_iso()
            if next_action:
                payload["next_action"] = next_action
                payload = normalize_work_intent_payload(
                    payload, owner_user_id=owner_user_id, workspace_id=row["workspace_id"],
                )
            if not payload["next_action"]:
                if payload.get("intent_type") == "general_intent" and payload.get("goal"):
                    payload["next_action"] = str(payload["goal"])[:1600]
                else:
                    raise ValueError("work_intent_next_action_required")
            handoff_id = stable_id(
                "work-handoff",
                f"{intent_id}:{current_revision}:{command_id}",
            )
            snapshot = {
                "handoff_id": handoff_id,
                "intent_id": intent_id,
                "intent_revision": current_revision,
                "workspace_id": row["workspace_id"],
                "intent": payload,
                "recipients": resolved_recipients,
            }
            encoded_snapshot = _json(snapshot)
            if len(encoded_snapshot.encode("utf-8")) > WORK_INTENT_MAX_BYTES:
                raise ValueError("work_handoff_snapshot_too_large")
            db.execute(
                """
                INSERT INTO work_intent_handoffs(
                    handoff_id, intent_id, intent_revision, owner_user_id,
                    status, snapshot_json, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?)
                """,
                (
                    handoff_id,
                    intent_id,
                    current_revision,
                    owner_user_id,
                    "pending",
                    encoded_snapshot,
                    updated_at,
                    updated_at,
                ),
            )
            result = {
                "status": "ok",
                "handoff_id": handoff_id,
                "intent_id": intent_id,
                "intent_revision": current_revision,
                "handoff_status": "pending",
            }
            db.execute(
                """
                INSERT INTO work_intent_commands(
                    command_id, intent_id, operation, payload_hash, result_json, created_at
                ) VALUES(?,?,?,?,?,?)
                """,
                (
                    command_id,
                    intent_id,
                    "handoff",
                    payload_hash,
                    _json(result),
                    updated_at,
                ),
            )
        return result

    def handoff_record(self, owner_user_id: str, handoff_id: str) -> dict[str, Any]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                """SELECT status, failure_reason, snapshot_json FROM work_intent_handoffs
                   WHERE owner_user_id=? AND handoff_id=?""",
                (owner_user_id, handoff_id),
            ).fetchone()
        if row is None:
            raise FileNotFoundError("work_intent_handoff_not_found")
        return {
            "handoff_status": row["status"],
            "reason": row["failure_reason"],
            "snapshot": json.loads(row["snapshot_json"]),
        }

    def pending_handoffs(self, owner_user_id: str) -> list[str]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            return [
                row["handoff_id"]
                for row in db.execute(
                    """SELECT handoff_id FROM work_intent_handoffs WHERE owner_user_id=?
                       AND status='pending' ORDER BY updated_at, handoff_id LIMIT 4""",
                    (owner_user_id,),
                )
            ]

    def record_delivery(self, owner_user_id: str, handoff_id: str, status: str, reason: str = "") -> None:
        updated_at = now_iso()
        with runtime_sqlite_transaction(self.db_path) as db:
            current = db.execute(
                """SELECT intent_id, intent_revision FROM work_intent_handoffs
                   WHERE owner_user_id=? AND handoff_id=? AND status='pending'""",
                (owner_user_id, handoff_id),
            ).fetchone()
            if current is None:
                return
            db.execute(
                """UPDATE work_intent_handoffs SET status=?, failure_reason=?, updated_at=?
                   WHERE handoff_id=?""",
                (status, reason, updated_at, handoff_id),
            )
            if status == "delivered":
                db.execute(
                    """UPDATE work_intents SET status='handed_off', updated_at=?
                       WHERE intent_id=? AND revision=?""",
                    (updated_at, current["intent_id"], current["intent_revision"]),
                )

    def get(self, *, owner_user_id: str, intent_id: str) -> dict[str, Any]:
        with closing(open_runtime_sqlite(self.db_path)) as db:
            row = db.execute(
                "SELECT * FROM work_intents WHERE intent_id=?",
                (intent_id,),
            ).fetchone()
        if row is None:
            raise FileNotFoundError("work_intent_not_found")
        if str(row["owner_user_id"]) != owner_user_id:
            raise FileNotFoundError("work_intent_not_found")
        return self._public_row(row)

    def list(
        self,
        *,
        owner_user_id: str,
        statuses: list[str] | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        safe_limit = max(1, min(int(limit), 50))
        allowed = statuses or []
        if set(allowed) - set(WORK_INTENT_STATUSES):
            raise ValueError("work_intent_status_filter_invalid")
        with closing(open_runtime_sqlite(self.db_path)) as db:
            if allowed:
                placeholders = ",".join("?" for _ in allowed)
                rows = db.execute(
                    f"""SELECT * FROM work_intents
                        WHERE owner_user_id=? AND status IN ({placeholders})
                        ORDER BY updated_at DESC LIMIT ?""",
                    (owner_user_id, *allowed, safe_limit),
                ).fetchall()
            else:
                rows = db.execute(
                    """SELECT * FROM work_intents
                       WHERE owner_user_id=? ORDER BY updated_at DESC LIMIT ?""",
                    (owner_user_id, safe_limit),
                ).fetchall()
        return {
            "status": "ok",
            "items": [self._public_row(row, brief=True) for row in rows],
            "count": len(rows),
        }

    @staticmethod
    def _command_replay(
        db: sqlite3.Connection,
        command_id: str,
        payload_hash: str,
    ) -> dict[str, Any] | None:
        row = db.execute(
            "SELECT payload_hash, result_json FROM work_intent_commands WHERE command_id=?",
            (command_id,),
        ).fetchone()
        if row is None:
            return None
        if str(row["payload_hash"]) != payload_hash:
            raise RuntimeError("work_intent_command_conflict")
        return json.loads(str(row["result_json"]))

    def _public_row(self, row: sqlite3.Row, *, brief: bool = False) -> dict[str, Any]:
        return self._public_intent(
            str(row["intent_id"]),
            str(row["owner_user_id"]),
            str(row["workspace_id"]),
            str(row["status"]),
            int(row["revision"]),
            json.loads(str(row["payload_json"])),
            str(row["created_at"]),
            str(row["updated_at"]),
            brief=brief,
        )

    @staticmethod
    def _public_intent(
        intent_id: str,
        owner_user_id: str,
        workspace_id: str,
        status: str,
        revision: int,
        payload: dict[str, Any],
        created_at: str,
        updated_at: str,
        *,
        brief: bool = False,
    ) -> dict[str, Any]:
        value = {
            "status": "ok",
            "intent_id": intent_id,
            "owner_user_id": owner_user_id,
            "workspace_id": workspace_id,
            "intent_type": payload["intent_type"],
            "title": payload["title"],
            "problem": payload["problem"],
            "goal": payload["goal"],
            "status_value": status,
            "revision": revision,
            "next_action": payload.get("next_action", ""),
            "collaboration_mode": payload.get("collaboration_mode", "handoff"),
            "open_questions": payload.get("open_questions", []),
            "acceptance_criteria": payload.get("acceptance_criteria", []),
            "created_at": created_at,
            "updated_at": updated_at,
        }
        if payload.get("thread_id"):
            value["thread_id"] = payload["thread_id"]
        if not brief:
            value["intent"] = payload
        return value

def _json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
