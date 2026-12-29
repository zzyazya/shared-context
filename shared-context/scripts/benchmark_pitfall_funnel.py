#!/usr/bin/env python
"""Read-only offline benchmark for the S3 Pitfall Immunity 5-gate funnel.

Scans local Agent session JSONL transcripts (Codex / Claude Code / Cursor /
Antigravity) WITHOUT modifying any files, making any network calls, or calling
any LLM. Reports exact per-gate filter rates and prints sample extracted
resolved pitfalls so the team can verify >=95% noise filtering and >=70%
precision before enabling rollout.

Usage:
    python scripts/benchmark_pitfall_funnel.py --workspace-path . --lookback-days 30 --limit 80
    python scripts/benchmark_pitfall_funnel.py --jsonl-dir C:/path/to/sessions --sample 20
"""

from __future__ import annotations

import argparse
from collections import Counter
import json
from pathlib import Path
import sys
from typing import Any

REPO_SRC = Path(__file__).resolve().parents[1] / "src"
if str(REPO_SRC) not in sys.path:
    sys.path.insert(0, str(REPO_SRC))

from shared_context.contracts.models import WorkspaceRecord
from shared_context.plugin.playbooks.trace_extractor import (
    discover_workspace_transcript_files,
    inspect_jsonl_pitfall_funnel,
)


def run_benchmark(
    *,
    workspace_path: str = ".",
    jsonl_dir: str = "",
    lookback_days: int = 30,
    limit: int = 80,
    sample: int = 20,
) -> dict[str, Any]:
    ws_root = Path(workspace_path).expanduser().resolve() if workspace_path else None
    targets: list[tuple[str, Path]] = []

    if jsonl_dir:
        base = Path(jsonl_dir).expanduser().resolve()
        if base.is_file():
            targets.append(("jsonl", base))
        elif base.is_dir():
            files = sorted(
                (p for p in base.rglob("*.jsonl") if p.is_file()),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[: max(1, int(limit))]
            targets = [("jsonl", p) for p in files]
    else:
        assert ws_root is not None
        ws = WorkspaceRecord(
            workspace_id=ws_root.name or "workspace",
            root_path=str(ws_root),
            display_name=ws_root.name or "workspace",
            enabled=True,
        )
        targets = discover_workspace_transcript_files(
            ws,
            lookback_days=max(1, int(lookback_days)),
            limit=max(1, int(limit)),
        )

    totals = {
        "sessions_scanned": 0,
        "sessions_with_pitfalls": 0,
        "raw_tool_failures": 0,
        "blacklisted_failures": 0,
        "not_whitelisted_failures": 0,
        "whitelisted_failures": 0,
        "pain_passed": 0,
        "resolved_passed": 0,
    }
    sig_counter: Counter[str] = Counter()
    category_counter: Counter[str] = Counter()
    samples: list[dict[str, Any]] = []

    for agent_name, path in targets:
        totals["sessions_scanned"] += 1
        res = inspect_jsonl_pitfall_funnel(
            path,
            agent_name=agent_name,
            workspace_id=ws_root.name if ws_root else "offline",
            project_id=ws_root.name if ws_root else "offline",
            workspace_root=ws_root,
        )
        totals["raw_tool_failures"] += int(res.get("raw_tool_failures", 0))
        totals["blacklisted_failures"] += int(res.get("blacklisted_failures", 0))
        totals["not_whitelisted_failures"] += int(res.get("not_whitelisted_failures", 0))
        totals["whitelisted_failures"] += int(res.get("whitelisted_failures", 0))
        totals["pain_passed"] += int(res.get("pain_passed", 0))
        totals["resolved_passed"] += int(res.get("resolved_passed", 0))
        pitfalls = list(res.get("pitfalls") or [])
        if pitfalls:
            totals["sessions_with_pitfalls"] += 1
            for item in pitfalls:
                sig = str(item.get("signature") or "")
                cat = str(item.get("category") or "")
                if sig:
                    sig_counter[sig] += 1
                if cat:
                    category_counter[cat] += 1
                if len(samples) < max(1, int(sample)):
                    samples.append(
                        {
                            "agent": agent_name,
                            "file": path.name,
                            "category": cat,
                            "fail_count": int(item.get("fail_count", 1)),
                            "signature": sig,
                            "excerpt": str(item.get("excerpt") or ""),
                        }
                    )

    raw_fail = totals["raw_tool_failures"]
    unique_sigs = len(sig_counter)
    drop_rate = (
        round((1.0 - (totals["resolved_passed"] / raw_fail)) * 100.0, 2)
        if raw_fail > 0
        else 100.0
    )
    dedup_drop_rate = (
        round((1.0 - (unique_sigs / raw_fail)) * 100.0, 2)
        if raw_fail > 0
        else 100.0
    )
    return {
        "status": "ok",
        "totals": totals,
        "unique_signatures": unique_sigs,
        "resolved_drop_rate_pct": drop_rate,
        "post_dedup_drop_rate_pct": dedup_drop_rate,
        "by_category": dict(category_counter.most_common()),
        "top_signatures": [
            {"signature": sig, "sessions": cnt}
            for sig, cnt in sig_counter.most_common(15)
        ],
        "samples": samples,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Read-only offline benchmark for shared-context S3 pitfall funnel."
    )
    parser.add_argument("--workspace-path", default=".", help="Workspace directory to discover local transcripts")
    parser.add_argument("--jsonl-dir", default="", help="Optional directory or file of JSONL transcripts to scan directly")
    parser.add_argument("--lookback-days", type=int, default=30)
    parser.add_argument("--limit", type=int, default=80)
    parser.add_argument("--sample", type=int, default=20)
    parser.add_argument("--json", action="store_true", dest="as_json", help="Emit raw JSON report")
    args = parser.parse_args(argv)

    report = run_benchmark(
        workspace_path=args.workspace_path,
        jsonl_dir=args.jsonl_dir,
        lookback_days=args.lookback_days,
        limit=args.limit,
        sample=args.sample,
    )
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0

    t = report["totals"]
    print("=== shared-context S3 Pitfall Immunity Funnel Benchmark (Read-Only) ===")
    print(f"Sessions scanned         : {t['sessions_scanned']} (with pitfalls: {t['sessions_with_pitfalls']})")
    print(f"Raw tool failures        : {t['raw_tool_failures']}")
    print(f"  - Dropped (blacklist)  : {t['blacklisted_failures']}")
    print(f"  - Dropped (non-white)  : {t['not_whitelisted_failures']}")
    print(f"  - Whitelisted failures : {t['whitelisted_failures']}")
    print(f"  - Passed pain gate     : {t['pain_passed']}")
    print(f"  - Passed resolved gate : {t['resolved_passed']} (drop rate: {report['resolved_drop_rate_pct']}%)")
    print(f"Unique signatures (dedup): {report['unique_signatures']} (effective drop rate: {report['post_dedup_drop_rate_pct']}%)")
    if report["by_category"]:
        print(f"Categories               : {report['by_category']}")
    if report["top_signatures"]:
        print("\nTop recurring error signatures:")
        for item in report["top_signatures"][:10]:
            print(f"  [{item['sessions']}x] {item['signature']}")
    if report["samples"]:
        print(f"\nSample pitfalls for manual precision audit ({len(report['samples'])}):")
        for idx, s in enumerate(report["samples"], start=1):
            print(f"  {idx}. [{s['category']}] ({s['fail_count']}x) {s['signature']}")
            if s["excerpt"]:
                print(f"     excerpt: {s['excerpt']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
