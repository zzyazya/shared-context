from __future__ import annotations

import threading
import time
from typing import Callable


def noop_execution_guard() -> None:
    return None


class ExecutionFence:
    """One authority check with cheap hot-loop checkpoints and explicit force."""

    def __init__(
        self,
        authority_check: Callable[[], None],
        *,
        checkpoint_interval_seconds: float = 0.25,
    ) -> None:
        self._authority_check = authority_check
        self._interval_seconds = max(
            0.05,
            float(checkpoint_interval_seconds),
        )
        self._next_check_at = 0.0
        self._lock = threading.Lock()

    @classmethod
    def coerce(
        cls,
        execution_guard: Callable[[], None] | ExecutionFence | None,
        *,
        checkpoint_interval_seconds: float = 0.25,
    ) -> ExecutionFence:
        if isinstance(execution_guard, cls):
            return execution_guard
        bound_owner = getattr(execution_guard, "__self__", None)
        if isinstance(bound_owner, cls):
            return bound_owner
        return cls(
            execution_guard or noop_execution_guard,
            checkpoint_interval_seconds=checkpoint_interval_seconds,
        )

    def __call__(self) -> None:
        self.checkpoint()

    def checkpoint(self) -> None:
        current = time.monotonic()
        with self._lock:
            if current < self._next_check_at:
                return
            self._authority_check()
            self._next_check_at = time.monotonic() + self._interval_seconds

    def force(self) -> None:
        with self._lock:
            self._authority_check()
            self._next_check_at = time.monotonic() + self._interval_seconds


__all__ = ["ExecutionFence", "noop_execution_guard"]
