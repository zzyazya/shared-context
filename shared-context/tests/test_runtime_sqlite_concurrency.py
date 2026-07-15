from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import multiprocessing
import os
from pathlib import Path
import queue
import sqlite3
import threading
import traceback
from typing import Any, Callable

from shared_context.central.artifact_registry import CentralArtifactRegistry
from shared_context.central.commit_coordinator import CentralCommitCoordinator
from shared_context.central.user_control import UserKnowledgeControlPlane
from shared_context.central.user_knowledge import CentralUserBudgetLedger
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.conversation_runtime import (
    ConversationGovernanceRuntime,
    DESIGN_OWNER_DIALOGUE_PROFILE,
)
from shared_context.plugin.extraction.materials import Route1ExtractionCache
from shared_context.plugin.route_opportunity import DurableRouteOpportunityGate
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation import UserDistillationStore
from shared_context.plugin.window_activity import WindowActivityTracker


def _construct_together(factory: Callable[[], object], count: int = 24) -> list[object]:
    barrier = threading.Barrier(count)

    def construct(_: int) -> object:
        barrier.wait(timeout=10)
        return factory()

    with ThreadPoolExecutor(max_workers=count) as pool:
        return list(pool.map(construct, range(count)))


def _construct_central_sqlite_stores_in_process(
    root: str,
    ready_queue: Any,
    start_event: Any,
    result_queue: Any,
) -> None:
    ready_queue.put(os.getpid())
    if not start_event.wait(timeout=30):
        result_queue.put(("error", "central_sqlite_test_start_timeout"))
        return
    try:
        base = Path(root)
        paths = ContextPaths(base / "local", base / "team")
        artifact = CentralArtifactRegistry(base / "artifact-central")
        coordinator = CentralCommitCoordinator(
            paths.team_root,
            recover_on_startup=False,
        )
        budget = CentralUserBudgetLedger(paths)
        control = UserKnowledgeControlPlane(
            paths,
            generated_repository=object(),  # type: ignore[arg-type]
            scope_directory=object(),  # type: ignore[arg-type]
            endpoint_credentials=object(),  # type: ignore[arg-type]
            artifact_control=object(),  # type: ignore[arg-type]
        )
        result_queue.put(
            (
                "ok",
                (
                    str(artifact.db_path),
                    str(coordinator.control_db_path),
                    str(budget.db_path),
                    str(control.db_path),
                ),
            )
        )
    except BaseException:
        result_queue.put(("error", traceback.format_exc()))


def test_all_route_runtime_sqlite_stores_support_concurrent_first_open(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "window-home", tmp_path / "team")
    state.register_identity("gz1001")

    trackers = _construct_together(lambda: WindowActivityTracker(state))
    gates = _construct_together(
        lambda: DurableRouteOpportunityGate(tmp_path / "gate-home")
    )
    caches = _construct_together(
        lambda: Route1ExtractionCache(tmp_path / "cache-home")
    )

    assert len({str(item.db_path) for item in trackers}) == 1
    assert len({str(item.db_path) for item in gates}) == 1
    assert len({str(item.db_path) for item in caches}) == 1


def test_full_local_runtime_supports_concurrent_first_sidecar_start(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    state = LocalState(home, team)

    registries = _construct_together(lambda: LocalArtifactRegistry(home))
    conversations = _construct_together(
        lambda: ConversationGovernanceRuntime(
            state,
            projection_profiles={"design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE},
        )
    )
    user_stores = _construct_together(lambda: UserDistillationStore(state.paths))
    sidecars = _construct_together(lambda: LocalSidecar(home, team))

    assert len({str(item.db_path) for item in registries}) == 1
    assert len({str(item.db_path) for item in conversations}) == 1
    assert len({str(item.db_path) for item in user_stores}) == 1
    assert len(sidecars) == 24


def test_all_central_sqlite_stores_support_24_process_first_open(
    tmp_path: Path,
) -> None:
    process_count = 24
    context = multiprocessing.get_context("spawn")
    ready_queue = context.Queue()
    result_queue = context.Queue()
    start_event = context.Event()
    processes = [
        context.Process(
            target=_construct_central_sqlite_stores_in_process,
            args=(str(tmp_path), ready_queue, start_event, result_queue),
        )
        for _ in range(process_count)
    ]
    try:
        for process in processes:
            process.start()
        for _ in range(process_count):
            ready_queue.get(timeout=30)
        start_event.set()
        results = [result_queue.get(timeout=60) for _ in range(process_count)]
        for process in processes:
            process.join(timeout=10)
        assert all(process.exitcode == 0 for process in processes)
    except queue.Empty as exc:
        raise AssertionError("central SQLite worker did not report in time") from exc
    finally:
        start_event.set()
        for process in processes:
            if process.is_alive():
                process.terminate()
            process.join(timeout=5)
        ready_queue.close()
        result_queue.close()

    errors = [payload for status, payload in results if status != "ok"]
    assert errors == []
    path_sets = list(zip(*(payload for status, payload in results if status == "ok")))
    assert all(len(set(paths)) == 1 for paths in path_sets)

    expected_tables = (
        (tmp_path / "artifact-central" / "artifact-registry.db", "registry_meta"),
        (
            tmp_path / "team" / "transactions" / "generated-commits" / "control.sqlite3",
            "coordinator_metadata",
        ),
        (
            tmp_path / "team" / "runtime" / "user-distillation" / "central-budget.db",
            "reservations",
        ),
        (
            tmp_path / "team" / "commands" / "user_distillation" / "control.db",
            "commands",
        ),
    )
    for database_path, table_name in expected_tables:
        with sqlite3.connect(database_path) as connection:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert connection.execute("PRAGMA quick_check").fetchone()[0] == "ok"
            assert connection.execute(
                "SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?",
                (table_name,),
            ).fetchone()[0] == 1
