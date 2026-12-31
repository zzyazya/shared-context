"""Bounded local value ledger for shared-context visibility & team impact.

Stores rolling 30-day daily counters and up to 20 de-identified recent citation
events in ``<home>/runtime/value-ledger.json`` (< 64 KB). Zero secrets, zero
source code, zero unbounded logs.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import threading
from typing import Any, Mapping, Sequence

from ..contracts.paths import ContextPaths
from ..contracts.storage import atomic_write_bytes
from ..contracts.utils import now_iso


VALUE_LEDGER_SCHEMA = "shared_context_value_ledger.v1"
MAX_DAILY_BUCKETS = 30
MAX_RECENT_EVENTS = 20
VALID_LEDGER_METRICS = frozenset(
    {
        "context_recalls",
        "conflicts_checked",
        "conflicts_detected",
        "playbooks_distilled",
        "designs_captured",
        "quick_launches",
        "handoffs_sent",
    }
)


def _today_key(now_dt: datetime | None = None) -> str:
    dt = now_dt or datetime.now(timezone.utc)
    return dt.strftime("%Y-%m-%d")


class LocalValueLedger:
    """Thread-safe bounded JSON ledger for local shared-context value signals."""

    def __init__(self, paths: ContextPaths | Path) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.path = self.paths.runtime / "value-ledger.json"
        self._lock = threading.RLock()

    def _load_unlocked(self) -> dict[str, Any]:
        if not self.path.is_file():
            return {
                "schema": VALUE_LEDGER_SCHEMA,
                "daily": {},
                "recent_events": [],
                "updated_at": "",
            }
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            data = None
        if not isinstance(data, dict):
            return {
                "schema": VALUE_LEDGER_SCHEMA,
                "daily": {},
                "recent_events": [],
                "updated_at": "",
            }
        daily = data.get("daily")
        recent = data.get("recent_events")
        return {
            "schema": VALUE_LEDGER_SCHEMA,
            "daily": dict(daily) if isinstance(daily, dict) else {},
            "recent_events": list(recent) if isinstance(recent, list) else [],
            "updated_at": str(data.get("updated_at") or ""),
        }

    def _save_unlocked(self, data: dict[str, Any]) -> None:
        daily = data.get("daily") if isinstance(data.get("daily"), dict) else {}
        if len(daily) > MAX_DAILY_BUCKETS:
            keep = sorted(daily.keys())[-MAX_DAILY_BUCKETS:]
            daily = {k: daily[k] for k in keep}
        recent = list(data.get("recent_events") or [])[:MAX_RECENT_EVENTS]
        payload = {
            "schema": VALUE_LEDGER_SCHEMA,
            "daily": daily,
            "recent_events": recent,
            "updated_at": now_iso(),
        }
        self.path.parent.mkdir(parents=True, exist_ok=True)
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        try:
            atomic_write_bytes(self.path, raw)
        except OSError:
            # Never block user flows if local ledger cannot be written.
            return

    def record_metric(self, metric: str, delta: int = 1) -> None:
        name = str(metric or "").strip()
        inc = int(delta or 0)
        if name not in VALID_LEDGER_METRICS or inc <= 0:
            return
        day = _today_key()
        with self._lock:
            data = self._load_unlocked()
            bucket = dict(data["daily"].get(day) or {})
            bucket[name] = int(bucket.get(name, 0) or 0) + inc
            data["daily"][day] = bucket
            self._save_unlocked(data)

    def record_citations(
        self,
        citations: Sequence[Mapping[str, Any]],
        *,
        workspace_name: str = "",
        goal_hint: str = "",
    ) -> None:
        clean_items: list[dict[str, str]] = []
        for item in citations or ():
            if not isinstance(item, Mapping):
                continue
            title = str(item.get("title") or "").strip()[:120]
            category = str(item.get("category") or "共享上下文").strip()[:32]
            if not title:
                continue
            clean_items.append(
                {
                    "ts": now_iso(),
                    "category": category,
                    "title": title,
                    "author": str(item.get("author") or "").strip()[:60],
                    "why": str(item.get("why") or "").strip()[:140],
                    "workspace": str(workspace_name or "").strip()[:64],
                    "goal": str(goal_hint or "").strip()[:100],
                }
            )
        if not clean_items:
            return
        day = _today_key()
        with self._lock:
            data = self._load_unlocked()
            bucket = dict(data["daily"].get(day) or {})
            bucket["context_recalls"] = int(bucket.get("context_recalls", 0) or 0) + 1
            data["daily"][day] = bucket
            existing = list(data.get("recent_events") or [])
            # Prepend newest first and keep bounded
            data["recent_events"] = (clean_items[:3] + existing)[:MAX_RECENT_EVENTS]
            self._save_unlocked(data)

    def summary(self, *, days: int = 7) -> dict[str, Any]:
        window = max(1, min(30, int(days or 7)))
        now_dt = datetime.now(timezone.utc)
        cutoff_window = (now_dt - timedelta(days=window - 1)).strftime("%Y-%m-%d")
        with self._lock:
            data = self._load_unlocked()
        daily_map = data.get("daily") or {}
        totals_window: dict[str, int] = {m: 0 for m in VALID_LEDGER_METRICS}
        totals_30d: dict[str, int] = {m: 0 for m in VALID_LEDGER_METRICS}
        for day_key, bucket in daily_map.items():
            if not isinstance(bucket, Mapping):
                continue
            for metric in VALID_LEDGER_METRICS:
                val = int(bucket.get(metric, 0) or 0)
                if val <= 0:
                    continue
                totals_30d[metric] += val
                if str(day_key) >= cutoff_window:
                    totals_window[metric] += val

        # Build gap-free daily time-series for charts (oldest -> newest)
        daily_series: list[dict[str, Any]] = []
        for offset in range(window - 1, -1, -1):
            dt = now_dt - timedelta(days=offset)
            iso_day = dt.strftime("%Y-%m-%d")
            bucket = daily_map.get(iso_day) if isinstance(daily_map.get(iso_day), Mapping) else {}
            daily_series.append(
                {
                    "date": iso_day,
                    "label": dt.strftime("%m-%d"),
                    "context_recalls": int(bucket.get("context_recalls", 0) or 0),
                    "conflicts_checked": int(bucket.get("conflicts_checked", 0) or 0),
                    "conflicts_detected": int(bucket.get("conflicts_detected", 0) or 0),
                    "quick_launches": int(bucket.get("quick_launches", 0) or 0),
                }
            )

        # Category breakdown from recent events (for donut chart)
        recent_events = list(data.get("recent_events") or [])[:MAX_RECENT_EVENTS]
        cat_counts: dict[str, int] = {}
        for ev in recent_events:
            if not isinstance(ev, Mapping):
                continue
            cat = str(ev.get("category") or "共享上下文").strip() or "共享上下文"
            cat_counts[cat] = cat_counts.get(cat, 0) + 1
        category_breakdown = [
            {"category": cat, "count": cnt}
            for cat, cnt in sorted(cat_counts.items(), key=lambda kv: (-kv[1], kv[0]))
        ]

        return {
            "window_days": window,
            "totals": totals_window,
            "totals_30d": totals_30d,
            "daily_series": daily_series,
            "category_breakdown": category_breakdown,
            "recent_events": recent_events,
            "updated_at": str(data.get("updated_at") or ""),
        }
