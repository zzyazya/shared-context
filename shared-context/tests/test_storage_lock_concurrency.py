from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time

from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.auth import AuthManager
from shared_context.contracts.audit import AuditLog
from shared_context.contracts.storage import JsonStore
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation import UserDistillationStore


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
    assert not (home / ".lock").exists()


def test_json_store_reaps_lock_owned_by_dead_process(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "home", tmp_path / "team")
    store = JsonStore(paths)
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait(timeout=10)
    paths.lock_path.write_text(
        json.dumps(
            {
                "pid": process.pid,
                "owner_token": "dead-owner",
                "created_at_epoch": time.time() - 60,
            }
        ),
        encoding="utf-8",
    )
    old = time.time() - 60
    os.utime(paths.lock_path, (old, old))

    with store.lock(timeout=2):
        assert paths.lock_path.exists()

    assert not paths.lock_path.exists()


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
