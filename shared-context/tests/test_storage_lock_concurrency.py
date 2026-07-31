from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import multiprocessing
import os
from pathlib import Path
import queue
import threading
import time

import pytest

import shared_context.contracts.storage as storage_module
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.auth import AuthManager
from shared_context.contracts.audit import AuditLog
from shared_context.contracts.storage import JsonStore, ProcessFileLock
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation import UserDistillationStore


def _crash_process_file_lock_owner(
    lock_path: str,
    acquired: object,
) -> None:
    lock = ProcessFileLock(Path(lock_path))
    lock.acquire(timeout=5.0)
    acquired.set()  # type: ignore[attr-defined]
    os._exit(0)


def _contend_process_file_lock(
    lock_path: str,
    ready: object,
    start: object,
    entered: object,
    release: object,
    results: object,
) -> None:
    ready.put(os.getpid())  # type: ignore[attr-defined]
    if not start.wait(timeout=30):  # type: ignore[attr-defined]
        results.put(("error", "start_timeout"))  # type: ignore[attr-defined]
        return
    lock = ProcessFileLock(Path(lock_path))
    try:
        lock.acquire(timeout=5.0)
        entered.put(os.getpid())  # type: ignore[attr-defined]
        if not release.wait(timeout=30):  # type: ignore[attr-defined]
            raise RuntimeError("release_timeout")
        results.put(("ok", os.getpid()))  # type: ignore[attr-defined]
    except BaseException as exc:
        results.put(("error", repr(exc)))  # type: ignore[attr-defined]
    finally:
        lock.release()


def test_local_state_supports_concurrent_first_initialization(tmp_path: Path) -> None:
    count = 24
    barrier = threading.Barrier(count)
    home = tmp_path / "home"
    team = tmp_path / "team"

    def initialize(_: int) -> LocalState:
        barrier.wait(timeout=10)
        return LocalState(home, team)

    with ThreadPoolExecutor(max_workers=count) as pool:
        states = list(pool.map(initialize, range(count)))

    assert len(states) == count
    assert all(state.paths.policies.exists() for state in states)
    lock_path = home / ".lock"
    assert lock_path.exists()
    replacement = ProcessFileLock(lock_path)
    replacement.acquire(timeout=0.0)
    replacement.release()


def test_process_file_lock_crash_releases_to_exactly_one_contender(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "persistent-process.lock"
    context = multiprocessing.get_context("spawn")
    owner_acquired = context.Event()
    owner = context.Process(
        target=_crash_process_file_lock_owner,
        args=(str(lock_path), owner_acquired),
    )
    owner.start()
    try:
        assert owner_acquired.wait(timeout=15)
        owner.join(timeout=15)
        assert owner.exitcode == 0
    finally:
        if owner.is_alive():
            owner.terminate()
        owner.join(timeout=5)
    assert lock_path.exists()

    ready = context.Queue()
    start = context.Event()
    entered = context.Queue()
    release = context.Event()
    results = context.Queue()
    contenders = [
        context.Process(
            target=_contend_process_file_lock,
            args=(
                str(lock_path),
                ready,
                start,
                entered,
                release,
                results,
            ),
        )
        for _ in range(2)
    ]
    first_owner = 0
    contender_results: list[tuple[str, object]] = []
    try:
        for contender in contenders:
            contender.start()
        for _ in contenders:
            ready.get(timeout=30)
        start.set()
        first_owner = int(entered.get(timeout=30))
        time.sleep(0.2)
        with pytest.raises(queue.Empty):
            entered.get_nowait()
        release.set()
        contender_results = [
            results.get(timeout=30) for _ in contenders
        ]
        second_owner = int(entered.get(timeout=30))
        assert second_owner != first_owner
        for contender in contenders:
            contender.join(timeout=15)
        assert all(contender.exitcode == 0 for contender in contenders)
    finally:
        start.set()
        release.set()
        for contender in contenders:
            if contender.is_alive():
                contender.terminate()
            contender.join(timeout=5)
        for channel in (ready, entered, results):
            channel.close()
            channel.join_thread()

    assert [status for status, _value in contender_results] == ["ok", "ok"]
    assert lock_path.exists()


def test_process_file_lock_serializes_twenty_four_threads(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "thread-process.lock"
    count = 24
    barrier = threading.Barrier(count)
    counter_guard = threading.Lock()
    active = 0
    max_active = 0

    def enter(_: int) -> None:
        nonlocal active, max_active
        barrier.wait(timeout=10)
        lock = ProcessFileLock(lock_path)
        lock.acquire(timeout=10.0)
        try:
            with counter_guard:
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.005)
            with counter_guard:
                active -= 1
        finally:
            lock.release()

    with ThreadPoolExecutor(max_workers=count) as pool:
        list(pool.map(enter, range(count)))

    assert max_active == 1
    assert lock_path.exists()
    assert lock_path.stat().st_size == 1


def test_process_file_lock_release_falls_back_to_descriptor_close(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lock_path = tmp_path / "release-fallback.lock"
    owner = ProcessFileLock(lock_path)
    owner.acquire(timeout=0.0)

    def fail_explicit_unlock(_fd: int) -> None:
        raise OSError("injected_unlock_failure")

    monkeypatch.setattr(
        storage_module,
        "_unlock_os_file",
        fail_explicit_unlock,
    )
    owner.release()

    contender = ProcessFileLock(lock_path)
    contender.acquire(timeout=0.0)
    contender.release()


def test_jsonl_append_discards_interrupted_tail_before_next_record(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    store = JsonStore(paths)
    target = paths.runtime / "events.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'{"sequence":1}\n{"sequence":2')

    with store.lock():
        store.append_jsonl(target, {"sequence": 3, "text": "完整记录"})

    lines = target.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [
        {"sequence": 1},
        {"sequence": 3, "text": "完整记录"},
    ]


def test_jsonl_append_discards_newline_terminated_corrupt_tail(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    store = JsonStore(paths)
    target = paths.runtime / "events.jsonl"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(b'{"sequence":1}\n{"sequence":2 broken}\n')

    with store.lock():
        store.append_jsonl(target, {"sequence": 3})

    lines = target.read_text(encoding="utf-8").splitlines()
    assert [json.loads(line) for line in lines] == [
        {"sequence": 1},
        {"sequence": 3},
    ]


def test_concurrent_workspace_enable_preserves_every_workspace(tmp_path: Path) -> None:
    count = 24
    home = tmp_path / "home"
    team = tmp_path / "team"
    LocalState(home, team)
    roots = []
    for index in range(count):
        root = tmp_path / f"workspace-{index:02d}"
        root.mkdir()
        roots.append(root)
    barrier = threading.Barrier(count)

    def enable(index: int) -> str:
        state = LocalState(home, team)
        barrier.wait(timeout=10)
        return state.enable_workspace(
            roots[index],
            workspace_id=f"workspace-{index:02d}",
        ).workspace_id

    with ThreadPoolExecutor(max_workers=count) as pool:
        enabled = list(pool.map(enable, range(count)))

    stored = LocalState(home, team).list_workspaces()
    assert set(enabled) == {f"workspace-{index:02d}" for index in range(count)}
    assert {workspace.workspace_id for workspace in stored} == set(enabled)


def test_concurrent_auth_token_creation_returns_one_durable_token(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    count = 24
    barrier = threading.Barrier(count)

    def token(_: int) -> str:
        manager = AuthManager(paths)
        barrier.wait(timeout=10)
        return manager.get_or_create_token()

    with ThreadPoolExecutor(max_workers=count) as pool:
        tokens = list(pool.map(token, range(count)))

    assert len(set(tokens)) == 1
    assert AuthManager(paths).get_or_create_token() == tokens[0]


def test_concurrent_user_evidence_hmac_creation_uses_one_key(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    store = UserDistillationStore(paths)
    count = 24
    barrier = threading.Barrier(count)

    def digest(index: int) -> tuple[str, str]:
        barrier.wait(timeout=10)
        store.append_route_hint({"hint_id": f"hint-{index:02d}"})
        return store.source_hmac_digest(
            owner_user_id="gz1001",
            source_ref_id="source-a",
            source_generation=1,
            cursor_range="0:1",
            projection_digest="projection-a",
        )

    with ThreadPoolExecutor(max_workers=count) as pool:
        digests = list(pool.map(digest, range(count)))

    assert len(set(digests)) == 1
    hint_lines = store.route_hint_path.read_text(encoding="utf-8").splitlines()
    assert len(hint_lines) == count


def test_concurrent_audit_append_preserves_every_record(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    audit = AuditLog(paths)
    count = 32
    barrier = threading.Barrier(count)

    def record(index: int) -> None:
        barrier.wait(timeout=10)
        for sequence in range(10):
            audit.record(
                "concurrent_test",
                action=f"{index}:{sequence}",
            )

    with ThreadPoolExecutor(max_workers=count) as pool:
        list(pool.map(record, range(count)))

    lines = (paths.logs / "audit.jsonl").read_text(encoding="utf-8").splitlines()
    parsed = [json.loads(line) for line in lines]
    assert len(parsed) == count * 10
