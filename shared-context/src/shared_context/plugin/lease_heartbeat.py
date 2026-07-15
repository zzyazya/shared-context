from __future__ import annotations

from contextlib import contextmanager
import threading
from typing import Callable, Iterator


class LeaseLostError(RuntimeError):
    pass


class LeaseGuard:
    def __init__(self) -> None:
        self._lost = threading.Event()

    @property
    def lost(self) -> bool:
        return self._lost.is_set()

    def mark_lost(self) -> None:
        self._lost.set()

    def assert_owned(self) -> None:
        if self.lost:
            raise LeaseLostError("durable_lease_lost")


@contextmanager
def lease_heartbeat(
    renew: Callable[[], bool],
    *,
    interval_seconds: float = 30.0,
) -> Iterator[LeaseGuard]:
    """Renew a durable lease while synchronous Route work is in progress."""

    stop = threading.Event()
    guard = LeaseGuard()

    def run() -> None:
        while not stop.wait(max(0.1, float(interval_seconds))):
            try:
                if not renew():
                    guard.mark_lost()
                    return
            except Exception:
                # A transient SQLite busy/error is retried on the next tick;
                # the fenced completion path remains authoritative.
                continue

    thread = threading.Thread(
        target=run,
        name="shared-context-lease-heartbeat",
        daemon=True,
    )
    thread.start()
    try:
        yield guard
    finally:
        stop.set()
        thread.join(timeout=max(1.0, float(interval_seconds) + 1.0))


__all__ = ["LeaseGuard", "LeaseLostError", "lease_heartbeat"]
