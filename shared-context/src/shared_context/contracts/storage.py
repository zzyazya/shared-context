from __future__ import annotations

import errno
import json
import math
import os
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .paths import ContextPaths
from .utils import to_plain


PROCESS_FILE_LOCK_POLL_SECONDS = 0.05


class _ProcessLocalPathLock:
    __slots__ = ("lock", "__weakref__")

    def __init__(self) -> None:
        self.lock = threading.Lock()


_PROCESS_LOCAL_LOCKS_GUARD = threading.Lock()
_PROCESS_LOCAL_LOCKS: weakref.WeakValueDictionary[
    str, _ProcessLocalPathLock
] = weakref.WeakValueDictionary()


def _reset_process_local_locks_after_fork() -> None:
    global _PROCESS_LOCAL_LOCKS_GUARD, _PROCESS_LOCAL_LOCKS
    _PROCESS_LOCAL_LOCKS_GUARD = threading.Lock()
    _PROCESS_LOCAL_LOCKS = weakref.WeakValueDictionary()


if hasattr(os, "register_at_fork"):
    os.register_at_fork(after_in_child=_reset_process_local_locks_after_fork)


def _process_local_lock_for(lock_path: Path) -> _ProcessLocalPathLock:
    canonical_path = os.path.normcase(
        os.path.realpath(os.path.abspath(str(lock_path)))
    )
    with _PROCESS_LOCAL_LOCKS_GUARD:
        selected = _PROCESS_LOCAL_LOCKS.get(canonical_path)
        if selected is None:
            selected = _ProcessLocalPathLock()
            _PROCESS_LOCAL_LOCKS[canonical_path] = selected
        return selected


def _try_os_file_lock(fd: int) -> bool:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        try:
            msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK}:
                return False
            raise
        return True

    import fcntl

    try:
        fcntl.lockf(
            fd,
            fcntl.LOCK_EX | fcntl.LOCK_NB,
            1,
            0,
            os.SEEK_SET,
        )
    except OSError as exc:
        if exc.errno in {errno.EACCES, errno.EAGAIN}:
            return False
        raise
    return True


def _unlock_os_file(fd: int) -> None:
    if os.name == "nt":
        import msvcrt

        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    fcntl.lockf(fd, fcntl.LOCK_UN, 1, 0, os.SEEK_SET)


class ProcessFileLock:
    """Thread-safe cross-process lock on one persistent file inode.

    The file is never deleted during release.  Closing the descriptor, also
    on process termination, releases the OS byte-range lock.  A weak path
    registry supplies the in-process exclusion that POSIX record locks do not.
    """

    def __init__(self, lock_path: Path) -> None:
        self.lock_path = Path(lock_path)
        self._fd: int | None = None
        self._process_local_lock: _ProcessLocalPathLock | None = None

    def acquire(self, *, timeout: float = 10.0) -> None:
        if self._fd is not None or self._process_local_lock is not None:
            raise RuntimeError(f"lock already acquired: {self.lock_path}")
        timeout_seconds = float(timeout)
        if not math.isfinite(timeout_seconds) or timeout_seconds < 0.0:
            raise ValueError(f"lock timeout invalid: {self.lock_path}")
        deadline = time.monotonic() + timeout_seconds
        process_local_lock = _process_local_lock_for(self.lock_path)
        if not process_local_lock.lock.acquire(
            timeout=max(0.0, deadline - time.monotonic())
        ):
            raise TimeoutError(f"lock timeout: {self.lock_path}")
        fd: int | None = None
        try:
            self.lock_path.parent.mkdir(parents=True, exist_ok=True)
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_BINARY"):
                flags |= os.O_BINARY
            fd = os.open(str(self.lock_path), flags, 0o600)
            if os.fstat(fd).st_size < 1:
                os.lseek(fd, 0, os.SEEK_SET)
                try:
                    written = os.write(fd, b"\0")
                except PermissionError:
                    # A simultaneous first owner may already have initialized
                    # and locked byte zero between our stat and write.
                    if os.fstat(fd).st_size < 1:
                        raise
                else:
                    if written != 1:
                        raise OSError("process_file_lock_init_incomplete")
                    os.fsync(fd)
            while not _try_os_file_lock(fd):
                remaining = deadline - time.monotonic()
                if remaining <= 0.0:
                    raise TimeoutError(f"lock timeout: {self.lock_path}")
                time.sleep(min(PROCESS_FILE_LOCK_POLL_SECONDS, remaining))
            self._fd = fd
            self._process_local_lock = process_local_lock
        except BaseException:
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            process_local_lock.lock.release()
            raise

    def release(self) -> None:
        fd = self._fd
        process_local_lock = self._process_local_lock
        if fd is None or process_local_lock is None:
            return
        unlocked = False
        release_error: OSError | None = None
        try:
            _unlock_os_file(fd)
            unlocked = True
        except OSError as exc:
            release_error = exc
        closed = False
        try:
            os.close(fd)
            closed = True
        except OSError as exc:
            release_error = release_error or exc
        finally:
            self._fd = None
            self._process_local_lock = None
            process_local_lock.lock.release()
        if not unlocked and not closed:
            raise RuntimeError(
                f"lock release failed: {self.lock_path}"
            ) from release_error


@contextmanager
def process_file_lock(
    lock_path: Path,
    *,
    timeout: float = 10.0,
) -> Iterator[None]:
    lock = ProcessFileLock(lock_path)
    lock.acquire(timeout=timeout)
    try:
        yield
    finally:
        lock.release()


def atomic_temporary_path(path: Path) -> Path:
    return path.with_name(f".{uuid.uuid4().hex}.tmp")


class JsonStore:
    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.paths.ensure()

    @contextmanager
    def lock(self, timeout: float = 10.0) -> Iterator[None]:
        self.paths.root.mkdir(parents=True, exist_ok=True)
        with process_file_lock(self.paths.lock_path, timeout=timeout):
            yield

    def read_json(self, path: Path, default: Any) -> Any:
        if not path.exists():
            return default
        with path.open("r", encoding="utf-8") as handle:
            return json.load(handle)

    def write_json(self, path: Path, value: Any) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = atomic_temporary_path(path)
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
        tmp = atomic_temporary_path(path)
        tmp.write_text(value, encoding="utf-8")
        atomic_replace(tmp, path)

    def append_jsonl(self, path: Path, value: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        encoded_line = (
            json.dumps(
                to_plain(value),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            + "\n"
        ).encode("utf-8")
        mode = os.O_RDWR | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_BINARY"):
            mode |= os.O_BINARY
        fd = os.open(str(path), mode)
        try:
            _repair_jsonl_tail(fd, os.fstat(fd).st_size)
            written = os.write(fd, encoded_line)
            if written != len(encoded_line):
                raise OSError("jsonl_append_incomplete")
        finally:
            os.close(fd)


def _last_complete_jsonl_offset(fd: int, size: int) -> int:
    cursor = size
    while cursor > 0:
        chunk_start = max(0, cursor - 64 * 1024)
        os.lseek(fd, chunk_start, os.SEEK_SET)
        chunk = os.read(fd, cursor - chunk_start)
        newline = chunk.rfind(b"\n")
        if newline >= 0:
            return chunk_start + newline + 1
        cursor = chunk_start
    return 0


def _repair_jsonl_tail(fd: int, size: int) -> int:
    if not size:
        return 0
    os.lseek(fd, size - 1, os.SEEK_SET)
    if os.read(fd, 1) != b"\n":
        size = _last_complete_jsonl_offset(fd, size)
        os.ftruncate(fd, size)
    while size:
        line_start = _last_complete_jsonl_offset(fd, size - 1)
        os.lseek(fd, line_start, os.SEEK_SET)
        encoded = os.read(fd, size - line_start - 1)
        try:
            value = json.loads(encoded.decode("utf-8"))
            if not isinstance(value, dict):
                raise ValueError("jsonl_object_required")
        except (UnicodeDecodeError, ValueError):
            size = line_start
            os.ftruncate(fd, size)
            continue
        break
    return size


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


def atomic_write_bytes(target: Path, data: bytes) -> None:
    """Write ``data`` to a sibling temp file and atomically replace ``target``."""

    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(
        f".{target.name}.{os.getpid()}.{threading.get_ident()}.{uuid.uuid4().hex[:8]}.tmp"
    )
    try:
        with open(tmp, "wb") as handle:
            handle.write(data)
            handle.flush()
        atomic_replace(tmp, target)
    except Exception:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise
