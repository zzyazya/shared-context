from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta, timezone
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
        # Non-breaking additive table for de-identified cross-member reuse impact.
        with runtime_sqlite_transaction(self.db_path) as db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS resource_reuse_actors(
                    resource_id TEXT NOT NULL,
                    team_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    consumer_user_id TEXT NOT NULL,
                    title TEXT NOT NULL DEFAULT '',
                    resource_kind TEXT NOT NULL DEFAULT 'playbook',
                    reuse_count INTEGER NOT NULL DEFAULT 1,
                    last_used_at TEXT NOT NULL,
                    PRIMARY KEY(resource_id, team_id, consumer_user_id)
                )"""
            )
            db.execute(
                """CREATE INDEX IF NOT EXISTS resource_reuse_owner_lookup
                   ON resource_reuse_actors(team_id, owner_user_id, last_used_at)"""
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

    def record_cross_member_reuse(
        self,
        *,
        team_id: str,
        resource_id: str,
        owner_user_id: str,
        consumer_user_id: str,
        title: str = "",
        resource_kind: str = "playbook",
        debounce_seconds: int = 600,
    ) -> bool:
        """Record bounded de-identified reuse when a teammate reads an owner's asset."""

        tid = str(team_id or "").strip()
        rid = str(resource_id or "").strip()
        owner = str(owner_user_id or "").strip()
        consumer = str(consumer_user_id or "").strip()
        if not (tid and rid and owner and consumer) or owner == consumer:
            return False
        clean_title = " ".join(str(title or "").split()).strip()[:160]
        clean_kind = str(resource_kind or "playbook").strip()[:32] or "playbook"
        now_dt = datetime.now(timezone.utc)
        stamp = now_iso()
        with runtime_sqlite_transaction(self.db_path) as db:
            existing = db.execute(
                """SELECT reuse_count, last_used_at
                   FROM resource_reuse_actors
                   WHERE resource_id=? AND team_id=? AND consumer_user_id=?""",
                (rid, tid, consumer),
            ).fetchone()
            if existing is not None and debounce_seconds > 0:
                raw_last = str(existing["last_used_at"] or "").strip()
                if raw_last:
                    try:
                        prev_dt = datetime.fromisoformat(raw_last.replace("Z", "+00:00"))
                        if prev_dt.tzinfo is None:
                            prev_dt = prev_dt.replace(tzinfo=timezone.utc)
                        if (now_dt - prev_dt).total_seconds() < float(debounce_seconds):
                            return False
                    except ValueError:
                        pass
            db.execute(
                """INSERT INTO resource_reuse_actors(
                       resource_id, team_id, owner_user_id, consumer_user_id,
                       title, resource_kind, reuse_count, last_used_at
                   ) VALUES(?,?,?,?,?,?,1,?)
                   ON CONFLICT(resource_id, team_id, consumer_user_id) DO UPDATE SET
                       owner_user_id=excluded.owner_user_id,
                       title=CASE WHEN excluded.title != '' THEN excluded.title ELSE resource_reuse_actors.title END,
                       resource_kind=excluded.resource_kind,
                       reuse_count=resource_reuse_actors.reuse_count + 1,
                       last_used_at=excluded.last_used_at""",
                (rid, tid, owner, consumer, clean_title, clean_kind, stamp),
            )
            db.execute(
                """INSERT INTO resource_usage(resource_id, team_id, hit_count, last_used_at)
                   VALUES(?,?,1,?)
                   ON CONFLICT(resource_id, team_id) DO UPDATE SET
                       hit_count=resource_usage.hit_count + 1,
                       last_used_at=excluded.last_used_at""",
                (rid, tid, stamp),
            )
        return True

    def owner_impact_summary(
        self,
        *,
        team_id: str,
        owner_user_id: str,
        days: int = 7,
        limit: int = 6,
    ) -> dict[str, Any]:
        """Return aggregated, de-identified team reuse impact for an author."""

        tid = str(team_id or "").strip()
        owner = str(owner_user_id or "").strip()
        window = max(1, min(90, int(days or 7)))
        max_items = max(1, min(20, int(limit or 6)))
        if not tid or not owner:
            return {
                "window_days": window,
                "unique_teammates_helped": 0,
                "total_reuses": 0,
                "top_resources": [],
            }
        cutoff = (datetime.now(timezone.utc) - timedelta(days=window)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with closing(open_runtime_sqlite(self.db_path)) as db:
            rows = db.execute(
                """SELECT resource_id, title, resource_kind, consumer_user_id, reuse_count, last_used_at
                   FROM resource_reuse_actors
                   WHERE team_id=? AND owner_user_id=? AND last_used_at >= ?""",
                (tid, owner, cutoff),
            ).fetchall()
        teammates: set[str] = set()
        total_reuses = 0
        by_res: dict[str, dict[str, Any]] = {}
        for row in rows:
            cid = str(row["consumer_user_id"] or "")
            rid = str(row["resource_id"] or "")
            cnt = int(row["reuse_count"] or 0)
            if cid:
                teammates.add(cid)
            total_reuses += cnt
            entry = by_res.setdefault(
                rid,
                {
                    "resource_id": rid,
                    "title": str(row["title"] or rid),
                    "resource_kind": str(row["resource_kind"] or "playbook"),
                    "_consumers": set(),
                    "reuse_count": 0,
                    "last_used_at": "",
                },
            )
            if row["title"]:
                entry["title"] = str(row["title"])
            if cid:
                entry["_consumers"].add(cid)
            entry["reuse_count"] += cnt
            ts = str(row["last_used_at"] or "")
            if ts > entry["last_used_at"]:
                entry["last_used_at"] = ts
        top = sorted(
            (
                {
                    "resource_id": e["resource_id"],
                    "title": e["title"],
                    "resource_kind": e["resource_kind"],
                    "teammates_count": len(e["_consumers"]),
                    "reuse_count": e["reuse_count"],
                    "last_used_at": e["last_used_at"],
                }
                for e in by_res.values()
            ),
            key=lambda x: (-int(x["reuse_count"]), -int(x["teammates_count"]), str(x["title"])),
        )[:max_items]
        return {
            "window_days": window,
            "unique_teammates_helped": len(teammates),
            "total_reuses": total_reuses,
            "top_resources": top,
        }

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

    def migrate_user(self, old_user_id: str, new_user_id: str) -> dict[str, int]:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return {"votes": 0, "curations": 0, "reuses": 0}
        out = {"votes": 0, "curations": 0, "reuses": 0}
        with runtime_sqlite_transaction(self.db_path) as db:
            v_rows = db.execute(
                "SELECT resource_id, team_id, vote, note, updated_at FROM resource_feedback WHERE user_id=?",
                (old_id,),
            ).fetchall()
            for r in v_rows:
                db.execute(
                    "INSERT OR REPLACE INTO resource_feedback(resource_id, team_id, user_id, vote, note, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (r["resource_id"], r["team_id"], new_id, r["vote"], r["note"], r["updated_at"]),
                )
                out["votes"] += 1
            if v_rows:
                db.execute("DELETE FROM resource_feedback WHERE user_id=?", (old_id,))

            c_cur = db.execute(
                "UPDATE resource_curation SET updated_by=? WHERE updated_by=?",
                (new_id, old_id),
            )
            out["curations"] = int(c_cur.rowcount or 0)

            o_cur = db.execute(
                "UPDATE resource_reuse_actors SET owner_user_id=? WHERE owner_user_id=?",
                (new_id, old_id),
            )
            out["reuses"] += int(o_cur.rowcount or 0)
            r_rows = db.execute(
                "SELECT resource_id, team_id, owner_user_id, title, resource_kind, reuse_count, last_used_at "
                "FROM resource_reuse_actors WHERE consumer_user_id=?",
                (old_id,),
            ).fetchall()
            for r in r_rows:
                db.execute(
                    "INSERT OR REPLACE INTO resource_reuse_actors("
                    "resource_id, team_id, owner_user_id, consumer_user_id, title, resource_kind, reuse_count, last_used_at"
                    ") VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        r["resource_id"],
                        r["team_id"],
                        r["owner_user_id"],
                        new_id,
                        r["title"],
                        r["resource_kind"],
                        r["reuse_count"],
                        r["last_used_at"],
                    ),
                )
                out["reuses"] += 1
            if r_rows:
                db.execute("DELETE FROM resource_reuse_actors WHERE consumer_user_id=?", (old_id,))
        return out
