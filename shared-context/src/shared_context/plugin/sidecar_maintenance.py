from __future__ import annotations

from contextlib import ExitStack
import threading
from typing import Any, Mapping, Sequence

from ..contracts.llm_transport import compact_json
from ..contracts.utils import sha256_text
from .unified_history_triage import (
    DEFAULT_UNIFIED_TRIAGE_CACHE,
    UNIFIED_TRIAGE_BATCH_LIMIT,
    UnifiedHistoryTriageCache,
    resolve_local_triage_shortcuts,
    triage_multi_route_history_windows,
    unified_history_triage_enabled,
)

_TRIAGE_LOCKS = tuple(threading.Lock() for _ in range(128))


def _shared_preview_digest(window: Mapping[str, Any]) -> str:
    preview = window.get("preview")
    if not isinstance(preview, Mapping) or not window.get("lease_token"):
        return ""
    if preview.get("triage_kind") not in {"design_evolution", "owner_work_knowledge"}:
        return ""
    if not preview.get("source_ref_id") or not window.get("source_generation"):
        return ""
    turns = {
        turn["cursor"]: turn["text"]
        for field in ("first_turns", "latest_turns")
        for turn in preview.get(field, [])
        if turn.get("role") == "user"
    }
    if not turns or len(turns) != preview.get("role_counts", {}).get("user"):
        return ""
    for sample in preview.get("owner_turn_candidates", []):
        if not turns.get(sample["cursor"], "").startswith(sample["excerpt"]):
            return ""
    material = {key: value for key, value in preview.items() if key not in {"triage_kind", "owner_turn_candidates"}}
    return sha256_text(compact_json([window["source_generation"], material], sort_keys=True))


def resolve_claimed_history_triage(
    route_scope: str,
    windows: Sequence[Mapping[str, Any]],
    *,
    cache: UnifiedHistoryTriageCache = DEFAULT_UNIFIED_TRIAGE_CACHE,
) -> tuple[dict[str, dict[str, str]], list[dict[str, Any]]]:
    """Only share equivalent material already claimed under a route's policy and budget."""
    resolved, remaining = resolve_local_triage_shortcuts(route_scope, windows, cache=cache)
    if not remaining or not unified_history_triage_enabled():
        return resolved, remaining
    digests = {item["binding_id"]: _shared_preview_digest(item) for item in remaining}
    if not any(digests.values()):
        return resolved, remaining
    lock_ids = {hash(digest) % len(_TRIAGE_LOCKS) for digest in digests.values() if digest}
    with ExitStack() as locks:
        for index in sorted(lock_ids):
            locks.enter_context(_TRIAGE_LOCKS[index])
        pending = []
        for window in remaining:
            binding_id = window["binding_id"]
            digest = digests[binding_id]
            hit = cache.get(route_scope, digest) if digest else None
            if hit is None:
                pending.append(window)
            else:
                resolved[binding_id] = {
                    **hit, "binding_id": binding_id, "preview_digest": window["preview_digest"],
                }
        if (
            not pending or len(pending) > UNIFIED_TRIAGE_BATCH_LIMIT
            or not any(digests[item["binding_id"]] for item in pending)
            or any(not item.get("lease_token") for item in pending)
        ):
            return resolved, pending
        decisions = triage_multi_route_history_windows(
            pending, route_scopes=("design_thinking", "user_distillation"),
            cache=UnifiedHistoryTriageCache(),
        )
        for scope, results in decisions.items():
            for decision in results:
                binding_id = decision["binding_id"]
                digest = digests[binding_id]
                if digest:
                    cache.put(scope, digest, decision=decision["decision"], reason=decision["reason"])
                if scope == route_scope:
                    resolved[binding_id] = decision
        return resolved, []
