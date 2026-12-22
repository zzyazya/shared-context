from __future__ import annotations

from contextlib import closing
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from ..contracts.utils import now_iso


FEEDBACK_SCHEMA_VERSION = "resource_feedback.v1"
VALID_FEEDBACK_VOTES = frozenset({"helpful", "outdated", "inaccurate", ""})


class CentralFeedbackStore:
    """SQLite WAL store for resource quality votes, curation flags, and usage signals."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        initialize_runtime_sqlite(
            self.db_path,
            meta_table="feedback_meta",
            schema_version=FEEDBACK_SCHEMA_VERSION,
            reset_required_error="feedback_schema_reset_required",
            schema_statements=(
                "CREATE TABLE IF NOT EXISTS feedback_meta(key TEXT PRIMARY KEY, value TEXT NOT NULL)",
                """CREATE TABLE IF NOT EXISTS resource_feedback(
                    resource_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    user_id TEXT NOT NULL,
                    vote TEXT NOT NULL,
                    note TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(resource_id, team_id, user_id)
                )""",
                """CREATE INDEX IF NOT EXISTS resource_feedback_lookup
                   ON resource_feedback(team_id, resource_id)""",
                """CREATE TABLE IF NOT EXISTS resource_curation(
                    resource_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    archived INTEGER NOT NULL DEFAULT 0,
                    pinned INTEGER NOT NULL DEFAULT 0,
                    summary_override TEXT NOT NULL DEFAULT '',
                    updated_by TEXT NOT NULL DEFAULT '',
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(resource_id, team_id)
                )""",
                """CREATE TABLE IF NOT EXISTS resource_usage(
                    resource_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    last_used_at TEXT NOT NULL,
                    PRIMARY KEY(resource_id, team_id)
                )""",
            ),
        )

    def record_vote(
        self,
        *,
        team_id: str,
        user_id: str,
        resource_id: str,
        vote: str,
        note: str = "",
    ) -> dict[str, Any]:
        return self.apply_feedback(team_id=team_id, user_id=user_id, resource_id=resource_id, vote=vote, note=note)

    def set_curation(
        self,
        *,
        team_id: str,
        actor_user_id: str,
        resource_id: str,
        archived: bool | None = None,
        pinned: bool | None = None,
        summary_override: str | None = None,
    ) -> dict[str, Any]:
        return self.apply_feedback(
            team_id=team_id, user_id=actor_user_id, resource_id=resource_id,
            archived=archived, pinned=pinned, summary_override=summary_override,
        )

    def apply_feedback(
        self,
        *,
        team_id: str,
        user_id: str,
        resource_id: str,
        vote: str | None = None,
        note: str = "",
        archived: bool | None = None,
        pinned: bool | None = None,
        summary_override: str | None = None,
    ) -> dict[str, Any]:
        rid = str(resource_id or "").strip()
        tid = str(team_id or "").strip()
        uid = str(user_id or "").strip()
        normalized_vote = str(vote or "").strip().lower()
        if not rid or not tid or not uid:
            raise ValueError("feedback_identity_or_resource_required")
        if normalized_vote not in VALID_FEEDBACK_VOTES:
            raise ValueError("feedback_vote_invalid")
        cleaned_note = str(note or "").strip()[:500]
        updated_at = now_iso()

        with runtime_sqlite_transaction(self.db_path) as db:
            if vote is not None and not normalized_vote:
                db.execute(
                    "DELETE FROM resource_feedback WHERE resource_id=? AND team_id=? AND user_id=?",
                    (rid, tid, uid),
                )
            elif normalized_vote:
                db.execute(
                    """INSERT INTO resource_feedback(resource_id, team_id, user_id, vote, note, updated_at)
                       VALUES(?,?,?,?,?,?)
                       ON CONFLICT(resource_id, team_id, user_id) DO UPDATE SET
                           vote=excluded.vote,
                           note=excluded.note,
                           updated_at=excluded.updated_at""",
                    (rid, tid, uid, normalized_vote, cleaned_note, updated_at),
                )

            if archived is not None or pinned is not None or summary_override is not None:
                summary = None if summary_override is None else str(summary_override).strip()[:1600]
                db.execute(
                    """INSERT INTO resource_curation(
                           resource_id, team_id, archived, pinned, summary_override, updated_by, updated_at
                       ) VALUES(?1,?2,COALESCE(?3,0),COALESCE(?4,0),COALESCE(?5,''),?6,?7)
                       ON CONFLICT(resource_id, team_id) DO UPDATE SET
                           archived=COALESCE(?3,resource_curation.archived),
                           pinned=COALESCE(?4,resource_curation.pinned),
                           summary_override=COALESCE(?5,resource_curation.summary_override),
                           updated_by=excluded.updated_by,
                           updated_at=excluded.updated_at""",
                    (rid, tid, archived, pinned, summary, uid, updated_at),
                )

        signals = self.get_signals(tid, [rid], viewer_user_id=uid).get(rid, self._empty_signal())
        return {
            "status": "ok",
            "resource_id": rid,
            **({"vote": normalized_vote} if vote is not None else {}),
            "signals": signals,
        }

    def record_usage(self, team_id: str, resource_ids: Sequence[str]) -> None:
        tid = str(team_id or "").strip()
        unique_ids = sorted({str(rid).strip() for rid in resource_ids if str(rid).strip()})
        if not tid or not unique_ids:
            return
        stamp = now_iso()
        with runtime_sqlite_transaction(self.db_path) as db:
            for rid in unique_ids:
                db.execute(
                    """INSERT INTO resource_usage(resource_id, team_id, hit_count, last_used_at)
                       VALUES(?,?,1,?)
                       ON CONFLICT(resource_id, team_id) DO UPDATE SET
                           hit_count=resource_usage.hit_count + 1,
                           last_used_at=excluded.last_used_at""",
                    (rid, tid, stamp),
                )

    @staticmethod
    def _empty_signal() -> dict[str, Any]:
        return {
            "helpful": 0,
            "outdated": 0,
            "inaccurate": 0,
            "archived": False,
            "pinned": False,
            "summary_override": "",
            "hit_count": 0,
            "viewer_vote": "",
        }

    def get_signals(
        self,
        team_id: str,
        resource_ids: Sequence[str],
        *,
        viewer_user_id: str = "",
    ) -> dict[str, dict[str, Any]]:
        tid = str(team_id or "").strip()
        unique_ids = [str(rid).strip() for rid in dict.fromkeys(resource_ids) if str(rid).strip()]
        if not tid or not unique_ids:
            return {}
        out: dict[str, dict[str, Any]] = {rid: self._empty_signal() for rid in unique_ids}
        marks = ",".join("?" for _ in unique_ids)
        params = (tid, *unique_ids)

        with closing(open_runtime_sqlite(self.db_path)) as db:
            for row in db.execute(
                f"""SELECT resource_id, vote, COUNT(*) AS cnt
                    FROM resource_feedback
                    WHERE team_id=? AND resource_id IN ({marks})
                    GROUP BY resource_id, vote""",
                params,
            ):
                rid = str(row["resource_id"])
                vote = str(row["vote"])
                if rid in out and vote in {"helpful", "outdated", "inaccurate"}:
                    out[rid][vote] = int(row["cnt"])

            if viewer_user_id:
                for row in db.execute(
                    f"""SELECT resource_id, vote
                        FROM resource_feedback
                        WHERE team_id=? AND user_id=? AND resource_id IN ({marks})""",
                    (tid, viewer_user_id, *unique_ids),
                ):
                    rid = str(row["resource_id"])
                    if rid in out:
                        out[rid]["viewer_vote"] = str(row["vote"])

            for row in db.execute(
                f"""SELECT resource_id, archived, pinned, summary_override
                    FROM resource_curation
                    WHERE team_id=? AND resource_id IN ({marks})""",
                params,
            ):
                rid = str(row["resource_id"])
                if rid in out:
                    out[rid]["archived"] = bool(row["archived"])
                    out[rid]["pinned"] = bool(row["pinned"])
                    out[rid]["summary_override"] = str(row["summary_override"] or "")

            for row in db.execute(
                f"""SELECT resource_id, hit_count
                    FROM resource_usage
                    WHERE team_id=? AND resource_id IN ({marks})""",
                params,
            ):
                rid = str(row["resource_id"])
                if rid in out:
                    out[rid]["hit_count"] = int(row["hit_count"])

        return out

    @staticmethod
    def score_multiplier(signal: Mapping[str, Any] | None) -> float:
        if not signal:
            return 1.0
        helpful = min(5, max(0, int(signal.get("helpful") or 0)))
        outdated = min(3, max(0, int(signal.get("outdated") or 0)))
        inaccurate = min(3, max(0, int(signal.get("inaccurate") or 0)))
        pinned = bool(signal.get("pinned"))
        archived = bool(signal.get("archived"))

        mult = 1.0 + (0.08 * helpful) + (0.25 if pinned else 0.0)
        mult -= (0.22 * outdated) + (0.30 * inaccurate)
        if archived:
            mult *= 0.35
        return round(max(0.15, min(1.75, mult)), 4)

    def summary_stats(self, team_id: str) -> dict[str, int]:
        tid = str(team_id or "").strip()
        if not tid:
            return {"votes": 0, "helpful": 0, "outdated": 0, "inaccurate": 0, "archived": 0, "pinned": 0}
        with closing(open_runtime_sqlite(self.db_path)) as db:
            votes = {
                str(row["vote"]): int(row["cnt"])
                for row in db.execute(
                    "SELECT vote, COUNT(*) AS cnt FROM resource_feedback WHERE team_id=? GROUP BY vote",
                    (tid,),
                )
            }
            curation = db.execute(
                "SELECT COALESCE(SUM(archived),0) AS archived, COALESCE(SUM(pinned),0) AS pinned FROM resource_curation WHERE team_id=?",
                (tid,),
            ).fetchone()
        return {
            "votes": sum(votes.values()),
            "helpful": votes.get("helpful", 0),
            "outdated": votes.get("outdated", 0),
            "inaccurate": votes.get("inaccurate", 0),
            "archived": int(curation["archived"]) if curation else 0,
            "pinned": int(curation["pinned"]) if curation else 0,
        }
