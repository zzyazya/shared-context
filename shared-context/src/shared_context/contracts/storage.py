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


LOCK_METADATA_GRACE_SECONDS = 2.0


class JsonStore:
    def __init__(self, paths: ContextPaths):
        self.paths = paths
        self.paths.ensure()

    @contextmanager
    def lock(self, timeout: float = 10.0) -> Iterator[None]:
        self.paths.root.mkdir(parents=True, exist_ok=True)
        start = time.monotonic()
        owner_token = uuid.uuid4().hex
        while True:
            try:
                fd = os.open(
                    str(self.paths.lock_path),
                    os.O_CREAT | os.O_EXCL | os.O_RDWR,
                )
                try:
                    metadata = json.dumps(
                        {
                            "pid": os.getpid(),
                            "owner_token": owner_token,
                            "created_at_epoch": time.time(),
                        },
                        separators=(",", ":"),
                    ).encode("utf-8")
                    os.write(fd, metadata)
                    os.fsync(fd)
                except Exception:
                    os.close(fd)
                    try:
                        self.paths.lock_path.unlink()
                    except FileNotFoundError:
                        pass
                    raise
                else:
                    os.close(fd)
                break
            except (FileExistsError, PermissionError) as exc:
                # On Windows, an exclusive create may briefly report
                # PermissionError while another owner is closing or deleting
                # the lock file.  Treat both collision forms identically;
                # a genuinely unwritable directory still fails by timeout.
                _reap_stale_lock(self.paths.lock_path)
                if time.monotonic() - start > timeout:
                    raise TimeoutError(f"lock timeout: {self.paths.lock_path}")
                time.sleep(0.05)
        try:
            yield
        finally:
            _release_owned_lock(self.paths.lock_path, owner_token)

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


def _release_owned_lock(lock_path: Path, owner_token: str) -> None:
    deadline = time.monotonic() + 5.0
    while True:
        metadata = _read_lock_metadata(lock_path)
        stored_token = str(metadata.get("owner_token", ""))
        if stored_token and stored_token != owner_token:
            return
        if stored_token == owner_token:
            try:
                lock_path.unlink()
                return
            except FileNotFoundError:
                return
            except PermissionError:
                pass
        elif not lock_path.exists():
            return
        if time.monotonic() >= deadline:
            raise TimeoutError(f"lock release timeout: {lock_path}")
        time.sleep(0.01)


def _reap_stale_lock(lock_path: Path) -> bool:
    try:
        stat = lock_path.stat()
    except FileNotFoundError:
        return True
    age_seconds = max(0.0, time.time() - stat.st_mtime)
    metadata = _read_lock_metadata(lock_path)
    try:
        owner_pid = int(metadata.get("pid", 0) or 0)
    except (TypeError, ValueError):
        owner_pid = 0
    owner_dead = owner_pid > 0 and not _pid_is_alive(owner_pid)
    invalid_and_old = owner_pid <= 0 and age_seconds >= LOCK_METADATA_GRACE_SECONDS
    if not owner_dead and not invalid_and_old:
        return False
    try:
        lock_path.unlink()
        return True
    except FileNotFoundError:
        return True
    except PermissionError:
        return False


def _read_lock_metadata(lock_path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(lock_path.read_text(encoding="utf-8"))
    except (FileNotFoundError, PermissionError, OSError, UnicodeError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if pid == os.getpid():
        return True
    if os.name == "nt":
        return _windows_pid_is_alive(pid)
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _windows_pid_is_alive(pid: int) -> bool:
    import ctypes

    synchronize = 0x00100000
    wait_object_0 = 0x00000000
    wait_timeout = 0x00000102
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_uint32]
    kernel32.WaitForSingleObject.restype = ctypes.c_uint32
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    handle = kernel32.OpenProcess(synchronize, False, pid)
    if not handle:
        # Access denied proves that the process exists; invalid PID does not.
        return ctypes.get_last_error() == 5
    try:
        wait_result = kernel32.WaitForSingleObject(handle, 0)
        if wait_result == wait_timeout:
            return True
        if wait_result == wait_object_0:
            return False
        return True
    finally:
        kernel32.CloseHandle(handle)
