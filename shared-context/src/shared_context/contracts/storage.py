from __future__ import annotations

import json
import os
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .paths import ContextPaths
from .utils import to_plain


class JsonStore:
    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.paths.ensure()

    @contextmanager
    def lock(self, timeout: float = 10.0) -> Iterator[None]:
        self.paths.root.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        fd: int | None = None
        while True:
            try:
                fd = os.open(str(self.paths.lock_path), os.O_CREAT | os.O_EXCL | os.O_RDWR)
                os.write(fd, str(os.getpid()).encode("utf-8"))
                break
            except FileExistsError:
                if time.monotonic() - start > timeout:
                    raise TimeoutError(f"lock timeout: {self.paths.lock_path}")
                time.sleep(0.05)
        try:
            yield
        finally:
            if fd is not None:
                os.close(fd)
            try:
                self.paths.lock_path.unlink()
            except FileNotFoundError:
                pass

    def read_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def write_json(self, path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        with tmp.open("w", encoding="utf-8") as handle:
            json.dump(to_plain(value), handle, ensure_ascii=False, indent=2)
            handle.write("\n")
        atomic_replace(tmp, path)

    def read_text(self, path: Path, default: str = "") -> str:
        if not path.exists():
            return default
        return path.read_text(encoding="utf-8")

    def write_text(self, path: Path, value: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_text(value, encoding="utf-8")
        atomic_replace(tmp, path)

    def append_jsonl(self, path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as handle:
            json.dump(to_plain(value), handle, ensure_ascii=False, separators=(",", ":"))
            handle.write("\n")


def atomic_replace(tmp: Path, target: Path) -> None:
    """Replace a file atomically, tolerating brief Windows destination sharing races."""

    try:
        for attempt in range(80):
            try:
                os.replace(tmp, target)
                return
            except PermissionError:
                if attempt >= 79:
                    raise
                time.sleep(min(0.05, 0.001 * (attempt + 1)))
    finally:
        try:
            tmp.unlink()
        except FileNotFoundError:
            pass
