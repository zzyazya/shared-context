from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any


def durable_origin_window_id(item: Mapping[str, Any]) -> str:
    """Return only a producer-attested live window identity.

    Conservative history carries a deterministic detached-window key for
    provenance, but ``activity_generation == 0`` means there is no live
    producer authority to consult.  Such work must stay in the detached
    partition and must not be fenced by a current window with the same hash.
    """

    if int(item.get("activity_generation", 0) or 0) <= 0:
        return ""
    origin = str(item.get("origin_window_id_hash", "")).strip()
    if not origin:
        raise ValueError("durable_origin_window_id_hash_required")
    return origin


def bind_origin_window_guard(
    execution_guard: Callable[..., None],
    item: Mapping[str, Any],
) -> Callable[[], None]:
    """Bind a Route guard to one durable item's exact live origin.

    The no-argument check runs first so callers can distinguish an ordinary
    workspace/policy authority loss from expected single-window preemption.
    """

    origin_window_id_hash = durable_origin_window_id(item)
    if not origin_window_id_hash:
        return execution_guard

    def guard() -> None:
        execution_guard()
        execution_guard(origin_window_id_hash=origin_window_id_hash)

    return guard


def partition_durable_work_by_origin(
    items: Sequence[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """Preserve input order while isolating each live origin from siblings."""

    groups: dict[str, list[dict[str, Any]]] = {}
    for item in items:
        origin = durable_origin_window_id(item)
        key = f"window:{origin}" if origin else "detached"
        groups.setdefault(key, []).append(item)
    return list(groups.values())


__all__ = [
    "bind_origin_window_guard",
    "durable_origin_window_id",
    "partition_durable_work_by_origin",
]
