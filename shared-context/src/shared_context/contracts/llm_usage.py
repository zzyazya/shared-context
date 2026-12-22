from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
import re
import sqlite3
from typing import Any


_home: Path | None = None
_MEASURES = (
    "calls", "error_calls", "unknown_usage_calls", "prompt_tokens", "completion_tokens",
    "prompt_cache_hit_tokens", "prompt_cache_miss_tokens", "total_tokens", "total_latency_ms",
)


def configure_usage_home(home: Path | None) -> None:
    global _home
    _home = home


def _label(value: str) -> str:
    return value if re.fullmatch(r"[\w.:/-]{1,128}", value) else "other"


def persist_usage(record: Any, *, measured: bool) -> None:
    if _home is None:
        return
    path = _home / "runtime" / "llm-usage.sqlite3"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.fromisoformat(record.timestamp).astimezone()
        cutoff = (stamp - timedelta(days=30)).isoformat(timespec="hours")
        values = (
            stamp.isoformat(timespec="hours"), _label(record.side), _label(record.task),
            _label(record.model), _label(record.tier), _label(record.transport),
            1, int(record.status != "ok"), int(not measured), record.prompt_tokens,
            record.completion_tokens, record.prompt_cache_hit_tokens,
            record.prompt_cache_miss_tokens, record.total_tokens, record.latency_ms,
        )
        with closing(sqlite3.connect(path, timeout=0.5)) as db, db:
            db.execute(
                """CREATE TABLE IF NOT EXISTS hourly (
                    hour TEXT, side TEXT, task TEXT, model TEXT, tier TEXT, transport TEXT,
                    calls INTEGER, error_calls INTEGER, unknown_usage_calls INTEGER,
                    prompt_tokens INTEGER, completion_tokens INTEGER, prompt_cache_hit_tokens INTEGER,
                    prompt_cache_miss_tokens INTEGER, total_tokens INTEGER, total_latency_ms INTEGER,
                    PRIMARY KEY(hour, side, task, model, tier, transport))"""
            )
            db.execute(
                "INSERT INTO hourly VALUES(" + ",".join("?" for _ in values)
                + ") ON CONFLICT DO UPDATE SET "
                + ",".join(f"{key}={key}+excluded.{key}" for key in _MEASURES),
                values,
            )
            db.execute("DELETE FROM hourly WHERE hour < ?", (cutoff,))
    except (OSError, sqlite3.Error, ValueError, OverflowError):
        return


def usage_summary(home: Path, *, include_plugin: bool = False, days: int = 1) -> dict[str, Any]:
    path = home / "runtime" / "llm-usage.sqlite3"
    since = (datetime.now().astimezone() - timedelta(days=max(1, min(days, 30)) - 1)).date().isoformat()
    totals = dict.fromkeys(_MEASURES, 0)
    by_task = {}
    by_hour = {}
    status = "empty"
    if path.is_file():
        try:
            with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True, timeout=0.5)) as db:
                db.row_factory = sqlite3.Row
                rows = db.execute(
                    "SELECT * FROM hourly WHERE hour>=? AND (side='central' OR ?=1) ORDER BY hour",
                    (since, int(include_plugin)),
                ).fetchall()
            for row in rows:
                key = (row["side"], row["task"], row["model"], row["tier"], row["transport"])
                task = by_task.setdefault(key, {
                    **dict.fromkeys(_MEASURES, 0),
                    **{field: row[field] for field in ("side", "task", "model", "tier", "transport")},
                })
                hour = by_hour.setdefault(row["hour"], dict.fromkeys(_MEASURES, 0))
                for field in _MEASURES:
                    totals[field] += row[field]
                    task[field] += row[field]
                    hour[field] += row[field]
            if rows:
                status = "ok"
        except (OSError, sqlite3.Error):
            status = "unavailable"
    return {
        **totals, "status": status, "since": since, "include_plugin": include_plugin,
        "ok_calls": totals["calls"] - totals["error_calls"],
        "cache_hit_ratio": round(totals["prompt_cache_hit_tokens"] / max(1, totals["prompt_tokens"]), 4),
        "tasks": sorted(by_task.values(), key=lambda item: -item["total_tokens"]),
        "hours": by_hour,
    }
