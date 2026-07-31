from __future__ import annotations

import json
import os
import sqlite3
import shutil
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from shared_context.contracts.config import update_local_llm_budget_config
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.models import ContextEvent, Identity, LocalPolicies
from shared_context.contracts.utils import sha256_text
from shared_context.plugin import conversation_runtime as conversation_runtime_module
from shared_context.plugin import conversation_sources as conversation_sources_module
from shared_context.plugin.conversation_models import (
    ResolverCoverage,
    SourceInventory,
    TranscriptChunk,
    TranscriptMessage,
    TranscriptSource,
)
from shared_context.plugin.conversation_runtime import (
    ConversationGovernanceRuntime,
    ConversationLeaseConflict,
    ConversationProcessingConflict,
    DESIGN_OWNER_DIALOGUE_PROFILE,
    HISTORY_DISCOVERY_INTERVAL_SECONDS,
    HISTORY_DISCOVERY_PAGE_SIZE,
    PUBLIC_PROJECT_WORK_PROGRESS_PROFILE,
    assert_no_locator,
    scrub_conversation_projection_text,
    USER_WORK_ANCHOR_PROFILE,
)
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.conversation_inbox import (
    ConversationInbox,
    INBOX_RETENTION_SECONDS,
)
from shared_context.plugin.conversation_sources import (
    AgentHistoryResolverRegistry,
    ClaudeHistoryResolver,
    CodexHistoryResolver,
    HistoryFileInspection,
    JsonlAgentResolver,
    TranscriptRangeRequest,
)
from shared_context.plugin.hook_adapter import normalize_agent_hook
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation import adapters as user_adapters_module
from shared_context.plugin.user_distillation.adapters import UserArtifactRegistryAdapter
from shared_context.plugin.user_distillation.models import (
    EvidenceClaim,
    KnowledgeCardDraft,
    evidence_threshold,
)
from shared_context.plugin.user_distillation.engine import (
    UserDistillationRouteEngine,
)
from shared_context.plugin.user_distillation.storage import (
    UserDistillationStore,
)


def test_projection_text_redacts_local_user_home_locators() -> None:
    raw = (
        r"Review C:\Users\alice\AppData\Local\Temp\note.md and "
        r"C:\\Users\\alice\\escaped\\note.md plus "
        "C:/Users/alice/forward/note.md and "
        r"\Users\alice\without-drive\note.md plus "
        r"C:\Users\<user>\placeholder\note.md plus "
        "file:///home/alice/private/note.md before continuing."
    )
    scrubbed = scrub_conversation_projection_text(raw)

    assert "C:\\Users\\alice" not in scrubbed
    assert "C:/Users/alice" not in scrubbed
    assert "/home/alice" not in scrubbed
    assert scrubbed.count("[opaque-local-ref]") == 6
    assert_no_locator({"text": scrubbed})


def test_jsonl_inventory_inspects_files_in_parallel_with_stable_order(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    state.register_identity("gz1270")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    paths = []
    for index in range(8):
        path = history_root / f"session-{index:02d}.jsonl"
        path.write_text("{}\n", encoding="utf-8")
        paths.append(path)
    lock = threading.Lock()
    active = 0
    maximum_active = 0

    class ParallelResolver(JsonlAgentResolver):
        agent_name = "parallel-history"

        def inspect_file(
            self,
            path,
            workspace,
            history_since_at,
            *,
            execution_guard,
        ):
            nonlocal active, maximum_active
            execution_guard()
            with lock:
                active += 1
                maximum_active = max(maximum_active, active)
            try:
                time.sleep(0.02)
                if path.name == "session-03.jsonl":
                    raise OSError("isolated unreadable file")
                stat = path.stat()
                return HistoryFileInspection(
                    ("history_cwd_matches_workspace",),
                    (
                        TranscriptMessage(
                            cursor=1,
                            role="user",
                            text=path.stem,
                            content_hash=sha256_text(path.stem),
                            timestamp="2026-07-20T00:00:00+00:00",
                        ),
                    ),
                    (),
                    {},
                    int(stat.st_mtime_ns),
                    int(stat.st_size),
                )
            finally:
                with lock:
                    active -= 1

    resolver = ParallelResolver(history_root)
    sources, coverage = resolver.inventory(workspace)
    expected = sorted(
        (
            resolver.source_id(path)
            for path in paths
            if path.name != "session-03.jsonl"
        ),
        key=lambda source_id: f"{resolver.agent_name}|{source_id}",
    )

    assert maximum_active == 4
    assert [source.source_id for source in sources] == expected
    assert coverage.status == "partial"
    assert coverage.source_count == 7


def test_codex_inventory_fully_reads_only_largest_and_newest_exact_session_snapshots(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "home", tmp_path / "team")
    state.register_identity("gz1270")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    observed_at = "2026-07-20T10:00:00+00:00"
    epoch = int(
        datetime.fromisoformat(observed_at.replace("Z", "+00:00")).timestamp()
    )

    paths: list[Path] = []
    for snapshot_index in range(6):
        path = history_root / f"snapshot-{snapshot_index}.jsonl"
        rows: list[dict] = [
            {
                "timestamp": observed_at,
                "type": "session_meta",
                "payload": {
                    "id": "shared-native-session",
                    "cwd": str(workspace_root),
                },
            }
        ]
        turn_count = 5 if snapshot_index == 4 else 1
        for turn in range(turn_count):
            rows.extend(
                [
                    {
                        "timestamp": observed_at,
                        "type": "response_item",
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": f"snapshot {snapshot_index} turn {turn}",
                                }
                            ],
                        },
                    },
                    {
                        "timestamp": observed_at,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_started",
                            "started_at": epoch,
                            "turn_id": f"turn-{turn}",
                        },
                    },
                    {
                        "timestamp": observed_at,
                        "type": "event_msg",
                        "payload": {
                            "type": "task_complete",
                            "completed_at": epoch,
                            "turn_id": f"turn-{turn}",
                            "last_agent_message": "done",
                        },
                    },
                ]
            )
        path.write_text(
            "\n".join(
                json.dumps(item, ensure_ascii=False) for item in rows
            )
            + "\n",
            encoding="utf-8",
        )
        os.utime(path, (1_700_000_000 + snapshot_index,) * 2)
        paths.append(path)

    class CountingCodexResolver(CodexHistoryResolver):
        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.full_inspections: list[str] = []

        def inspect_file(self, path, *args, **kwargs):
            self.full_inspections.append(path.name)
            return super().inspect_file(path, *args, **kwargs)

    resolver = CountingCodexResolver(history_root)
    sources, coverage = resolver.inventory(
        workspace,
        history_since_at="2026-06-20T00:00:00+00:00",
    )

    assert set(resolver.full_inspections) == {
        "snapshot-4.jsonl",
        "snapshot-5.jsonl",
    }
    assert len(sources) == 2
    assert coverage.details["preflight_checked_files"] == 6
    assert coverage.details[
        "exact_session_snapshot_candidates_collapsed"
    ] == 4
    assert coverage.details["fully_inspected_files"] == 2


class FakeResolverRegistry:
    def __init__(self, source: TranscriptSource, messages: list[TranscriptMessage]):
        self.source = source
        self.messages = messages

    def inventory(
        self,
        workspace,
        history_since_at="",
        *,
        execution_guard=None,
        source_after="",
        source_limit=0,
    ):
        guard = execution_guard or (lambda: None)
        guard()
        del workspace, history_since_at, source_limit
        selected = [] if source_after else [self.source]
        return SourceInventory(
            selected,
            [
                ResolverCoverage(
                    "fake",
                    "complete",
                    source_count=len(selected),
                    details={
                        "candidate_scanned": len(selected),
                        "candidate_scan_cursor": "",
                        "candidate_scan_exhausted": True,
                    },
                ),
                ResolverCoverage(
                    "agent-history-page",
                    "complete",
                    source_count=len(selected),
                    details={
                        "inventory_mode": "bounded_history_discovery",
                        "candidate_limit": 0,
                        "candidate_scanned": len(selected),
                        "visited_resolvers": 1,
                        "next_cursor": "",
                        "exhausted": True,
                    },
                ),
            ],
            sha256_text(
                f"{self.source.source_id}:{self.source.end_cursor}"
                if selected
                else ""
            ),
        )

    def refresh_sources(
        self,
        sources,
        workspace,
        history_since_at="",
        *,
        execution_guard=None,
    ):
        guard = execution_guard or (lambda: None)
        guard()
        del workspace, history_since_at
        selected = [
            self.source
            for source in sources
            if source.source_id == self.source.source_id
        ]
        return SourceInventory(
            selected,
            [ResolverCoverage("fake", "complete", source_count=len(selected))],
            sha256_text(
                "\n".join(
                    f"{source.source_id}:{source.end_cursor}" for source in selected
                )
            ),
        )

    def read_chunk(
        self,
        source,
        cursor_from,
        cursor_to,
        max_messages=40,
        max_chars=24000,
        *,
        execution_guard=None,
    ):
        return self._range_chunk(
            source,
            TranscriptRangeRequest(
                cursor_from=int(cursor_from),
                cursor_to=int(cursor_to),
                max_messages=int(max_messages),
                max_chars=int(max_chars),
            ),
            execution_guard=execution_guard,
        )

    def read_sampled_ranges(
        self,
        source,
        ranges,
        *,
        execution_guard=None,
    ):
        guard = execution_guard or (lambda: None)
        guard()
        chunks = [
            self._range_chunk(
                source,
                request,
                execution_guard=guard,
            )
            for request in ranges
        ]
        guard()
        return chunks

    def _range_chunk(
        self,
        source,
        request,
        *,
        execution_guard=None,
    ):
        guard = execution_guard or (lambda: None)
        guard()
        selected = [
            item
            for item in self.messages
            if int(request.cursor_from) < item.cursor <= int(request.cursor_to)
        ][: int(request.max_messages)]
        guard()
        actual_to = (
            selected[-1].cursor
            if selected
            else int(request.cursor_from)
        )
        return TranscriptChunk(
            source=source,
            cursor_from=int(request.cursor_from),
            cursor_to=actual_to,
            messages=selected,
            content_hash=sha256_text("\n".join(item.content_hash for item in selected)),
            truncated=actual_to < int(request.cursor_to),
            coverage={"message_count": len(selected)},
        )


class BlockingResolverRegistry(FakeResolverRegistry):
    def __init__(
        self,
        source: TranscriptSource,
        messages: list[TranscriptMessage],
        *,
        block_phase: str,
    ) -> None:
        super().__init__(source, messages)
        self.block_phase = block_phase
        self.entered = threading.Event()
        self.release = threading.Event()

    def _block(self, execution_guard) -> None:
        guard = execution_guard or (lambda: None)
        self.entered.set()
        if not self.release.wait(timeout=10):
            raise TimeoutError("blocking_history_resolver_not_released")
        guard()

    def inventory(
        self,
        workspace,
        history_since_at="",
        *,
        execution_guard=None,
        source_after="",
        source_limit=0,
    ):
        if self.block_phase == "inventory":
            self._block(execution_guard)
        return super().inventory(
            workspace,
            history_since_at=history_since_at,
            execution_guard=execution_guard,
            source_after=source_after,
            source_limit=source_limit,
        )

    def read_chunk(
        self,
        source,
        cursor_from,
        cursor_to,
        max_messages=40,
        max_chars=24000,
        *,
        execution_guard=None,
    ):
        if self.block_phase == "read_chunk":
            self._block(execution_guard)
        return super().read_chunk(
            source,
            cursor_from,
            cursor_to,
            max_messages,
            max_chars,
            execution_guard=execution_guard,
        )


class CountingResolverRegistry(FakeResolverRegistry):
    def __init__(self, source, messages) -> None:
        super().__init__(source, messages)
        self.inventory_calls = 0
        self.refresh_calls = 0
        self.read_calls = 0
        self.sampled_range_calls = 0

    def inventory(self, *args, **kwargs):
        self.inventory_calls += 1
        return super().inventory(*args, **kwargs)

    def refresh_sources(self, *args, **kwargs):
        self.refresh_calls += 1
        return super().refresh_sources(*args, **kwargs)

    def read_chunk(self, *args, **kwargs):
        self.read_calls += 1
        return super().read_chunk(*args, **kwargs)

    def read_sampled_ranges(self, *args, **kwargs):
        self.sampled_range_calls += 1
        return super().read_sampled_ranges(*args, **kwargs)


def runtime_fixture(tmp_path: Path):
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_path = tmp_path / "project"
    workspace_path.mkdir()
    workspace = state.enable_workspace(workspace_path, workspace_id="workspace-a")
    locator = tmp_path / "private-transcript.jsonl"
    locator.write_text("private", encoding="utf-8")
    observed_at = datetime.now(timezone.utc).isoformat()
    messages = [
        TranscriptMessage(1, "user", "先横向调研三个框架", sha256_text("m1"), observed_at),
        TranscriptMessage(2, "assistant", "可以比较约束", sha256_text("m2"), observed_at),
        TranscriptMessage(3, "user", "再纵向验证关键路径", sha256_text("m3"), observed_at),
        TranscriptMessage(4, "assistant", "最后设置质量门", sha256_text("m4"), observed_at),
        TranscriptMessage(5, "user", "然后开始实现", sha256_text("m5"), observed_at),
    ]
    source = TranscriptSource(
        source_id="history_opaque_a",
        agent_name="fake",
        locator=str(locator.resolve()),
        workspace_id=workspace.workspace_id,
        end_cursor=5,
        binding_evidence=["workspace_binding_verified"],
        modified_at_ns=locator.stat().st_mtime_ns,
        size_bytes=locator.stat().st_size,
        metadata={
            "current_os_user_only": True,
            "projection_version": "fake.v1",
            "retained_from_cursor": 1,
        },
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=FakeResolverRegistry(source, messages),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
        chunk_messages=4,
    )
    return state, identity, workspace, runtime, source


def adopt_and_reconcile(
    runtime,
    identity,
    workspace,
    *,
    route_scope="user_distillation",
    lookback_days=14,
    policy_epoch,
    execution_guard=None,
):
    adopted = runtime.ensure_adoption(
        route_scope=route_scope,
        identity=identity,
        workspace=workspace,
        lookback_days=lookback_days,
        policy_epoch=policy_epoch,
        boundary_at=workspace.enabled_at,
        execution_guard=execution_guard,
    )
    runtime.reconcile(
        route_scope=route_scope,
        identity=identity,
        workspace=workspace,
        execution_guard=execution_guard,
    )
    admit_pending_history_triage(
        runtime,
        identity,
        workspace,
        route_scope=route_scope,
    )
    return adopted


def window_long_silence_event(
    identity: Identity,
    workspace,
    captured: dict[str, object],
    *,
    window_id_hash: str,
    activity_generation: int = 1,
    silence_period_id_hash: str = "silence-period-a",
) -> ContextEvent:
    return ContextEvent(
        actor_user_id=identity.user_id,
        action="agent_window_long_silence_observed",
        source="sidecar_window_activity_tracker",
        workspace_path=workspace.root_path,
        payload={
            "workspace_id": workspace.workspace_id,
            "inbox_ref_id": str(captured["inbox_ref_id"]),
            "inbox_high_watermark": int(
                captured["inbox_high_watermark"]
            ),
            "window_id_hash": window_id_hash,
            "window_identity_reliable": True,
            "conversation_slice_available": True,
            "activity_generation": activity_generation,
            "silence_period_id_hash": silence_period_id_hash,
            "active_operation_count": 0,
            "raw_text_included": False,
        },
    )


def test_long_silence_without_captured_slice_is_an_explicit_noop(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="window-slice-v1",
        boundary_at=workspace.enabled_at,
    )
    event = ContextEvent(
        actor_user_id=identity.user_id,
        action="agent_window_long_silence_observed",
        source="sidecar_window_activity_tracker",
        workspace_path=workspace.root_path,
        payload={
            "workspace_id": workspace.workspace_id,
            "window_id_hash": "window-a",
            "window_identity_reliable": True,
            "window_episode_id": "window-episode-a",
            "inbox_ref_id": "",
            "inbox_high_watermark": 0,
            "conversation_slice_available": False,
            "activity_generation": 1,
            "silence_period_id_hash": "silence-period-a",
            "active_operation_count": 0,
            "raw_text_included": False,
        },
    )

    result = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        governance_event=event,
    )

    assert result["status"] == "no_conversation_slice"
    assert result["scheduled"] == 0
    assert result["governance_mode"] == "window_slice_unavailable"
    assert result["coverage"][0]["status"] == (
        "no_captured_conversation_slice"
    )
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM window_governance_slices"
        ).fetchone()[0] == 0
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks"
        ).fetchone()[0] == 0


def test_long_silence_reconcile_freezes_only_the_attested_window_and_is_idempotent(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    reliable_a = {
        "window_id_hash": "window-a",
        "session_id_hash": "session-a",
        "window_identity_reliable": True,
        "session_identity_reliable": True,
    }
    reliable_b = {
        "window_id_hash": "window-b",
        "session_id_hash": "session-b",
        "window_identity_reliable": True,
        "session_identity_reliable": True,
    }
    captured_a = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "窗口 A 的可复用方法", "turn_id": "turn-a"},
        workspace,
        reliable_a,
        identity,
    )
    captured_b = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "窗口 B 仍在活跃", "turn_id": "turn-b"},
        workspace,
        reliable_b,
        identity,
    )
    # An exact silence reconcile must not stat or read a sibling inbox.
    inbox.path_for(str(captured_b["inbox_ref_id"])).unlink()
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="window-slice-v1",
        boundary_at=workspace.enabled_at,
    )
    event = window_long_silence_event(
        identity,
        workspace,
        captured_a,
        window_id_hash="window-a",
        activity_generation=7,
    )
    unreliable_event = window_long_silence_event(
        identity,
        workspace,
        captured_a,
        window_id_hash="window-a",
        activity_generation=7,
    )
    unreliable_event.payload["window_identity_reliable"] = False
    with pytest.raises(
        ValueError,
        match="window_governance_window_identity_unreliable",
    ):
        runtime.reconcile(
            route_scope="user_distillation",
            identity=identity,
            workspace=workspace,
            governance_event=unreliable_event,
        )

    first = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        governance_event=event,
    )
    second = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        governance_event=event,
    )

    assert first["governance_mode"] == "window_slice"
    assert first["sources"] == 1
    assert first["scheduled"] == 1
    assert first["coverage"][0]["details"]["sibling_windows_scanned"] == 0
    assert second["scheduled"] == 0
    assert second["governance_slice_ids"] == first["governance_slice_ids"]
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT schema_version FROM schema_meta"
        ).fetchone()[0] == "conversation_governance.v8"
        assert connection.execute(
            "SELECT COUNT(*) FROM window_governance_slices"
        ).fetchone()[0] == 1
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks"
        ).fetchone()[0] == 1

    excluded = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
        excluded_origin_window_id_hashes=("window-a",),
    )
    assert excluded == []
    assert runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        excluded_origin_window_id_hashes=("window-a",),
    )["status"] == "idle"

    claimed = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
        origin_window_id_hash="window-a",
    )
    assert len(claimed) == 1
    projection = claimed[0]
    assert projection["origin_window_id_hash"] == "window-a"
    assert projection["activity_generation"] == 7
    assert projection["cursor_upper_bound"] == 1
    assert projection["governance_slice_id"] == first["governance_slice_ids"][0]
    runtime.save_processing_stage(
        route_scope="user_distillation",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        stage_name="admission",
        stage_payload={"status": "admitted"},
    )
    released = runtime.release_projection_batch(
        route_scope="user_distillation",
        projections=claimed,
    )
    assert released["released_count"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT status, route_stage_name, lease_token "
            "FROM projection_tasks"
        ).fetchone() == ("pending", "admission", "")


def test_long_silence_projection_never_crosses_the_event_high_watermark(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    refs = {
        "window_id_hash": "window-a",
        "session_id_hash": "session-a",
        "window_identity_reliable": True,
        "session_identity_reliable": True,
    }
    first_capture = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "第一段静默材料", "turn_id": "turn-1"},
        workspace,
        refs,
        identity,
    )
    second_capture = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "事件之后才出现的材料", "turn_id": "turn-2"},
        workspace,
        refs,
        identity,
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="window-bound-v1",
        boundary_at=workspace.enabled_at,
    )
    first_event = window_long_silence_event(
        identity,
        workspace,
        first_capture,
        window_id_hash="window-a",
        activity_generation=1,
        silence_period_id_hash="silence-1",
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        governance_event=first_event,
    )
    first = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    assert first["cursor_range"] == "1:1"
    assert first["cursor_upper_bound"] == 1
    assert "事件之后" not in first["text"]
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=first["processing_unit_id"],
        lease_token=first["lease_token"],
        target_receipts=[],
    )
    unchanged = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        governance_event=first_event,
    )
    assert unchanged["scheduled"] == 0

    second_event = window_long_silence_event(
        identity,
        workspace,
        second_capture,
        window_id_hash="window-a",
        activity_generation=2,
        silence_period_id_hash="silence-2",
    )
    scheduled = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        governance_event=second_event,
    )
    assert scheduled["scheduled"] == 1
    second = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    assert second["cursor_range"] == "2:2"
    assert second["cursor_upper_bound"] == 2
    assert second["activity_generation"] == 2
    assert second["governance_slice_id"] != first["governance_slice_id"]
    assert second["work_episode_ref"] != first["work_episode_ref"]


def test_projection_batch_release_is_atomic_for_exact_lease_tokens(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    for suffix in ("a", "b"):
        inbox.capture(
            "codex",
            "beforeSubmitPrompt",
            {"prompt": f"窗口 {suffix} 的材料", "turn_id": f"turn-{suffix}"},
            workspace,
            {
                "window_id_hash": f"window-{suffix}",
                "session_id_hash": f"session-{suffix}",
                "window_identity_reliable": True,
                "session_identity_reliable": True,
            },
            identity,
        )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="atomic-release-v1",
        boundary_at=workspace.enabled_at,
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    claimed = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=2,
    )
    assert len(claimed) == 2
    invalid = [dict(claimed[0]), dict(claimed[1])]
    invalid[1]["lease_token"] = "not-the-owned-token"
    with pytest.raises(
        ConversationLeaseConflict,
        match="processing_unit_lease_not_owned",
    ):
        runtime.release_projection_batch(
            route_scope="user_distillation",
            projections=invalid,
        )
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks WHERE status='running'"
        ).fetchone()[0] == 2
    assert runtime.release_projection_batch(
        route_scope="user_distillation",
        projections=claimed,
    )["released_count"] == 2


def test_history_chunks_share_one_logical_cluster_work_episode(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="history-episode-v1",
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    first = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    assert first["cursor_range"] == "1:4"
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=first["processing_unit_id"],
        lease_token=first["lease_token"],
        target_receipts=[],
    )
    second = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    assert second["cursor_range"] == "5:5"
    assert second["governance_slice_id"] == first["governance_slice_id"]
    assert second["work_episode_ref"] == first["work_episode_ref"]


def test_history_window_exclusions_ignore_generation_zero_history(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    source.metadata["window_identity_reliable"] = True
    source.metadata["window_id_hash"] = "window-active"
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="triage-window-filter-v1",
        boundary_at=workspace.enabled_at,
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert runtime.due_history_triage_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        excluded_origin_window_id_hashes=("window-active",),
    )["status"] == "due"
    claimed = runtime.claim_history_triage_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
        excluded_origin_window_id_hashes=("window-active",),
    )
    assert len(claimed) == 1
    assert claimed[0]["origin_window_id_hash"] == "window-active"
    assert claimed[0]["activity_generation"] == 0
    assert claimed[0]["work_episode_ref"].startswith("work-episode_")
    runtime.commit_history_triage(
        route_scope="user_distillation",
        binding_id=claimed[0]["binding_id"],
        lease_token=claimed[0]["lease_token"],
        preview_digest=claimed[0]["preview_digest"],
        decision="relevant",
        reason="generation zero history remains detached",
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        excluded_origin_window_id_hashes=("window-active",),
    )["status"] == "due"
    projections = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
        excluded_origin_window_id_hashes=("window-active",),
    )
    assert len(projections) == 1
    assert projections[0]["origin_window_id_hash"] == "window-active"
    assert projections[0]["activity_generation"] == 0


def test_zero_lookback_reactivation_uses_the_closed_adoption_boundary(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    first = runtime.adoption_reactivation_state(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert first == {
        "status": "first_adoption",
        "ever_adopted": False,
        "boundary_at": "",
        "adoption_id": "",
        "adoption_epoch": 0,
    }

    boundary = "2026-07-27T08:00:00+00:00"
    adopted = runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=0,
        policy_epoch="stable-project-binding",
        boundary_at=boundary,
    )
    assert adopted["lookback_days"] == 0
    assert adopted["boundary_at"] == boundary
    assert adopted["history_since_at"] == boundary
    assert runtime.adoption_reactivation_state(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )["status"] == "current"

    runtime.suspend_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        reason="background_authority_closed",
    )
    reactivation = runtime.adoption_reactivation_state(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert reactivation["status"] == "reactivation"
    assert reactivation["ever_adopted"] is True
    assert reactivation["boundary_at"]


def admit_pending_history_triage(
    runtime,
    identity,
    workspace,
    *,
    route_scope="user_distillation",
):
    triage = runtime.claim_history_triage_batch(
        route_scope=route_scope,
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=32,
    )
    for item in triage:
        runtime.commit_history_triage(
            route_scope=route_scope,
            binding_id=item["binding_id"],
            lease_token=item["lease_token"],
            preview_digest=item["preview_digest"],
            decision="relevant",
            reason="test fixture admits this reusable work window",
        )


def test_persisted_logical_cluster_snapshot_is_adoption_scoped(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="owner-a-cluster",
    )
    owner_a_cluster = str(
        source.metadata["logical_conversation_cluster_ref"]
    )

    other = Identity(
        user_id="gz2002",
        local_device_id="device-b",
        team_id="team-a",
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=other,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="owner-b-cluster",
        boundary_at=workspace.enabled_at,
    )
    owner_b_adoption = runtime._current_adoption(
        "user_distillation",
        other.user_id,
        workspace.workspace_id,
    )
    assert owner_b_adoption is not None

    persisted = runtime._persisted_logical_conversation_clusters(
        [source],
        adoption=owner_b_adoption,
        execution_guard=lambda: None,
    )

    assert persisted == {}
    assert owner_a_cluster.startswith("logical-conversation-cluster_")


def test_consumer_cluster_snapshot_survives_shared_catalog_generation_advance(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    source.metadata["logical_conversation_identity_refs"] = {
        "session": "session_initial-owner-context"
    }
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="stable-across-source-generation",
    )
    original_cluster = str(
        source.metadata["logical_conversation_cluster_ref"]
    )

    # Another consumer advances the shared catalog before this adoption has
    # rebound the new generation.  It also exposes a different current
    # session identity, which would change the cluster if the old assignment
    # lived only in source_catalog metadata.
    with runtime.transaction() as connection:
        current = connection.execute(
            "SELECT source_generation FROM source_catalog "
            "WHERE source_ref_id=?",
            (source.source_id,),
        ).fetchone()
        assert current is not None
        connection.execute(
            "UPDATE source_catalog SET source_generation=?, updated_at=? "
            "WHERE source_ref_id=?",
            (
                int(current["source_generation"]) + 1,
                datetime.now(timezone.utc).isoformat(),
                source.source_id,
            ),
        )
    source.metadata["logical_conversation_identity_refs"] = {
        "session": "session_replaced-owner-context"
    }

    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    with runtime.transaction() as connection:
        bindings = connection.execute(
            "SELECT source_generation, logical_cluster_ref "
            "FROM consumer_bindings WHERE adoption_id=("
            "SELECT adoption_id FROM adoptions WHERE route_scope=? "
            "AND owner_user_id=? AND workspace_id=? AND is_current=1"
            ") AND source_ref_id=? ORDER BY source_generation",
            (
                "user_distillation",
                identity.user_id,
                workspace.workspace_id,
                source.source_id,
            ),
        ).fetchall()
    assert len(bindings) == 2
    assert {str(row["logical_cluster_ref"]) for row in bindings} == {
        original_cluster
    }
    assert source.metadata["logical_conversation_cluster_ref"] == (
        original_cluster
    )


def test_logical_cluster_repair_replays_after_completion_crash_without_cross_owner_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = ConversationGovernanceRuntime(
        state,
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    store = UserDistillationStore(state.paths)
    canonical_ref = "logical-conversation-cluster_" + "a" * 64
    alias_ref = "logical-conversation-cluster_" + "b" * 64
    canonical_subject = store.evidence_subject_ref(
        owner_user_id=identity.user_id,
        subject_kind="evidence_cluster",
        semantic_value=canonical_ref,
    )
    alias_subject = store.evidence_subject_ref(
        owner_user_id=identity.user_id,
        subject_kind="evidence_cluster",
        semantic_value=alias_ref,
    )
    owner_claim = persisted_projection_claim(
        store,
        {
            "source_ref_id": "source-owner-a",
            "source_generation": 1,
            "cursor_range": "1:1",
            "projection_digest": "sha256:" + "c" * 64,
            "cluster_id": alias_ref,
        },
        claim_id="claim-owner-a-alias",
    )
    assert store.append_evidence(owner_claim)["status"] == "created"

    other_key_id, other_digest = store.source_hmac_digest(
        owner_user_id="gz2002",
        source_ref_id="source-owner-b",
        source_generation=1,
        cursor_range="1:1",
        projection_digest="sha256:" + "d" * 64,
    )
    other_claim = EvidenceClaim(
        claim_id="claim-owner-b-same-cluster-string",
        owner_user_id="gz2002",
        candidate_anchor="subject-hmac:owner-b-candidate",
        card_type="user_lexicon_entry",
        safe_summary="另一个 owner 的独立证据。",
        evidence_mode="repeated_usage",
        claim_basis="observed_pattern",
        cluster_id=alias_subject,
        episode_id="subject-hmac:owner-b-episode",
        episode_boundary_ref="safe-slice-owner-b",
        episode_slice_ref="safe-slice-owner-b",
        source_ref_id="source-owner-b",
        source_generation=1,
        source_range_class="message_cursor_range",
        source_hmac_digest=other_digest,
        hmac_key_id=other_key_id,
        projection_version="user-work-anchor.v3",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        scope_applications=[],
        source_cursor_from=1,
        source_cursor_to=1,
        source_projection_digest="sha256:" + "d" * 64,
    )
    assert store.append_evidence(other_claim)["status"] == "created"

    repair_id = "cluster-repair-crash-replay"
    created_at = datetime.now(timezone.utc).isoformat()
    with runtime.transaction() as connection:
        connection.execute(
            """
            INSERT INTO logical_cluster_repairs(
                repair_id, route_scope, owner_user_id, workspace_id,
                canonical_cluster_ref, alias_cluster_ref, status,
                created_at, updated_at, completed_at
            ) VALUES(?,?,?,?,?,?,'pending',?,?,'')
            """,
            (
                repair_id,
                "user_distillation",
                identity.user_id,
                workspace.workspace_id,
                canonical_ref,
                alias_ref,
                created_at,
                created_at,
            ),
        )

    with pytest.raises(
        ConversationProcessingConflict,
        match="logical_cluster_repair_identity_conflict",
    ):
        runtime.complete_logical_cluster_repair(
            route_scope="user_distillation",
            owner_user_id="gz2002",
            workspace_id=workspace.workspace_id,
            repair_id=repair_id,
            canonical_cluster_ref=canonical_ref,
            alias_cluster_ref=alias_ref,
        )

    engine = UserDistillationRouteEngine(
        state,
        conversation_runtime=runtime,
        generated_assets=object(),
    )
    original_complete = runtime.complete_logical_cluster_repair

    def crash_before_completion(**_kwargs: object) -> None:
        raise OSError("crash_after_evidence_cluster_remap")

    monkeypatch.setattr(
        runtime,
        "complete_logical_cluster_repair",
        crash_before_completion,
    )
    with pytest.raises(OSError, match="crash_after_evidence_cluster_remap"):
        engine._drain_logical_cluster_repairs(
            AuthenticatedPrincipal.from_identity(identity),
            workspace,
            execution_guard=lambda: None,
        )

    owner_after_crash = store.list_evidence(identity.user_id)
    other_after_crash = store.list_evidence("gz2002")
    assert [item.cluster_id for item in owner_after_crash] == [
        canonical_subject
    ]
    assert [item.cluster_id for item in other_after_crash] == [alias_subject]
    assert len(
        runtime.pending_logical_cluster_repairs(
            route_scope="user_distillation",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
        )
    ) == 1

    monkeypatch.setattr(
        runtime,
        "complete_logical_cluster_repair",
        original_complete,
    )
    replayed = engine._drain_logical_cluster_repairs(
        AuthenticatedPrincipal.from_identity(identity),
        workspace,
        execution_guard=lambda: None,
    )

    assert replayed["repair_count"] == 1
    assert replayed["remapped_claim_ids"] == []
    assert runtime.pending_logical_cluster_repairs(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    ) == []
    assert [
        item.cluster_id for item in store.list_evidence("gz2002")
    ] == [alias_subject]


def test_due_projection_work_is_independent_from_history_discovery_throttle(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    original = runtime.resolvers
    counting = CountingResolverRegistry(source, list(original.messages))
    runtime.resolvers = counting
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="due-work",
    )
    inventory_calls = counting.inventory_calls
    refresh_calls = counting.refresh_calls
    read_calls = counting.read_calls

    initial = runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert initial["status"] == "due"
    assert initial["due_pending_count"] == 1

    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    future = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    runtime.defer_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        reason="provider_retryable",
        retry_at=future,
    )

    waiting = runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert waiting["status"] == "idle"
    assert waiting["pending_count"] == 1
    assert waiting["next_due_at_epoch"] > int(time.time())

    due_epoch = waiting["next_due_at_epoch"] + 1
    due = runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        now_epoch=due_epoch,
    )
    assert due["status"] == "due"
    assert due["due_retryable_count"] == 1
    assert counting.inventory_calls == inventory_calls
    assert counting.refresh_calls == refresh_calls
    assert counting.read_calls == read_calls


def test_processing_continuation_returns_to_pending_without_error(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="continuation-pending",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    retry_at = (
        datetime.now(timezone.utc) + timedelta(seconds=1)
    ).isoformat()
    runtime.continue_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        retry_at=retry_at,
    )

    with sqlite3.connect(runtime.db_path) as db:
        status, last_error, retry_epoch, lease_token = db.execute(
            "SELECT status, last_error, retry_at_epoch, lease_token "
            "FROM projection_tasks WHERE processing_unit_id=?",
            (projection["processing_unit_id"],),
        ).fetchone()

    assert status == "pending"
    assert last_error == ""
    assert retry_epoch > 0
    assert lease_token == ""


@pytest.mark.parametrize(
    "quota_reason",
    ["llm_quota_exceeded", "quota:llm_quota_exceeded"],
)
def test_switching_to_unlimited_immediately_releases_quota_only_retries(
    tmp_path: Path,
    quota_reason: str,
) -> None:
    state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch=f"quota-release:{quota_reason}",
    )
    update_local_llm_budget_config(state.paths, enabled=True)
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    future = (datetime.now(timezone.utc) + timedelta(minutes=15)).isoformat()
    runtime.defer_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        reason=quota_reason,
        retry_at=future,
    )

    limited = runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert limited["status"] == "idle"
    assert limited["released_quota_retry_count"] == 0

    update_local_llm_budget_config(state.paths, enabled=False)
    released = runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert released["status"] == "due"
    assert released["due_retryable_count"] == 1
    assert released["released_quota_retry_count"] == 1
    resumed = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert [item["processing_unit_id"] for item in resumed] == [
        projection["processing_unit_id"]
    ]


def test_adoption_is_pending_until_explicit_reconcile_and_history_inventory_closes(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    original = runtime.resolvers
    counting = CountingResolverRegistry(source, list(original.messages))
    runtime.resolvers = counting

    adopted = runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="pending-only",
        boundary_at=workspace.enabled_at,
    )

    assert adopted["inventory_status"] == "pending"
    assert adopted["reconcile"] is None
    assert counting.inventory_calls == 0
    assert counting.refresh_calls == 0
    assert counting.read_calls == 0

    first = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    second = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    assert first["history_discovery_ran"] is True
    assert first["bootstrap_inventory_status"] == "closed"
    assert second["history_discovery_ran"] is False
    assert counting.inventory_calls == 1
    assert counting.refresh_calls == 1
    # One bounded read builds the shared history preview and one schedules the
    # Route projection. The unchanged second reconcile reuses both facts.
    assert counting.read_calls == 2


def test_user_history_requires_route_triage_before_projection_claim(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="user-history-triage",
        boundary_at=workspace.enabled_at,
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    ) == []
    claimed = runtime.claim_history_triage_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(claimed) == 1
    preview = claimed[0]["preview"]
    assert preview["triage_kind"] == "owner_work_knowledge"
    assert preview["screening_only"] is True
    assert [
        item["cursor"] for item in preview["owner_turn_candidates"]
    ] == [1, 3, 5]

    committed = runtime.commit_history_triage(
        route_scope="user_distillation",
        binding_id=claimed[0]["binding_id"],
        lease_token=claimed[0]["lease_token"],
        preview_digest=claimed[0]["preview_digest"],
        decision="rejected",
        reason="only transient project execution",
    )

    assert committed["status"] == "rejected"
    assert runtime.due_projection_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )["due_count"] == 0
    with sqlite3.connect(runtime.db_path) as connection:
        status, projection_json = connection.execute(
            "SELECT status, projection_json FROM projection_tasks"
        ).fetchone()
    assert (status, projection_json) == ("triage_rejected", "{}")


def test_progress_ten_thousand_message_history_uses_one_bounded_preview_unit(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    locator = tmp_path / "private-progress-history.jsonl"
    locator.write_text("opaque", encoding="utf-8")
    observed_at = datetime.now(timezone.utc).isoformat()
    messages = [
        TranscriptMessage(
            cursor=index,
            role=(
                "summary"
                if index % 97 == 0
                else "user"
                if index % 2 == 1
                else "assistant"
            ),
            text=f"bounded-progress-history-{index}",
            content_hash=sha256_text(f"progress-history-{index}"),
            timestamp=observed_at,
        )
        for index in range(1, 10_001)
    ]
    source = TranscriptSource(
        source_id="history_progress_large",
        agent_name="fake",
        locator=str(locator.resolve()),
        workspace_id=workspace.workspace_id,
        end_cursor=10_000,
        binding_evidence=["workspace_binding_verified"],
        modified_at_ns=locator.stat().st_mtime_ns,
        size_bytes=locator.stat().st_size,
        metadata={
            "current_os_user_only": True,
            "projection_version": "fake.progress.v1",
            "retained_from_cursor": 1,
        },
    )
    resolvers = CountingResolverRegistry(source, messages)
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=resolvers,
        projection_profiles={
            "public_project_work_progress": (
                PUBLIC_PROJECT_WORK_PROGRESS_PROFILE
            )
        },
    )
    runtime.ensure_adoption(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="progress-bounded-history",
        boundary_at=workspace.enabled_at,
    )

    reconciled = runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )

    assert reconciled["history_discovery_exhausted"] is True
    assert reconciled["next_history_discovery_at_epoch"] == 0
    # Head, tail and all uniform slices are extracted from one immutable
    # resolver snapshot; no intermediate forty-message task is constructed.
    assert resolvers.sampled_range_calls == 1
    assert resolvers.read_calls == 0
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks"
        ).fetchone()[0] == 0
    triage = runtime.claim_history_triage_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(triage) == 1
    preview = triage[0]["preview"]
    assert preview["bounded_sampling"] is True
    assert (
        preview["sampling"]["full_window_materialized_in_preview"]
        is False
    )
    assert preview["sampling"]["full_window_sent_to_llm"] is False
    assert preview["sampling"]["cold_snapshot_parse_limit"] == 1
    assert preview["sampling"]["resolver_batch_calls"] == 1
    assert preview["sampling"]["resolver_batch_call_limit"] == 1
    assert preview["sampling"]["resolver_range_count"] <= 14
    assert preview["sampling"]["resolver_range_limit"] == 14
    assert len(preview["native_summaries"]) <= 3
    assert len(preview["first_turns"]) <= 3
    assert len(preview["latest_turns"]) <= 4
    assert len(preview["owner_turn_candidates"]) <= 12
    assert all(
        item["role"] in {"assistant", "summary"}
        for item in [*preview["first_turns"], *preview["latest_turns"]]
    )
    owner_identities = {
        (item["cursor"], item["content_hash"])
        for item in preview["owner_turn_candidates"]
    }
    context_identities = {
        (item["cursor"], item["content_hash"])
        for item in [*preview["first_turns"], *preview["latest_turns"]]
    }
    assert owner_identities.isdisjoint(context_identities)
    assert all(
        item["timestamp"] and item["content_hash"]
        for item in preview["owner_turn_candidates"]
    )

    committed = runtime.commit_history_triage(
        route_scope="public_project_work_progress",
        binding_id=triage[0]["binding_id"],
        lease_token=triage[0]["lease_token"],
        preview_digest=triage[0]["preview_digest"],
        decision="relevant",
        work_package_affinity_ids=["work-package-a"],
        reason="sampled owner turns may contain project progress",
    )

    assert committed["history_projection_mode"] == "bounded_preview"
    assert committed["cursor_range"] == "1:10000"
    with sqlite3.connect(runtime.db_path) as connection:
        rows = connection.execute(
            """SELECT cursor_from, cursor_to, status, projection_json
               FROM projection_tasks ORDER BY created_at, processing_unit_id"""
        ).fetchall()
    assert [(row[0], row[1], row[2]) for row in rows] == [
        (0, 10_000, "pending"),
    ]
    projection = json.loads(rows[0][3])
    assert projection["coverage"]["work_package_affinity_ids"] == [
        "work-package-a"
    ]

    claimed = runtime.claim_projection_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(claimed) == 1
    projection = claimed[0]
    assert projection["cursor_range"] == "1:10000"
    assert projection["message_count"] <= 22
    assert projection["coverage"]["full_history_replayed"] is False
    assert projection["coverage"]["history_projection_mode"] == (
        "bounded_preview"
    )
    assert any(
        item["role"] == "user"
        and item["evidence_role"] == "owner_statement"
        for item in projection["projected_messages"]
    )
    assert all(
        item["evidence_role"]
        == (
            "owner_statement"
            if item["role"] == "user"
            else "agent_progress_report"
            if item["role"] == "assistant"
            else "context_only"
        )
        for item in projection["projected_messages"]
    )
    runtime.validate_claimed_projection(
        projection,
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        endpoint_id=identity.local_device_id,
        projection_version=(
            PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
        ),
    )
    runtime.commit_processing_unit(
        route_scope="public_project_work_progress",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        target_receipts=[],
    )

    with sqlite3.connect(runtime.db_path) as connection:
        committed_cursor, status = connection.execute(
            "SELECT committed_cursor, status FROM consumer_bindings"
        ).fetchone()
    assert (committed_cursor, status) == (10_000, "complete")
    assert runtime.is_route_backlog_caught_up(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    ) is True

    for index in range(10_001, 10_011):
        messages.append(
            TranscriptMessage(
                cursor=index,
                role="user" if index % 2 else "assistant",
                text=f"incremental-progress-{index}",
                content_hash=sha256_text(f"incremental-progress-{index}"),
                timestamp=observed_at,
            )
        )
    source.end_cursor = 10_010
    incremental_reconcile = runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )
    assert incremental_reconcile["scheduled"] == 1
    assert incremental_reconcile["history_discovery_ran"] is False
    assert incremental_reconcile["next_history_discovery_at_epoch"] == 0
    assert resolvers.inventory_calls == 1
    assert runtime.due_history_triage_work(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )["due_count"] == 0
    incremental = runtime.claim_projection_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(incremental) == 1
    assert incremental[0]["cursor_range"] == "10001:10010"
    assert incremental[0]["coverage"].get("history_projection_mode") is None
    assert incremental[0]["coverage"].get("full_history_replayed") is None


@pytest.mark.parametrize("agent_name", ["codex", "claude-code"])
def test_progress_preview_cold_cache_parses_once_through_one_batch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent_name: str,
) -> None:
    monkeypatch.setattr(
        conversation_sources_module,
        "SAFE_MESSAGE_CACHE_MAX_CHARS",
        1,
    )
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    observed_at = datetime.now(timezone.utc).isoformat()
    observed_epoch = int(datetime.now(timezone.utc).timestamp())

    if agent_name == "codex":
        rows: list[dict] = [
            {
                "timestamp": observed_at,
                "type": "session_meta",
                "payload": {
                    "id": "progress-cold-cache-session",
                    "cwd": str(workspace_root),
                },
            }
        ]
        for index in range(120):
            rows.extend(
                [
                    {
                        "timestamp": observed_at,
                        "type": "response_item",
                        "cwd": str(workspace_root),
                        "payload": {
                            "type": "message",
                            "role": "user",
                            "content": [
                                {
                                    "type": "input_text",
                                    "text": f"project progress owner turn {index}",
                                }
                            ],
                        },
                    },
                    {
                        "timestamp": observed_at,
                        "type": "event_msg",
                        "cwd": str(workspace_root),
                        "payload": {
                            "type": "task_started",
                            "started_at": observed_epoch,
                            "turn_id": f"turn-{index}",
                        },
                    },
                    {
                        "timestamp": observed_at,
                        "type": "event_msg",
                        "cwd": str(workspace_root),
                        "payload": {
                            "type": "task_complete",
                            "completed_at": observed_epoch,
                            "turn_id": f"turn-{index}",
                            "last_agent_message": f"progress answer {index}",
                        },
                    },
                ]
            )

        class ColdCodexResolver(CodexHistoryResolver):
            def __init__(self, root: Path) -> None:
                super().__init__(root)
                self.full_parse_calls = 0
                self.projected_snapshot_calls = 0
                self.sampled_batch_calls = 0
                self.preview_full_parse_calls = 0
                self.preview_projected_snapshot_calls = 0

            def _scan_codex_file(self, *args, **kwargs):
                self.full_parse_calls += 1
                return super()._scan_codex_file(*args, **kwargs)

            def _projected_messages_for_snapshot(self, *args, **kwargs):
                self.projected_snapshot_calls += 1
                return super()._projected_messages_for_snapshot(
                    *args,
                    **kwargs,
                )

            def read_sampled_ranges(self, *args, **kwargs):
                self.sampled_batch_calls += 1
                parse_before = self.full_parse_calls
                snapshot_before = self.projected_snapshot_calls
                result = super().read_sampled_ranges(*args, **kwargs)
                self.preview_full_parse_calls += (
                    self.full_parse_calls - parse_before
                )
                self.preview_projected_snapshot_calls += (
                    self.projected_snapshot_calls - snapshot_before
                )
                return result

        resolver = ColdCodexResolver(history_root)
    else:
        rows = []
        for index in range(120):
            rows.extend(
                [
                    {
                        "timestamp": observed_at,
                        "type": "user",
                        "cwd": str(workspace_root),
                        "message": {
                            "role": "user",
                            "content": f"project progress owner turn {index}",
                        },
                    },
                    {
                        "timestamp": observed_at,
                        "type": "assistant",
                        "cwd": str(workspace_root),
                        "message": {
                            "role": "assistant",
                            "content": f"progress answer {index}",
                        },
                    },
                ]
            )

        class ColdClaudeResolver(ClaudeHistoryResolver):
            def __init__(self, root: Path) -> None:
                super().__init__(root)
                self.full_parse_calls = 0
                self.projected_snapshot_calls = 0
                self.sampled_batch_calls = 0
                self.preview_full_parse_calls = 0
                self.preview_projected_snapshot_calls = 0

            def iter_messages(self, *args, **kwargs):
                self.full_parse_calls += 1
                yield from super().iter_messages(*args, **kwargs)

            def _projected_messages_for_snapshot(self, *args, **kwargs):
                self.projected_snapshot_calls += 1
                return super()._projected_messages_for_snapshot(
                    *args,
                    **kwargs,
                )

            def read_sampled_ranges(self, *args, **kwargs):
                self.sampled_batch_calls += 1
                parse_before = self.full_parse_calls
                snapshot_before = self.projected_snapshot_calls
                result = super().read_sampled_ranges(*args, **kwargs)
                self.preview_full_parse_calls += (
                    self.full_parse_calls - parse_before
                )
                self.preview_projected_snapshot_calls += (
                    self.projected_snapshot_calls - snapshot_before
                )
                return result

        resolver = ColdClaudeResolver(history_root)

    transcript.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows)
        + "\n",
        encoding="utf-8",
    )
    registry = AgentHistoryResolverRegistry(resolvers=[resolver])
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=registry,
        projection_profiles={
            "public_project_work_progress": (
                PUBLIC_PROJECT_WORK_PROGRESS_PROFILE
            )
        },
    )
    runtime.ensure_adoption(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch=f"progress-cold-cache-{agent_name}",
        boundary_at=workspace.enabled_at,
    )

    runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )
    triage = runtime.claim_history_triage_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )

    assert len(triage) == 1
    preview = triage[0]["preview"]
    assert resolver.sampled_batch_calls == 1
    assert resolver.preview_projected_snapshot_calls == 1
    assert resolver.preview_full_parse_calls == 1
    assert resolver._message_cache == {}
    assert preview["sampling"]["resolver_batch_calls"] == 1
    assert preview["sampling"]["resolver_range_count"] <= 14
    assert len(preview["native_summaries"]) <= 3
    assert len(preview["first_turns"]) <= 3
    assert len(preview["latest_turns"]) <= 4
    assert len(preview["owner_turn_candidates"]) <= 12
    assert all(
        len(item["excerpt"]) <= 220
        for item in preview["owner_turn_candidates"]
    )


@pytest.mark.parametrize("decision", ["relevant", "uncertain"])
def test_progress_long_owner_after_context_is_truncated_but_not_dropped(
    tmp_path: Path,
    decision: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    observed_at = datetime.now(timezone.utc).isoformat()
    long_owner = "项目进展：" + ("进" * 70_000)
    transcript = history_root / "long-owner.jsonl"
    transcript.write_text(
        "\n".join(
            json.dumps(item, ensure_ascii=False)
            for item in (
                {
                    "timestamp": observed_at,
                    "cwd": str(workspace_root),
                    "role": "assistant",
                    "content": "bounded context before the owner turn",
                },
                {
                    "timestamp": observed_at,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": long_owner,
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )

    class LongMessageResolver(JsonlAgentResolver):
        agent_name = "long-message"

        def iter_messages(
            self,
            path,
            history_since_at="",
            *,
            execution_guard=None,
        ):
            del path, history_since_at
            guard = execution_guard or (lambda: None)
            guard()
            yield TranscriptMessage(
                cursor=1,
                role="assistant",
                text="bounded context before the owner turn",
                content_hash=sha256_text(
                    "assistant:bounded context before the owner turn"
                ),
                timestamp=observed_at,
            )
            guard()
            yield TranscriptMessage(
                cursor=2,
                role="user",
                text=long_owner,
                content_hash=sha256_text(f"user:{long_owner}"),
                timestamp=observed_at,
            )

    resolver = LongMessageResolver(history_root)
    registry = AgentHistoryResolverRegistry(resolvers=[resolver])
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=registry,
        projection_profiles={
            "public_project_work_progress": (
                PUBLIC_PROJECT_WORK_PROGRESS_PROFILE
            )
        },
    )
    adopted = runtime.ensure_adoption(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch=f"progress-long-owner-{decision}",
        boundary_at=workspace.enabled_at,
    )
    inventory = registry.inventory(
        workspace,
        history_since_at=str(adopted["history_since_at"]),
        source_limit=200,
    )
    source = inventory.sources[0]
    sampled = registry.read_sampled_ranges(
        source,
        [
            TranscriptRangeRequest(
                cursor_from=0,
                cursor_to=source.end_cursor,
                max_messages=2,
                max_chars=64_000,
                max_message_chars=600,
            )
        ],
    )[0]
    assert [message.role for message in sampled.messages] == [
        "assistant",
        "user",
    ]
    assert len(sampled.messages[1].text) == 600
    assert sampled.messages[1].content_hash == sha256_text(
        f"user:{long_owner}"
    )
    assert sampled.coverage["message_text_truncated"] is True
    assert sampled.coverage["message_text_truncated_cursors"] == [2]
    assert sampled.coverage[
        "truncated_message_content_hash_preserved"
    ] is True

    runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )
    triage = runtime.claim_history_triage_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    preview = triage["preview"]
    assert len(preview["owner_turn_candidates"]) == 1
    assert preview["owner_turn_candidates"][0]["cursor"] == 2
    assert preview["owner_turn_candidates"][0]["excerpt"] == (
        long_owner[:220]
    )
    assert preview["owner_turn_candidates"][0][
        "content_hash"
    ] == sha256_text(f"user:{long_owner}")

    committed = runtime.commit_history_triage(
        route_scope="public_project_work_progress",
        binding_id=triage["binding_id"],
        lease_token=triage["lease_token"],
        preview_digest=triage["preview_digest"],
        decision=decision,
        work_package_affinity_ids=["work-package-a"],
        reason="long owner evidence remains eligible",
    )
    assert committed["status"] == "relevant"
    claimed = runtime.claim_projection_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(claimed) == 1
    assert claimed[0]["text"] == long_owner[:220]


def test_progress_relevant_history_with_agent_report_is_projected(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    locator = tmp_path / "assistant-only-progress-history.jsonl"
    locator.write_text("opaque", encoding="utf-8")
    observed_at = datetime.now(timezone.utc).isoformat()
    messages = [
        TranscriptMessage(
            index,
            "assistant",
            f"context-only-{index}",
            sha256_text(f"context-only-{index}"),
            observed_at,
        )
        for index in range(1, 101)
    ]
    source = TranscriptSource(
        source_id="history_progress_context_only",
        agent_name="fake",
        locator=str(locator.resolve()),
        workspace_id=workspace.workspace_id,
        end_cursor=100,
        binding_evidence=["workspace_binding_verified"],
        modified_at_ns=locator.stat().st_mtime_ns,
        size_bytes=locator.stat().st_size,
        metadata={
            "current_os_user_only": True,
            "projection_version": "fake.progress.v1",
            "retained_from_cursor": 1,
        },
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=FakeResolverRegistry(source, messages),
        projection_profiles={
            "public_project_work_progress": (
                PUBLIC_PROJECT_WORK_PROGRESS_PROFILE
            )
        },
    )
    runtime.ensure_adoption(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="progress-context-only-history",
        boundary_at=workspace.enabled_at,
    )
    runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )
    triage = runtime.claim_history_triage_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    result = runtime.commit_history_triage(
        route_scope="public_project_work_progress",
        binding_id=triage["binding_id"],
        lease_token=triage["lease_token"],
        preview_digest=triage["preview_digest"],
        decision="uncertain",
        work_package_affinity_ids=["work-package-a"],
        reason="context cannot establish owner evidence",
    )

    assert result["status"] == "relevant"
    agent_projection = runtime.claim_projection_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(agent_projection) == 1
    assert agent_projection[0]["text"] == ""
    assert all(
        item["evidence_role"] == "agent_progress_report"
        for item in agent_projection[0]["projected_messages"]
    )
    runtime.commit_processing_unit(
        route_scope="public_project_work_progress",
        processing_unit_id=agent_projection[0]["processing_unit_id"],
        lease_token=agent_projection[0]["lease_token"],
        target_receipts=[],
    )

    messages.append(
        TranscriptMessage(
            101,
            "user",
            "new incremental owner progress",
            sha256_text("new incremental owner progress"),
            observed_at,
        )
    )
    source.end_cursor = 101
    incremental_reconcile = runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )
    assert incremental_reconcile["scheduled"] == 1
    assert runtime.due_history_triage_work(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )["due_count"] == 0
    incremental = runtime.claim_projection_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(incremental) == 1
    assert incremental[0]["cursor_range"] == "101:101"
    assert incremental[0]["coverage"].get("history_projection_mode") is None


def test_relevant_user_source_retriages_only_after_prior_range_commits(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="user-incremental-retriage",
    )
    while True:
        claimed = runtime.claim_projection_batch(
            route_scope="user_distillation",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=1,
        )
        if not claimed:
            break
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=claimed[0]["processing_unit_id"],
            lease_token=claimed[0]["lease_token"],
            target_receipts=[],
        )
        runtime.reconcile(
            route_scope="user_distillation",
            identity=identity,
            workspace=workspace,
        )

    observed_at = datetime.now(timezone.utc).isoformat()
    source.end_cursor = 7
    runtime.resolvers.messages.extend(
        [
            TranscriptMessage(
                6,
                "user",
                "我又重新测试了一次，你看看",
                sha256_text("incremental-m6"),
                observed_at,
            ),
            TranscriptMessage(
                7,
                "assistant",
                "已检查",
                sha256_text("incremental-m7"),
                observed_at,
            ),
        ]
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    due = runtime.due_history_triage_work(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert due["due_count"] == 1
    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    ) == []
    triage = runtime.claim_history_triage_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert [
        item["cursor"]
        for item in triage[0]["preview"]["owner_turn_candidates"]
    ] == [6]
    with sqlite3.connect(runtime.db_path) as connection:
        status, closed_at, next_discovery = connection.execute(
            "SELECT bootstrap_inventory_status, bootstrap_closed_at, next_history_discovery_at_epoch FROM adoptions WHERE is_current=1"
        ).fetchone()
    assert status == "closed"
    assert closed_at
    assert next_discovery > 0


def test_history_discovery_reads_one_durable_candidate_page_then_continues(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    observed_at = datetime.now(timezone.utc).isoformat()
    for index in range(HISTORY_DISCOVERY_PAGE_SIZE + 5):
        (history_root / f"session-{index:04d}.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": observed_at,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": f"owner-method-{index}",
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    class CountingPagedResolver(JsonlAgentResolver):
        agent_name = "paged-history"

        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.inventory_requests: list[tuple[str, int]] = []
            self.binding_evidence_calls = 0

        def binding_evidence(
            self,
            path,
            workspace,
            *,
            execution_guard=None,
        ):
            self.binding_evidence_calls += 1
            return super().binding_evidence(
                path,
                workspace,
                execution_guard=execution_guard,
            )

        def inventory(
            self,
            workspace,
            history_since_at="",
            *,
            execution_guard=None,
            source_after="",
            source_limit=0,
        ):
            self.inventory_requests.append((source_after, source_limit))
            return super().inventory(
                workspace,
                history_since_at=history_since_at,
                execution_guard=execution_guard,
                source_after=source_after,
                source_limit=source_limit,
            )

    resolver = CountingPagedResolver(history_root)
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[resolver]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="paged-history",
        boundary_at=workspace.enabled_at,
    )

    first = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert resolver.inventory_requests == [("", HISTORY_DISCOVERY_PAGE_SIZE)]
    assert resolver.binding_evidence_calls == HISTORY_DISCOVERY_PAGE_SIZE
    assert first["history_discovery_ran"] is True
    assert first["history_discovery_exhausted"] is False
    assert first["sources"] == HISTORY_DISCOVERY_PAGE_SIZE
    first_page = next(
        item
        for item in first["coverage"]
        if item["agent_name"] == "agent-history-page"
    )
    assert first_page["details"]["candidate_scanned"] == HISTORY_DISCOVERY_PAGE_SIZE
    assert first_page["details"]["next_cursor"]
    with sqlite3.connect(runtime.db_path) as connection:
        bootstrap_status, first_cursor, continuation_at = connection.execute(
            "SELECT bootstrap_inventory_status, history_discovery_cursor, next_history_discovery_at_epoch FROM adoptions WHERE is_current=1"
        ).fetchone()
    assert bootstrap_status == "pending"
    assert first_cursor == first_page["details"]["next_cursor"]
    assert continuation_at > int(datetime.now(timezone.utc).timestamp())
    assert first["next_history_discovery_at_epoch"] == continuation_at
    assert runtime.is_route_backlog_caught_up(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    ) is False

    immediate = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert immediate["history_discovery_ran"] is False
    assert immediate["next_history_discovery_at_epoch"] == continuation_at
    assert resolver.inventory_requests == [("", HISTORY_DISCOVERY_PAGE_SIZE)]

    with sqlite3.connect(runtime.db_path) as connection:
        connection.execute(
            "UPDATE adoptions SET next_history_discovery_at_epoch=1 WHERE is_current=1"
        )
    continued = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert resolver.inventory_requests == [
        ("", HISTORY_DISCOVERY_PAGE_SIZE),
        (first_cursor, HISTORY_DISCOVERY_PAGE_SIZE),
    ]
    assert continued["history_discovery_ran"] is True
    assert continued["history_discovery_exhausted"] is True
    assert continued["sources"] == HISTORY_DISCOVERY_PAGE_SIZE + 5
    continued_page = next(
        item
        for item in continued["coverage"]
        if item["agent_name"] == "agent-history-page"
    )
    assert continued_page["details"]["candidate_scanned"] == 5
    assert continued_page["details"]["next_cursor"] == ""
    with sqlite3.connect(runtime.db_path) as connection:
        final_status, final_cursor, next_full_discovery = connection.execute(
            "SELECT bootstrap_inventory_status, history_discovery_cursor, next_history_discovery_at_epoch FROM adoptions WHERE is_current=1"
        ).fetchone()
    assert final_status == "closed"
    assert final_cursor == ""
    assert continued["next_history_discovery_at_epoch"] == next_full_discovery
    assert next_full_discovery >= (
        int(datetime.now(timezone.utc).timestamp())
        + HISTORY_DISCOVERY_INTERVAL_SECONDS
        - 5
    )

    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert len(resolver.inventory_requests) == 2


def test_history_registry_page_cursor_follows_resolver_order_not_agent_sort(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    state = LocalState(tmp_path / "local", tmp_path / "team")
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    observed_at = datetime.now(timezone.utc).isoformat()

    class NamedResolver(JsonlAgentResolver):
        def __init__(self, root: Path, agent_name: str) -> None:
            super().__init__(root)
            self.agent_name = agent_name
            self.inventory_calls = 0

        def inventory(self, *args, **kwargs):
            self.inventory_calls += 1
            return super().inventory(*args, **kwargs)

    def write_history(root: Path, count: int) -> None:
        root.mkdir()
        for index in range(count):
            (root / f"session-{index}.jsonl").write_text(
                json.dumps(
                    {
                        "timestamp": observed_at,
                        "cwd": str(workspace_root),
                        "role": "user",
                        "content": f"method-{root.name}-{index}",
                    }
                )
                + "\n",
                encoding="utf-8",
            )

    first_root = tmp_path / "first"
    second_root = tmp_path / "second"
    write_history(first_root, 2)
    write_history(second_root, 1)
    first_resolver = NamedResolver(first_root, "z-first-by-contract")
    second_resolver = NamedResolver(second_root, "a-second-by-contract")
    registry = AgentHistoryResolverRegistry(
        resolvers=[first_resolver, second_resolver]
    )

    first_page = registry.inventory(
        workspace,
        history_since_at="2000-01-01T00:00:00+00:00",
        source_limit=2,
    )
    first_page_contract = next(
        item
        for item in first_page.coverage
        if item.agent_name == "agent-history-page"
    )
    assert {item.agent_name for item in first_page.sources} == {
        "z-first-by-contract"
    }
    assert first_page_contract.details["exhausted"] is False
    assert first_page_contract.details["next_cursor"] == "a-second-by-contract|"
    assert first_resolver.inventory_calls == 1
    assert second_resolver.inventory_calls == 0

    second_page = registry.inventory(
        workspace,
        history_since_at="2000-01-01T00:00:00+00:00",
        source_after=first_page_contract.details["next_cursor"],
        source_limit=2,
    )
    second_page_contract = next(
        item
        for item in second_page.coverage
        if item.agent_name == "agent-history-page"
    )
    assert [item.agent_name for item in second_page.sources] == [
        "a-second-by-contract"
    ]
    assert second_page_contract.details["exhausted"] is True
    assert second_page_contract.details["next_cursor"] == ""
    assert first_resolver.inventory_calls == 1
    assert second_resolver.inventory_calls == 1


def test_jsonl_candidate_snapshot_reuses_ordered_pages_until_sliding_expiry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    state = LocalState(tmp_path / "local", tmp_path / "team")
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    observed_at = datetime.now(timezone.utc).isoformat()
    for index in range(5):
        (history_root / f"session-{index}.jsonl").write_text(
            json.dumps(
                {
                    "timestamp": observed_at,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": f"candidate-{index}",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    class CandidateCountingResolver(JsonlAgentResolver):
        agent_name = "candidate-counting"

        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.candidate_enumerations = 0

        def candidate_files(self, *args, **kwargs):
            self.candidate_enumerations += 1
            yield from super().candidate_files(*args, **kwargs)

    clock = [100.0]
    monkeypatch.setattr(
        conversation_sources_module.time,
        "monotonic",
        lambda: clock[0],
    )
    resolver = CandidateCountingResolver(history_root)
    registry = AgentHistoryResolverRegistry(resolvers=[resolver])
    history_since_at = "2000-01-01T00:00:00+00:00"

    first = registry.inventory(
        workspace,
        history_since_at=history_since_at,
        source_limit=2,
    )
    first_page = next(
        item
        for item in first.coverage
        if item.agent_name == "agent-history-page"
    )
    first_resolver_coverage = next(
        item
        for item in first.coverage
        if item.agent_name == resolver.agent_name
    )
    assert resolver.candidate_enumerations == 1
    assert first_resolver_coverage.details[
        "candidate_snapshot_reused"
    ] is False
    assert first_resolver_coverage.details[
        "candidate_snapshot_ttl_seconds"
    ] > 60 * 60
    assert first_page.details["exhausted"] is False

    cached_snapshot = next(iter(resolver._candidate_snapshots.values()))[1]
    cached_snapshot.paths[2].unlink()
    (history_root / "new-after-snapshot.jsonl").write_text(
        json.dumps(
            {
                "timestamp": observed_at,
                "cwd": str(workspace_root),
                "role": "user",
                "content": "must wait for a new candidate snapshot",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    clock[0] += 60 * 60 + 100
    second = registry.inventory(
        workspace,
        history_since_at=history_since_at,
        source_after=str(first_page.details["next_cursor"]),
        source_limit=2,
    )
    second_page = next(
        item
        for item in second.coverage
        if item.agent_name == "agent-history-page"
    )
    second_resolver_coverage = next(
        item
        for item in second.coverage
        if item.agent_name == resolver.agent_name
    )
    assert resolver.candidate_enumerations == 1
    assert second_resolver_coverage.details[
        "candidate_snapshot_reused"
    ] is True
    assert second_resolver_coverage.details["candidate_scanned"] == 2
    assert len(second.sources) == 1

    clock[0] += 60 * 60 + 100
    third = registry.inventory(
        workspace,
        history_since_at=history_since_at,
        source_after=str(second_page.details["next_cursor"]),
        source_limit=2,
    )
    third_resolver_coverage = next(
        item
        for item in third.coverage
        if item.agent_name == resolver.agent_name
    )
    assert resolver.candidate_enumerations == 1
    assert third_resolver_coverage.details[
        "candidate_snapshot_reused"
    ] is True
    assert all(
        source.locator != str(
            (history_root / "new-after-snapshot.jsonl").resolve()
        )
        for source in third.sources
    )

    clock[0] += (
        conversation_sources_module.HISTORY_CANDIDATE_SNAPSHOT_TTL_SECONDS
        + 1
    )
    refreshed = registry.inventory(
        workspace,
        history_since_at=history_since_at,
        source_limit=20,
    )
    refreshed_resolver_coverage = next(
        item
        for item in refreshed.coverage
        if item.agent_name == resolver.agent_name
    )
    assert resolver.candidate_enumerations == 2
    assert refreshed_resolver_coverage.details[
        "candidate_snapshot_reused"
    ] is False
    assert any(
        source.locator
        == str((history_root / "new-after-snapshot.jsonl").resolve())
        for source in refreshed.sources
    )


def test_exact_event_boundary_shares_inventory_and_safe_message_projection(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    state = LocalState(tmp_path / "local", tmp_path / "team")
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    transcript.write_text(
        json.dumps(
            {
                "timestamp": "2026-07-20T10:00:00+00:00",
                "cwd": str(workspace_root),
                "role": "user",
                "content": "route-neutral history snapshot",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class CountingResolver(JsonlAgentResolver):
        agent_name = "counting"

        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.inventory_calls = 0
            self.message_scan_calls = 0

        def inventory(self, *args, **kwargs):
            self.inventory_calls += 1
            return super().inventory(*args, **kwargs)

        def iter_messages(self, *args, **kwargs):
            self.message_scan_calls += 1
            yield from super().iter_messages(*args, **kwargs)

    resolver = CountingResolver(history_root)
    registry = AgentHistoryResolverRegistry(resolvers=[resolver])
    boundary = "2026-06-20T10:00:00+00:00"

    first = registry.inventory(
        workspace,
        history_since_at=boundary,
        source_limit=200,
    )
    first.sources[0].metadata["route_specific_mutation"] = True
    first_chunk = registry.read_chunk(
        first.sources[0],
        0,
        first.sources[0].end_cursor,
        20,
        24_000,
    )
    second = registry.inventory(
        workspace,
        history_since_at=boundary,
        source_limit=200,
    )
    page = next(
        item
        for item in second.coverage
        if item.agent_name == "agent-history-page"
    )

    assert resolver.inventory_calls == 1
    assert resolver.message_scan_calls == 1
    assert first_chunk.messages[0].text == (
        "route-neutral history snapshot"
    )
    assert page.details["shared_inventory_reused"] is True
    assert "route_specific_mutation" not in second.sources[0].metadata

    registry.inventory(
        workspace,
        history_since_at="2026-06-20T10:00:01+00:00",
        source_limit=200,
    )
    assert resolver.inventory_calls == 2


@pytest.mark.parametrize("read_mode", ["chunk", "sampled_ranges"])
def test_cached_history_read_fails_closed_when_snapshot_changes_after_precheck(
    tmp_path: Path,
    read_mode: str,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    state = LocalState(tmp_path / "local", tmp_path / "team")
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    observed_at = datetime.now(timezone.utc).isoformat()
    transcript.write_text(
        json.dumps(
            {
                "timestamp": observed_at,
                "cwd": str(workspace_root),
                "role": "user",
                "content": "stable cached owner message",
            }
        )
        + "\n",
        encoding="utf-8",
    )

    class MutatingCacheHitResolver(JsonlAgentResolver):
        agent_name = "mutating-cache-hit"

        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.mutate_on_snapshot_lookup = False

        def _projected_messages_for_snapshot(
            self,
            path,
            *args,
            **kwargs,
        ):
            if self.mutate_on_snapshot_lookup:
                self.mutate_on_snapshot_lookup = False
                with path.open("a", encoding="utf-8") as handle:
                    handle.write(
                        json.dumps(
                            {
                                "timestamp": observed_at,
                                "cwd": str(workspace_root),
                                "role": "user",
                                "content": "changed after precheck",
                            }
                        )
                        + "\n"
                    )
            return super()._projected_messages_for_snapshot(
                path,
                *args,
                **kwargs,
            )

    resolver = MutatingCacheHitResolver(history_root)
    registry = AgentHistoryResolverRegistry(resolvers=[resolver])
    inventory = registry.inventory(
        workspace,
        history_since_at="2000-01-01T00:00:00+00:00",
    )
    source = inventory.sources[0]
    assert resolver._message_cache
    resolver.mutate_on_snapshot_lookup = True

    with pytest.raises(OSError, match="history_source_snapshot_changed"):
        if read_mode == "chunk":
            registry.read_chunk(
                source,
                0,
                source.end_cursor,
                3,
                1_000,
            )
        else:
            registry.read_sampled_ranges(
                source,
                [
                    TranscriptRangeRequest(
                        cursor_from=0,
                        cursor_to=source.end_cursor,
                        max_messages=3,
                        max_chars=1_000,
                    )
                ],
            )


def test_shared_inventory_refreshes_only_the_changed_history_file(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    state = LocalState(tmp_path / "local", tmp_path / "team")
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    observed_at = "2026-07-20T10:00:00+00:00"
    transcripts = [history_root / "stable.jsonl", history_root / "active.jsonl"]
    for index, transcript in enumerate(transcripts):
        transcript.write_text(
            json.dumps(
                {
                    "timestamp": observed_at,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": f"history-{index}",
                }
            )
            + "\n",
            encoding="utf-8",
        )

    class RefreshCountingResolver(JsonlAgentResolver):
        agent_name = "refresh-counting"

        def __init__(self, root: Path) -> None:
            super().__init__(root)
            self.inventory_calls = 0
            self.refresh_calls: list[str] = []

        def inventory(self, *args, **kwargs):
            self.inventory_calls += 1
            return super().inventory(*args, **kwargs)

        def refresh_source(self, source, *args, **kwargs):
            self.refresh_calls.append(Path(source.locator).name)
            return super().refresh_source(source, *args, **kwargs)

    resolver = RefreshCountingResolver(history_root)
    registry = AgentHistoryResolverRegistry(resolvers=[resolver])
    boundary = "2026-06-20T10:00:00+00:00"
    first = registry.inventory(
        workspace,
        history_since_at=boundary,
        source_limit=200,
    )
    active = transcripts[1]
    with active.open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "timestamp": observed_at,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": "new active turn",
                }
            )
            + "\n"
        )

    second = registry.inventory(
        workspace,
        history_since_at=boundary,
        source_limit=200,
    )
    validation = next(
        item
        for item in second.coverage
        if item.agent_name == "agent-history-cache-validation"
    )

    assert resolver.inventory_calls == 1
    assert resolver.refresh_calls == ["active.jsonl"]
    assert validation.details["changed_sources"] == 1
    assert validation.details["refreshed_sources"] == 1
    assert validation.details["deferred_sources"] == 0
    assert sorted(source.end_cursor for source in first.sources) == [1, 1]
    assert sorted(source.end_cursor for source in second.sources) == [1, 2]


def test_volatile_history_source_defers_only_itself_and_catches_up(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    observed_at = datetime.now(timezone.utc).isoformat()
    messages = [
        TranscriptMessage(1, "user", "先比较方案", sha256_text("one"), observed_at),
        TranscriptMessage(2, "assistant", "再验证", sha256_text("two"), observed_at),
    ]
    sources: list[TranscriptSource] = []
    for name in ("volatile", "stable"):
        locator = tmp_path / f"{name}.jsonl"
        locator.write_text(name, encoding="utf-8")
        sources.append(
            TranscriptSource(
                source_id=f"history_{name}",
                agent_name="fake",
                locator=str(locator.resolve()),
                workspace_id=workspace.workspace_id,
                end_cursor=2,
                binding_evidence=["workspace_binding_verified"],
                modified_at_ns=locator.stat().st_mtime_ns,
                size_bytes=locator.stat().st_size,
                metadata={
                    "current_os_user_only": True,
                    "projection_version": "fake.v1",
                    "retained_from_cursor": 1,
                },
            )
        )

    class TwoSourceResolver(FakeResolverRegistry):
        def __init__(self) -> None:
            super().__init__(sources[0], messages)
            self.volatile = True

        def inventory(
            self,
            workspace,
            history_since_at="",
            *,
            execution_guard=None,
            source_after="",
            source_limit=0,
        ):
            guard = execution_guard or (lambda: None)
            guard()
            selected = [] if source_after else list(sources)
            return SourceInventory(
                selected,
                [
                    ResolverCoverage(
                        "fake",
                        "complete",
                        source_count=len(selected),
                        details={
                            "candidate_scanned": len(selected),
                            "candidate_scan_cursor": "",
                            "candidate_scan_exhausted": True,
                        },
                    ),
                    ResolverCoverage(
                        "agent-history-page",
                        "complete",
                        source_count=len(selected),
                        details={
                            "candidate_scanned": len(selected),
                            "next_cursor": "",
                            "exhausted": True,
                        },
                    ),
                ],
                sha256_text("two-sources"),
            )

        def refresh_sources(self, sources, *args, **kwargs):
            return SourceInventory(list(sources), [], sha256_text("two-sources"))

        def read_chunk(self, source, *args, **kwargs):
            if self.volatile and source.source_id == "history_volatile":
                raise OSError("history_source_snapshot_changed")
            return super().read_chunk(source, *args, **kwargs)

    resolver = TwoSourceResolver()
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=resolver,
        projection_profiles={"design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="design_thinking",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="volatile-source-test",
        boundary_at=workspace.enabled_at,
    )

    first = runtime.reconcile(
        route_scope="design_thinking",
        identity=identity,
        workspace=workspace,
    )
    with runtime.transaction() as connection:
        rows = connection.execute(
            "SELECT source_ref_id, triage_status, triage_preview_json "
            "FROM consumer_bindings ORDER BY source_ref_id"
        ).fetchall()

    assert first["status"] == "ok"
    assert first["deferred"] == 1
    assert first["scheduled"] == 1
    assert len(rows) == 2
    assert dict(rows[1]) == {
        "source_ref_id": "history_volatile",
        "triage_status": "retryable",
        "triage_preview_json": "{}",
    }
    assert len(
        runtime.claim_history_triage_batch(
            route_scope="design_thinking",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            limit=10,
        )
    ) == 1

    resolver.volatile = False
    second = runtime.reconcile(
        route_scope="design_thinking",
        identity=identity,
        workspace=workspace,
    )
    with runtime.transaction() as connection:
        recovered = connection.execute(
            "SELECT triage_status, triage_preview_json FROM consumer_bindings "
            "WHERE source_ref_id='history_volatile'"
        ).fetchone()
    assert second["status"] == "ok"
    assert second["deferred"] == 0
    assert recovered["triage_status"] == "pending"
    assert recovered["triage_preview_json"] != "{}"


def test_first_user_prompt_creates_pending_adoption_without_history_or_llm(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = sidecar.state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )

    class ForbiddenHistoryRuntime:
        inventory_calls = 0
        refresh_calls = 0
        read_calls = 0

        def inventory(self, *args, **kwargs):
            self.inventory_calls += 1
            raise AssertionError("ordinary_hook_must_not_inventory_history")

        def refresh_sources(self, *args, **kwargs):
            self.refresh_calls += 1
            raise AssertionError("ordinary_hook_must_not_refresh_history")

        def read_chunk(self, *args, **kwargs):
            self.read_calls += 1
            raise AssertionError("ordinary_hook_must_not_read_history")

    forbidden = ForbiddenHistoryRuntime()
    sidecar.conversation_runtime.resolvers = forbidden
    route = next(
        item
        for item in sidecar.route_registry.all_routes()
        if item.route_scope == "user_distillation"
    )

    class ForbiddenLLM:
        def __getattr__(self, name):
            raise AssertionError(f"ordinary_hook_must_not_call_llm:{name}")

    route.llm = ForbiddenLLM()
    policies = LocalPolicies(
        route_enabled=True,
        distill_enabled=True,
        hook_observation_enabled=True,
        artifact_index_enabled=True,
    )
    sidecar.state.save_policies(policies)
    policies = sidecar.state.get_policies()
    result = route.run_event(
        ContextEvent(
            actor_user_id=identity.user_id,
            action="agent_user_input_observed",
            source="test",
            workspace_path=workspace.root_path,
        ),
        identity,
        workspace,
        policies,
        execution_guard=lambda: None,
    )

    assert result["runtime_summary"]["llm_calls"] == 0
    assert forbidden.inventory_calls == 0
    assert forbidden.refresh_calls == 0
    assert forbidden.read_calls == 0
    with sqlite3.connect(sidecar.conversation_runtime.db_path) as connection:
        status = connection.execute(
            "SELECT bootstrap_inventory_status FROM adoptions WHERE route_scope='user_distillation' AND is_current=1"
        ).fetchone()[0]
    assert status == "pending"


def test_projection_batch_lease_renews_during_slow_processing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="slow-batch-lease",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    original_heartbeat = runtime.heartbeat_processing_unit
    heartbeat_calls = 0
    background_renewed = threading.Event()

    def counting_heartbeat(*, processing_unit_id, lease_token):
        nonlocal heartbeat_calls
        heartbeat_calls += 1
        result = original_heartbeat(
            processing_unit_id=processing_unit_id,
            lease_token=lease_token,
        )
        if heartbeat_calls >= 2:
            background_renewed.set()
        return result

    monkeypatch.setattr(runtime, "heartbeat_processing_unit", counting_heartbeat)
    authority_calls = 0

    def authority_guard() -> None:
        nonlocal authority_calls
        authority_calls += 1

    with runtime.projection_batch_lease(
        [projection],
        execution_guard=authority_guard,
        heartbeat_interval_seconds=0.1,
    ) as batch_guard:
        assert background_renewed.wait(timeout=2)
        batch_guard()

    assert heartbeat_calls >= 2
    assert authority_calls >= 3


def test_projection_batch_lease_keeps_siblings_alive_after_owned_release(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="released-batch-member",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    released_seen = threading.Event()
    original_released = runtime._processing_unit_lease_was_released

    def observed_release(**kwargs):
        result = original_released(**kwargs)
        if result:
            released_seen.set()
        return result

    monkeypatch.setattr(
        runtime,
        "_processing_unit_lease_was_released",
        observed_release,
    )
    with runtime.projection_batch_lease(
        [projection],
        heartbeat_interval_seconds=0.05,
    ) as batch_guard:
        runtime.continue_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=str(projection["processing_unit_id"]),
            lease_token=str(projection["lease_token"]),
            retry_at=(datetime.now(timezone.utc) + timedelta(seconds=30))
            .astimezone()
            .isoformat(timespec="seconds"),
        )
        assert released_seen.wait(timeout=2)
        batch_guard()


def test_projection_batch_lease_retries_transient_heartbeat_storage_error(
    tmp_path: Path,
    monkeypatch,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="transient-heartbeat-error",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    original_heartbeat = runtime.heartbeat_processing_unit
    heartbeat_calls = 0
    recovered = threading.Event()

    def flaky_heartbeat(*, processing_unit_id, lease_token):
        nonlocal heartbeat_calls
        heartbeat_calls += 1
        if heartbeat_calls == 2:
            raise sqlite3.OperationalError("database is busy")
        result = original_heartbeat(
            processing_unit_id=processing_unit_id,
            lease_token=lease_token,
        )
        if heartbeat_calls >= 3:
            recovered.set()
        return result

    monkeypatch.setattr(runtime, "heartbeat_processing_unit", flaky_heartbeat)
    with runtime.projection_batch_lease(
        [projection],
        heartbeat_interval_seconds=0.05,
    ) as batch_guard:
        assert recovered.wait(timeout=2)
        batch_guard()


def test_touching_unchanged_history_does_not_create_generation_or_replay(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    timestamp = datetime.now(timezone.utc).isoformat()
    transcript.write_text(
        json.dumps(
            {
                "timestamp": timestamp,
                "cwd": str(workspace_root),
                "role": "user",
                "content": "先调研，再验证。",
            },
            ensure_ascii=False,
        )
        + "\n",
        encoding="utf-8",
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            resolvers=[JsonlAgentResolver(history_root)],
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="stable-touch",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        target_receipts=[],
    )

    os.utime(transcript, None)
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    admit_pending_history_triage(runtime, identity, workspace)

    with sqlite3.connect(runtime.db_path) as connection:
        generation = connection.execute(
            "SELECT source_generation FROM source_catalog"
        ).fetchone()[0]
        binding_count = connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings"
        ).fetchone()[0]
        task_count = connection.execute(
            "SELECT COUNT(*) FROM projection_tasks"
        ).fetchone()[0]
    assert generation == 1
    assert binding_count == 1
    assert task_count == 1
    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    ) == []


def test_same_cursor_and_size_content_rewrite_creates_new_source_generation(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    timestamp = datetime.now(timezone.utc).isoformat()

    def write_owner_message(content: str) -> None:
        transcript.write_text(
            json.dumps(
                {
                    "timestamp": timestamp,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": content,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    original_text = "先调研，再验证。"
    rewritten_text = "先验证，再调研。"
    write_owner_message(original_text)
    original_size = transcript.stat().st_size
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            resolvers=[JsonlAgentResolver(history_root)],
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="same-size-rewrite",
    )
    original = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=original["processing_unit_id"],
        lease_token=original["lease_token"],
        target_receipts=[],
    )

    write_owner_message(rewritten_text)
    assert transcript.stat().st_size == original_size
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    admit_pending_history_triage(runtime, identity, workspace)

    with sqlite3.connect(runtime.db_path) as connection:
        generation = connection.execute(
            "SELECT source_generation FROM source_catalog"
        ).fetchone()[0]
        binding_count = connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings"
        ).fetchone()[0]
    assert generation == 2
    assert binding_count == 2
    rewritten = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(rewritten) == 1
    assert rewritten[0]["text"] == rewritten_text
    assert rewritten[0]["cursor_range"] == "1:1"


def test_genuine_source_replacement_atomically_fences_old_running_generation(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="running-source-replacement",
    )
    old = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    source.metadata["source_revision_proof"] = sha256_text(
        "same-cursor-genuine-rewrite"
    )
    reconciled = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    admit_pending_history_triage(runtime, identity, workspace)

    assert reconciled["scheduled"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        catalog_generation = connection.execute(
            "SELECT source_generation FROM source_catalog"
        ).fetchone()[0]
        old_task = connection.execute(
            """
            SELECT status, projection_json, lease_token
            FROM projection_tasks WHERE processing_unit_id=?
            """,
            (old["processing_unit_id"],),
        ).fetchone()
        binding_states = connection.execute(
            """
            SELECT source_generation, status FROM consumer_bindings
            ORDER BY source_generation
            """
        ).fetchall()
    assert catalog_generation == 2
    assert old_task == ("superseded", "{}", "")
    assert binding_states == [(1, "superseded"), (2, "active")]
    with pytest.raises(ConversationLeaseConflict):
        runtime.heartbeat_processing_unit(
            processing_unit_id=old["processing_unit_id"],
            lease_token=old["lease_token"],
        )
    with pytest.raises(
        ConversationProcessingConflict,
        match="conversation_source_generation_not_current",
    ):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=old["processing_unit_id"],
            lease_token=old["lease_token"],
            target_receipts=[],
        )
    current = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(current) == 1
    assert current[0]["source_generation"] == 2


def test_missing_bound_source_atomically_clears_work_and_reappears_as_new_generation(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    timestamp = datetime.now(timezone.utc).isoformat()

    def write_owner_message(content: str) -> None:
        transcript.write_text(
            json.dumps(
                {
                    "timestamp": timestamp,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": content,
                },
                ensure_ascii=False,
            )
            + "\n",
            encoding="utf-8",
        )

    write_owner_message("旧事实源中的方法。")
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            resolvers=[JsonlAgentResolver(history_root)],
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="missing-bound-source",
    )
    old = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    transcript.unlink()
    missing = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    assert missing["unavailable"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        catalog = connection.execute(
            "SELECT source_generation, access_status FROM source_catalog"
        ).fetchone()
        binding = connection.execute(
            """
            SELECT source_generation, access_status, status,
                committed_cursor, stage_cursor
            FROM consumer_bindings
            """
        ).fetchone()
        task = connection.execute(
            """
            SELECT status, projection_json, lease_token,
                lease_expires_at_epoch, retention_expires_at_epoch
            FROM projection_tasks WHERE processing_unit_id=?
            """,
            (old["processing_unit_id"],),
        ).fetchone()
    assert catalog == (1, "missing")
    assert binding == (1, "missing", "unavailable", 0, 0)
    assert task == ("source_unavailable", "{}", "", 0, 0)
    assert runtime.source_availability(
        source_ref_id=old["source_ref_id"],
        source_generation=1,
        source_cursor_from=0,
        source_cursor_to=1,
    ) == "missing"
    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    ) == []
    with pytest.raises(ConversationLeaseConflict):
        runtime.heartbeat_processing_unit(
            processing_unit_id=old["processing_unit_id"],
            lease_token=old["lease_token"],
        )
    with pytest.raises(
        ConversationProcessingConflict,
        match="conversation_source_not_readable",
    ):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=old["processing_unit_id"],
            lease_token=old["lease_token"],
            target_receipts=[],
        )

    write_owner_message("重现事实源中的新方法。")
    recovered = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    admit_pending_history_triage(runtime, identity, workspace)

    assert recovered["scheduled"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT source_generation, access_status FROM source_catalog"
        ).fetchone() == (2, "readable")
        assert connection.execute(
            """
            SELECT source_generation, status FROM consumer_bindings
            ORDER BY source_generation
            """
        ).fetchall() == [(1, "superseded"), (2, "active")]
    current = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(current) == 1
    assert current[0]["source_generation"] == 2
    assert current[0]["text"] == "重现事实源中的新方法。"


def test_missing_hook_inbox_body_is_fenced_and_recreated_as_new_generation(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    refs = {"window_id_hash": "window-a", "session_id_hash": "session-a"}
    captured = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "旧窗口内容", "turn_id": "turn-old"},
        workspace,
        refs,
        identity,
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="missing-hook-inbox",
    )
    old = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    inbox.path_for(captured["inbox_ref_id"]).unlink()
    missing = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert missing["unavailable"] == 1
    assert runtime.source_availability(
        source_ref_id=old["source_ref_id"],
        source_generation=1,
        source_cursor_from=0,
        source_cursor_to=1,
    ) == "missing"
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            """
            SELECT status, projection_json, lease_token
            FROM projection_tasks WHERE processing_unit_id=?
            """,
            (old["processing_unit_id"],),
        ).fetchone() == ("source_unavailable", "{}", "")

    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "重建后的窗口内容", "turn_id": "turn-new"},
        workspace,
        refs,
        identity,
    )
    recovered = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert recovered["scheduled"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT source_generation, access_status FROM source_catalog"
        ).fetchone() == (2, "readable")
    current = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(current) == 1
    assert current[0]["source_generation"] == 2
    assert current[0]["text"] == "重建后的窗口内容"


def test_product_internal_suggestion_prompt_never_enters_conversation_inbox(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    refs = {
        "window_id_hash": "window-a",
        "session_id_hash": "session-a",
    }
    internal_prompt = (
        "# Overview\n"
        "Generate 0 to 3 hyperpersonalized suggestions for what this user can do with Codex\n"
        "Get an understanding of the user's intent and goals by deeply viewing their connected apps.\n"
        "Your job is to predict what this user specifically needs to get done.\n"
        + "internal product instructions\n" * 120
        + "Return 0 to 3 fresh suggestions.\n"
    )

    rejected = inbox.capture(
        "codex",
        "UserPromptSubmit",
        {"prompt": internal_prompt, "turn_id": "internal-turn"},
        workspace,
        refs,
        identity,
    )

    assert rejected == {
        "status": "unsupported_input_origin",
        "reason": "product_internal",
        "inbox_ref_id": rejected["inbox_ref_id"],
        "inbox_high_watermark": 0,
        "captured_count": 0,
        "raw_text_in_event": False,
    }
    assert not inbox.path_for(rejected["inbox_ref_id"]).exists()

    explicitly_internal = inbox.capture(
        "codex",
        "UserPromptSubmit",
        {
            "prompt": "short product-owned prompt",
            "turn_id": "explicit-internal-turn",
            "input_origin": "product_internal",
        },
        workspace,
        refs,
        identity,
    )
    assert explicitly_internal["status"] == "unsupported_input_origin"
    assert explicitly_internal["reason"] == "product_internal"
    assert not inbox.path_for(explicitly_internal["inbox_ref_id"]).exists()

    captured = inbox.capture(
        "codex",
        "UserPromptSubmit",
        {
            "prompt": "我做功能前会先比较方案再实现。",
            "turn_id": "owner-turn",
        },
        workspace,
        refs,
        identity,
    )
    record = json.loads(
        inbox.path_for(captured["inbox_ref_id"])
        .read_text(encoding="utf-8")
        .strip()
    )
    assert captured["captured_count"] == 1
    assert record["input_origin"] == "user_authored"


def test_conversation_inbox_replaces_unpaired_surrogate_without_losing_turn(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)

    captured = inbox.capture(
        "codex",
        "Stop",
        {
            "last_assistant_message": "valid\udcbaend",
            "turn_id": "turn-surrogate",
        },
        workspace,
        {
            "window_id_hash": "window-a",
            "session_id_hash": "session-a",
        },
        identity,
    )

    record = json.loads(
        inbox.path_for(captured["inbox_ref_id"])
        .read_text(encoding="utf-8")
        .strip()
    )
    assert captured["status"] == "captured"
    assert record["text"] == "valid?end"


def test_source_access_loss_rolls_back_catalog_binding_and_task_together(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="source-loss-atomic-rollback",
    )
    running = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    source.access_status = "missing"
    source.unavailable_reason = "bound_history_source_missing"

    def fail_after_source_fence(*_args, **_kwargs):
        raise LeaseLostError("fail_after_source_fence")

    monkeypatch.setattr(
        runtime,
        "_upsert_binding_locked",
        fail_after_source_fence,
    )
    with pytest.raises(LeaseLostError, match="fail_after_source_fence"):
        runtime.reconcile(
            route_scope="user_distillation",
            identity=identity,
            workspace=workspace,
        )

    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT access_status FROM source_catalog"
        ).fetchone() == ("readable",)
        assert connection.execute(
            "SELECT access_status, status, committed_cursor, stage_cursor FROM consumer_bindings"
        ).fetchone() == ("readable", "active", 0, 4)
        task = connection.execute(
            """
            SELECT status, projection_json, lease_token
            FROM projection_tasks WHERE processing_unit_id=?
            """,
            (running["processing_unit_id"],),
        ).fetchone()
    assert task[0] == "running"
    assert task[1] != "{}"
    assert task[2] == running["lease_token"]


def test_route_lookback_changes_do_not_create_phantom_source_generations(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "session.jsonl"
    recent_at = datetime.now(timezone.utc).isoformat()
    older_at = (
        datetime.now(timezone.utc) - timedelta(days=20)
    ).isoformat()
    transcript.write_text(
        "\n".join(
            json.dumps(
                {
                    "timestamp": occurred_at,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": text,
                },
                ensure_ascii=False,
            )
            for occurred_at, text in (
                (older_at, "二十天前的设计判断"),
                (recent_at, "最近的工作方法"),
            )
        )
        + "\n",
        encoding="utf-8",
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            resolvers=[JsonlAgentResolver(history_root)],
        ),
        projection_profiles={
            "user_distillation": USER_WORK_ANCHOR_PROFILE,
            "design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE,
        },
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        route_scope="user_distillation",
        lookback_days=14,
        policy_epoch="user-lookback",
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        route_scope="design_thinking",
        lookback_days=30,
        policy_epoch="design-lookback",
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    with sqlite3.connect(runtime.db_path) as connection:
        source_generation = connection.execute(
            "SELECT source_generation FROM source_catalog"
        ).fetchone()[0]
        binding_generations = connection.execute(
            "SELECT DISTINCT source_generation FROM consumer_bindings"
        ).fetchall()
    assert source_generation == 1
    assert binding_generations == [(1,)]


def test_artifact_observer_guard_loss_before_hash_completion_writes_nothing(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state, identity, workspace, _runtime, source = runtime_fixture(tmp_path)
    component = Path(workspace.root_path) / "learning-workflow.md"
    component.write_text("# 学习工作流\n\n先调研，再验证。", encoding="utf-8")
    source.metadata["artifact_observations"] = [
        {"relative_path": "learning-workflow.md"}
    ]
    state.save_policies(
        LocalPolicies(
            route_enabled=True,
            distill_enabled=True,
            artifact_index_enabled=True,
        )
    )
    registry = LocalArtifactRegistry(state.paths.root)
    adapter = UserArtifactRegistryAdapter(
        registry,
        state,
        GovernedScopeDirectory(state.paths),
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=FakeResolverRegistry(source, list(_runtime.resolvers.messages)),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
        artifact_observers={
            "user_distillation": adapter.observe_referenced_components,
        },
    )
    entered = threading.Event()
    release = threading.Event()
    lost = threading.Event()
    errors: list[BaseException] = []
    original_version = user_adapters_module.stable_full_file_version

    def blocking_version(path, attempts=3, cancel_check=None):
        entered.set()
        if not release.wait(timeout=10):
            raise TimeoutError("artifact_observer_not_released")
        (cancel_check or (lambda: None))()
        return original_version(
            path,
            attempts=attempts,
            cancel_check=cancel_check,
        )

    monkeypatch.setattr(
        user_adapters_module,
        "stable_full_file_version",
        blocking_version,
    )

    def execution_guard() -> None:
        if lost.is_set():
            raise LeaseLostError("artifact_observer_authority_lost")

    def run() -> None:
        try:
            runtime.ensure_adoption(
                route_scope="user_distillation",
                identity=identity,
                workspace=workspace,
                lookback_days=14,
                policy_epoch="observer-cancel",
                boundary_at=workspace.enabled_at,
                execution_guard=execution_guard,
            )
            runtime.reconcile(
                route_scope="user_distillation",
                identity=identity,
                workspace=workspace,
                execution_guard=execution_guard,
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    try:
        assert entered.wait(timeout=10)
        lost.set()
    finally:
        release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], LeaseLostError)
    assert registry.list_records()["items"] == []
    assert state.list_artifact_views() == []


@pytest.mark.parametrize("block_phase", ["inventory", "read_chunk"])
def test_lost_execution_guard_during_history_scan_commits_no_conversation_state(
    tmp_path: Path,
    block_phase: str,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    original = runtime.resolvers
    blocking = BlockingResolverRegistry(
        source,
        list(original.messages),
        block_phase=block_phase,
    )
    runtime.resolvers = blocking
    lost = threading.Event()
    errors: list[BaseException] = []

    def execution_guard() -> None:
        if lost.is_set():
            raise LeaseLostError("test_execution_lease_lost")

    def adopt() -> None:
        try:
            runtime.ensure_adoption(
                route_scope="user_distillation",
                identity=identity,
                workspace=workspace,
                lookback_days=14,
                policy_epoch=f"guard-loss-{block_phase}",
                boundary_at=workspace.enabled_at,
                execution_guard=execution_guard,
            )
            runtime.reconcile(
                route_scope="user_distillation",
                identity=identity,
                workspace=workspace,
                execution_guard=execution_guard,
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=adopt, daemon=True)
    worker.start()
    try:
        assert blocking.entered.wait(timeout=10)
        lost.set()
    finally:
        blocking.release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert len(errors) == 1
    assert isinstance(errors[0], LeaseLostError)
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_catalog").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM consumer_bindings").fetchone()[0] == 0
        assert connection.execute("SELECT COUNT(*) FROM projection_tasks").fetchone()[0] == 0
        adoption = connection.execute(
            "SELECT inventory_hash, last_reconciled_at FROM adoptions WHERE is_current=1"
        ).fetchone()
    assert adoption == ("", "")
    with sqlite3.connect(runtime.vault_path) as connection:
        assert connection.execute("SELECT COUNT(*) FROM source_locators").fetchone()[0] == 0


@pytest.mark.parametrize("transition", ["replace", "suspend"])
def test_stale_reconcile_cannot_restore_tasks_or_artifact_observer_effects(
    tmp_path: Path,
    transition: str,
) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    source.metadata["artifact_observations"] = [
        {"relative_path": "docs/learning-workflow.md"}
    ]
    blocking = BlockingResolverRegistry(
        source,
        list(runtime.resolvers.messages),
        block_phase="inventory",
    )
    observed_sources: list[str] = []

    def observe(
        _identity,
        _workspace,
        source_ref_id,
        _observations,
        *,
        execution_guard,
    ):
        execution_guard()
        observed_sources.append(source_ref_id)
        return [{"artifact_candidate_ref": "must-not-exist"}]

    runtime.resolvers = blocking
    runtime.artifact_observers = {"user_distillation": observe}
    old = runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="old-policy",
        boundary_at=workspace.enabled_at,
    )
    outcomes: list[dict[str, object]] = []
    errors: list[BaseException] = []

    def run_stale_reconcile() -> None:
        try:
            outcomes.append(
                runtime.reconcile(
                    route_scope="user_distillation",
                    identity=identity,
                    workspace=workspace,
                )
            )
        except BaseException as exc:
            errors.append(exc)

    worker = threading.Thread(target=run_stale_reconcile, daemon=True)
    worker.start()
    try:
        assert blocking.entered.wait(timeout=10)
        if transition == "replace":
            runtime.ensure_adoption(
                route_scope="user_distillation",
                identity=identity,
                workspace=workspace,
                lookback_days=14,
                policy_epoch="new-policy",
                boundary_at=workspace.enabled_at,
            )
        else:
            runtime.suspend_adoption(
                route_scope="user_distillation",
                identity=identity,
                workspace=workspace,
                reason="route_disabled",
            )
    finally:
        blocking.release.set()
        worker.join(timeout=10)

    assert not worker.is_alive()
    assert errors == []
    assert len(outcomes) == 1
    assert outcomes[0]["status"] == "stale_adoption"
    assert observed_sources == []
    with sqlite3.connect(runtime.db_path) as connection:
        old_task_count = connection.execute(
            """
            SELECT COUNT(*) FROM projection_tasks task
            JOIN consumer_bindings binding ON binding.binding_id=task.binding_id
            WHERE binding.adoption_id=?
            """,
            (old["adoption_id"],),
        ).fetchone()[0]
        old_binding_count = connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings WHERE adoption_id=?",
            (old["adoption_id"],),
        ).fetchone()[0]
    assert old_task_count == 0
    assert old_binding_count == 0


def test_ten_thousand_history_records_keep_authority_io_bounded(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    history_root = tmp_path / "history"
    history_root.mkdir()
    transcript = history_root / "large-session.jsonl"
    timestamp = datetime.now(timezone.utc).isoformat()
    transcript.write_text(
        "\n".join(
            json.dumps(
                {
                    "timestamp": timestamp,
                    "cwd": str(workspace_root),
                    "role": "user",
                    "content": f"owner-message-{index}",
                },
                ensure_ascii=False,
            )
            for index in range(10_000)
        )
        + "\n",
        encoding="utf-8",
    )
    registry = AgentHistoryResolverRegistry(
        resolvers=[JsonlAgentResolver(history_root)],
    )
    authority_calls = 0

    def authority_guard() -> None:
        nonlocal authority_calls
        authority_calls += 1

    inventory = registry.inventory(
        workspace,
        history_since_at="2000-01-01T00:00:00+00:00",
        execution_guard=authority_guard,
    )

    assert len(inventory.sources) == 1
    assert inventory.sources[0].end_cursor == 10_000
    assert authority_calls <= 64


def test_processing_commit_forces_final_execution_fence_and_rolls_back(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="commit-fence",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    guard_calls = 0

    def lose_at_final_commit_fence() -> None:
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 11:
            raise LeaseLostError("lost_at_final_processing_commit_fence")

    with pytest.raises(LeaseLostError, match="lost_at_final_processing_commit_fence"):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=projection["processing_unit_id"],
            lease_token=projection["lease_token"],
            target_receipts=[{"store": "test", "effect": "must_rollback"}],
            execution_guard=lose_at_final_commit_fence,
        )

    assert guard_calls == 11
    with sqlite3.connect(runtime.db_path) as connection:
        task = connection.execute(
            "SELECT status, receipt_set_digest FROM projection_tasks WHERE processing_unit_id=?",
            (projection["processing_unit_id"],),
        ).fetchone()
        binding = connection.execute(
            "SELECT committed_cursor FROM consumer_bindings WHERE binding_id=(SELECT binding_id FROM projection_tasks WHERE processing_unit_id=?)",
            (projection["processing_unit_id"],),
        ).fetchone()
        receipt_count = connection.execute(
            "SELECT COUNT(*) FROM effect_receipts WHERE processing_unit_id=?",
            (projection["processing_unit_id"],),
        ).fetchone()[0]
    assert task == ("running", "")
    assert binding == (0,)
    assert receipt_count == 0


def test_route_scoped_cursor_lease_receipts_and_locator_vault(tmp_path: Path) -> None:
    _state, identity, workspace, runtime, source = runtime_fixture(tmp_path)
    adopted = adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="policy-1",
    )
    assert adopted["status"] == "created"
    batch = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(batch) == 1
    projection = batch[0]
    assert projection["speaker_role"] == "user"
    assert "assistant" not in projection["text"]
    assert source.locator not in runtime.db_path.read_bytes().decode("utf-8", errors="ignore")
    with sqlite3.connect(runtime.vault_path) as connection:
        stored_locator = connection.execute(
            "SELECT locator FROM source_locators WHERE source_ref_id=?", (source.source_id,)
        ).fetchone()[0]
    assert stored_locator == source.locator

    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=projection["processing_unit_id"],
        lease_token=projection["lease_token"],
        target_receipts=[{"store": "test", "effect": "ok"}],
    )
    with sqlite3.connect(runtime.db_path) as connection:
        completed = connection.execute(
            "SELECT status, projection_json FROM projection_tasks WHERE processing_unit_id=?",
            (projection["processing_unit_id"],),
        ).fetchone()
    assert completed == ("completed", "{}")
    second = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(second) == 1
    assert second[0]["cursor_range"] == "5:5"


def test_expired_worker_cannot_commit_after_reclaim(tmp_path: Path) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="policy-1",
    )
    first = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    with sqlite3.connect(runtime.db_path) as connection:
        connection.execute(
            "UPDATE projection_tasks SET lease_expires_at_epoch=1 WHERE processing_unit_id=?",
            (first["processing_unit_id"],),
        )
    second = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    assert second["lease_token"] != first["lease_token"]
    with pytest.raises(ConversationLeaseConflict):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=first["processing_unit_id"],
            lease_token=first["lease_token"],
            target_receipts=[],
        )


def test_new_policy_epoch_has_independent_binding_and_evidence_replay(tmp_path: Path) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    first = adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="policy-1",
    )
    leased = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    second = adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="policy-2",
    )
    assert second["adoption_epoch"] == first["adoption_epoch"] + 1
    with sqlite3.connect(runtime.db_path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings WHERE route_scope='user_distillation'"
        ).fetchone()[0]
        retired = connection.execute(
            "SELECT status, projection_json, lease_token FROM projection_tasks "
            "WHERE processing_unit_id=?",
            (leased["processing_unit_id"],),
        ).fetchone()
    assert count == 2
    assert retired == ("suspended", "{}", "")
    with pytest.raises(ConversationLeaseConflict):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=leased["processing_unit_id"],
            lease_token=leased["lease_token"],
            target_receipts=[],
        )


def test_projection_payload_cannot_outlive_source_retention(tmp_path: Path) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="retention-deadline",
    )
    leased = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    with sqlite3.connect(runtime.db_path) as connection:
        task = connection.execute(
            "SELECT cursor_from, cursor_to, projection_json FROM projection_tasks "
            "WHERE processing_unit_id=?",
            (leased["processing_unit_id"],),
        ).fetchone()
        payload = json.loads(task[2])
        payload["retention_cursor_deadlines"] = [
            {"cursor": cursor, "retention_expires_at_epoch": 100}
            for cursor in range(int(task[0]) + 1, int(task[1]) + 1)
        ]
        connection.execute(
            "UPDATE projection_tasks SET retention_expires_at_epoch=100, "
            "projection_json=? "
            "WHERE processing_unit_id=?",
            (json.dumps(payload), leased["processing_unit_id"]),
        )

    result = runtime.prune_expired_projection_payloads(now_epoch=100)

    assert result["expired_projection_payloads"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        task = connection.execute(
            "SELECT status, projection_json, lease_token FROM projection_tasks "
            "WHERE processing_unit_id=?",
            (leased["processing_unit_id"],),
        ).fetchone()
        binding = connection.execute(
            "SELECT committed_cursor, stage_cursor FROM consumer_bindings "
            "WHERE binding_id=(SELECT binding_id FROM projection_tasks "
            "WHERE processing_unit_id=?)",
            (leased["processing_unit_id"],),
        ).fetchone()
    assert task == ("expired", "{}", "")
    assert binding[0] == binding[1]
    assert binding[0] > 0
    with pytest.raises(ConversationLeaseConflict):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=leased["processing_unit_id"],
            lease_token=leased["lease_token"],
            target_receipts=[],
        )


def test_hook_projection_expiry_advances_only_expired_prefix_and_preserves_fresh_tail(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    inbox = ConversationInbox(state)
    refs = {"window_id_hash": "window-a", "session_id_hash": "session-a"}
    first = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "即将到期的旧消息", "turn_id": "turn-old"},
        workspace,
        refs,
        identity,
    )
    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "仍在保留期内的新消息", "turn_id": "turn-fresh"},
        workspace,
        refs,
        identity,
    )
    inbox_path = inbox.path_for(str(first["inbox_ref_id"]))
    records = [
        json.loads(line)
        for line in inbox_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    current_epoch = int(time.time())
    retention_seconds = 14 * 24 * 60 * 60
    records[0]["captured_at_epoch"] = current_epoch - retention_seconds + 60
    records[1]["captured_at_epoch"] = current_epoch
    inbox_path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
        + "\n",
        encoding="utf-8",
    )

    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="mixed-retention-boundaries",
        boundary_at=workspace.enabled_at,
    )
    first_reconcile = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert first_reconcile["scheduled"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        first_task = connection.execute(
            """
            SELECT cursor_from, cursor_to, retention_expires_at_epoch,
                projection_json FROM projection_tasks
            WHERE status='pending'
            """
        ).fetchone()
    assert first_task[:3] == (0, 2, current_epoch + 60)
    first_payload = json.loads(first_task[3])
    assert first_payload["text"] == (
        "即将到期的旧消息\n\n仍在保留期内的新消息"
    )
    assert first_payload["message_count"] == 2
    assert first_payload["retention_cursor_deadlines"] == [
        {"cursor": 1, "retention_expires_at_epoch": current_epoch + 60},
        {
            "cursor": 2,
            "retention_expires_at_epoch": current_epoch + retention_seconds,
        },
    ]

    monkeypatch.setattr(
        conversation_runtime_module.time,
        "time",
        lambda: current_epoch + 61,
    )
    second_reconcile = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert second_reconcile["scheduled"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        task_rows = connection.execute(
            """
            SELECT cursor_from, cursor_to, status, projection_json
            FROM projection_tasks ORDER BY cursor_from, cursor_to
            """
        ).fetchall()
        retained_cursor = connection.execute(
            "SELECT committed_cursor, stage_cursor FROM consumer_bindings"
        ).fetchone()
    assert task_rows[0] == (0, 2, "expired", "{}")
    assert task_rows[1][0:3] == (1, 2, "pending")
    assert retained_cursor == (1, 2)
    fresh = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(fresh) == 1
    assert fresh[0]["text"] == "仍在保留期内的新消息"
    assert fresh[0]["cursor_range"] == "2:2"
    assert fresh[0]["retention_expires_at_epoch"] == (
        current_epoch + retention_seconds
    )


def test_hook_inbox_prunes_at_exact_oldest_deadline_without_periodic_full_scan(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    base_epoch = 1_700_000_000
    monkeypatch.setattr(
        "shared_context.plugin.conversation_inbox.time.time",
        lambda: base_epoch,
    )
    captured = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "exact-retention-body", "turn_id": "turn-exact"},
        workspace,
        {"window_id_hash": "window-a", "session_id_hash": "session-a"},
        identity,
    )
    index = inbox._read_index()
    assert index["next_retention_due_epoch"] == (
        base_epoch + INBOX_RETENTION_SECONDS
    )

    scan_count = 0
    original = inbox._prune_window_locked

    def counted_scan(*args, **kwargs):
        nonlocal scan_count
        scan_count += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(inbox, "_prune_window_locked", counted_scan)
    early = inbox.prune_expired(
        now_epoch=base_epoch + INBOX_RETENTION_SECONDS - 1,
    )
    assert early["checked_windows"] == 0
    assert scan_count == 0
    assert "exact-retention-body" in inbox.path_for(
        captured["inbox_ref_id"]
    ).read_text(encoding="utf-8")

    exact = inbox.prune_expired(
        now_epoch=base_epoch + INBOX_RETENTION_SECONDS,
    )
    assert exact["checked_windows"] == 1
    assert exact["pruned_records"] == 1
    assert exact["next_retention_due_epoch"] == 0
    assert scan_count == 1
    assert inbox.path_for(captured["inbox_ref_id"]).read_text(
        encoding="utf-8"
    ) == ""


def test_hook_retention_compaction_preserves_generation_and_pending_fresh_tail(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(state)
    refs = {"window_id_hash": "window-a", "session_id_hash": "session-a"}
    base_epoch = 1_700_000_000
    monkeypatch.setattr(
        "shared_context.plugin.conversation_inbox.time.time",
        lambda: base_epoch,
    )
    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "oldest", "turn_id": "turn-1"},
        workspace,
        refs,
        identity,
    )
    monkeypatch.setattr(
        "shared_context.plugin.conversation_inbox.time.time",
        lambda: base_epoch + 100,
    )
    for cursor in range(2, 6):
        inbox.capture(
            "codex",
            "beforeSubmitPrompt",
            {"prompt": f"fresh-{cursor}", "turn_id": f"turn-{cursor}"},
            workspace,
            refs,
            identity,
        )

    monkeypatch.setattr(
        conversation_runtime_module.time,
        "time",
        lambda: base_epoch + 100,
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
        chunk_messages=4,
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="retained-prefix-generation",
        boundary_at=workspace.enabled_at,
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    first = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=first["processing_unit_id"],
        lease_token=first["lease_token"],
        target_receipts=[],
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    retention_boundary = base_epoch + INBOX_RETENTION_SECONDS
    pruned = inbox.prune_expired(now_epoch=retention_boundary)
    assert pruned["pruned_records"] == 1
    monkeypatch.setattr(
        conversation_runtime_module.time,
        "time",
        lambda: retention_boundary,
    )
    reconciled = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    assert reconciled["scheduled"] == 0
    with sqlite3.connect(runtime.db_path) as connection:
        generation = connection.execute(
            "SELECT source_generation FROM source_catalog"
        ).fetchone()[0]
        bindings = connection.execute(
            "SELECT source_generation, committed_cursor FROM consumer_bindings"
        ).fetchall()
        tasks = connection.execute(
            """
            SELECT source_generation, cursor_from, cursor_to, status
            FROM projection_tasks ORDER BY cursor_from
            """
        ).fetchall()
    assert generation == 1
    assert bindings == [(1, 4)]
    assert tasks == [(1, 0, 4, "completed"), (1, 4, 5, "pending")]
    assert runtime.source_availability(
        source_ref_id=first["source_ref_id"],
        source_generation=1,
        source_cursor_from=1,
        source_cursor_to=4,
    ) == "readable"
    assert runtime.source_availability(
        source_ref_id=first["source_ref_id"],
        source_generation=1,
        source_cursor_from=0,
        source_cursor_to=1,
    ) == "pruned"
    assert runtime.source_availability(
        source_ref_id=first["source_ref_id"],
        source_generation=1,
        source_cursor_from=0,
        source_cursor_to=4,
    ) == "pruned"
    pending = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(pending) == 1
    assert pending[0]["cursor_range"] == "5:5"
    assert pending[0]["text"] == "fresh-5"


def test_hook_scheduler_skips_only_expired_prefix_and_batches_fresh_tail(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    inbox = ConversationInbox(state)
    refs = {"window_id_hash": "window-a", "session_id_hash": "session-a"}
    first = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "已经过期的消息", "turn_id": "turn-expired"},
        workspace,
        refs,
        identity,
    )
    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "fresh-one", "turn_id": "turn-fresh-one"},
        workspace,
        refs,
        identity,
    )
    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "fresh-two", "turn_id": "turn-fresh-two"},
        workspace,
        refs,
        identity,
    )
    inbox_path = inbox.path_for(str(first["inbox_ref_id"]))
    records = [
        json.loads(line)
        for line in inbox_path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    current_epoch = int(time.time())
    retention_seconds = 14 * 24 * 60 * 60
    records[0]["captured_at_epoch"] = current_epoch - retention_seconds - 1
    records[1]["captured_at_epoch"] = current_epoch - 2
    records[2]["captured_at_epoch"] = current_epoch - 1
    inbox_path.write_text(
        "\n".join(json.dumps(record, ensure_ascii=False) for record in records)
        + "\n",
        encoding="utf-8",
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="skip-expired-prefix",
        boundary_at=workspace.enabled_at,
    )

    reconciled = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    assert reconciled["scheduled"] == 1
    claimed = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(claimed) == 1
    assert claimed[0]["cursor_range"] == "2:3"
    assert claimed[0]["text"] == "fresh-one\n\nfresh-two"
    assert claimed[0]["retention_cursor_deadlines"] == [
        {
            "cursor": 2,
            "retention_expires_at_epoch": (
                current_epoch - 2 + retention_seconds
            ),
        },
        {
            "cursor": 3,
            "retention_expires_at_epoch": (
                current_epoch - 1 + retention_seconds
            ),
        },
    ]
    with sqlite3.connect(runtime.db_path) as connection:
        cursors = connection.execute(
            "SELECT committed_cursor, stage_cursor FROM consumer_bindings"
        ).fetchone()
    assert cursors == (1, 3)


def test_corrupt_retention_metadata_clears_body_without_guessing_cursor(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    inbox = ConversationInbox(state)
    captured = inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "到期后必须清除", "turn_id": "turn-corrupt"},
        workspace,
        {"window_id_hash": "window-a", "session_id_hash": "session-a"},
        identity,
    )
    inbox_path = inbox.path_for(str(captured["inbox_ref_id"]))
    record = json.loads(inbox_path.read_text(encoding="utf-8").strip())
    current_epoch = int(time.time())
    retention_seconds = 14 * 24 * 60 * 60
    record["captured_at_epoch"] = current_epoch - retention_seconds + 60
    inbox_path.write_text(
        json.dumps(record, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(resolvers=[]),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="corrupt-retention-metadata",
        boundary_at=workspace.enabled_at,
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    leased = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]
    with sqlite3.connect(runtime.db_path) as connection:
        row = connection.execute(
            "SELECT projection_json FROM projection_tasks "
            "WHERE processing_unit_id=?",
            (leased["processing_unit_id"],),
        ).fetchone()
        corrupt_payload = json.loads(row[0])
        corrupt_payload["retention_cursor_deadlines"] = "corrupt"
        connection.execute(
            "UPDATE projection_tasks SET projection_json=? "
            "WHERE processing_unit_id=?",
            (json.dumps(corrupt_payload), leased["processing_unit_id"]),
        )

    expired = runtime.prune_expired_projection_payloads(
        now_epoch=current_epoch + 61,
    )

    assert expired["expired_projection_payloads"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        expired_task = connection.execute(
            "SELECT status, projection_json, lease_token FROM projection_tasks "
            "WHERE processing_unit_id=?",
            (leased["processing_unit_id"],),
        ).fetchone()
        fenced_binding = connection.execute(
            "SELECT committed_cursor, stage_cursor, last_error "
            "FROM consumer_bindings"
        ).fetchone()
    assert expired_task == ("expired", "{}", "")
    assert fenced_binding == (
        0,
        0,
        "retention_metadata_invalid_replay_from_source",
    )
    with pytest.raises(ConversationLeaseConflict):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=leased["processing_unit_id"],
            lease_token=leased["lease_token"],
            target_receipts=[],
        )

    monkeypatch.setattr(
        conversation_runtime_module.time,
        "time",
        lambda: current_epoch + 61,
    )
    replay = runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert replay["scheduled"] == 0
    assert replay["filtered"] == 1
    with sqlite3.connect(runtime.db_path) as connection:
        recovered_cursor = connection.execute(
            "SELECT committed_cursor, stage_cursor FROM consumer_bindings"
        ).fetchone()
    assert recovered_cursor == (1, 1)


def test_suspended_policy_epoch_cannot_be_claimed_or_committed_and_reopen_is_new_epoch(
    tmp_path: Path,
) -> None:
    _state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    first = adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="policy-enabled-1",
    )
    leased = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    suspended = runtime.suspend_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        reason="distill_disabled",
    )
    assert suspended["status"] == "suspended"
    assert suspended["suspended_tasks"] >= 1
    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    ) == []
    with pytest.raises(ConversationLeaseConflict):
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=leased["processing_unit_id"],
            lease_token=leased["lease_token"],
            target_receipts=[],
        )

    reopened = adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="policy-enabled-2",
    )
    assert reopened["adoption_epoch"] == first["adoption_epoch"] + 1
    new_batch = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )
    assert len(new_batch) == 1
    assert new_batch[0]["processing_unit_id"] != leased["processing_unit_id"]


def test_artifact_observer_is_route_scoped_and_never_runs_for_design(
    tmp_path: Path,
) -> None:
    state, identity, workspace, _runtime, source = runtime_fixture(tmp_path)
    source.metadata["artifact_observations"] = [
        {"relative_path": "docs/learning-workflow.md"}
    ]
    observed_routes: list[str] = []

    def observe(
        _identity,
        _workspace,
        source_ref_id,
        _observations,
        *,
        execution_guard,
    ):
        execution_guard()
        observed_routes.append(source_ref_id)
        return [{"artifact_candidate_ref": "candidate-a"}]

    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=FakeResolverRegistry(
            source,
            [
                TranscriptMessage(
                    1,
                    "user",
                    "我先用这个学习工作流。",
                    sha256_text("route-scoped-observer"),
                    datetime.now(timezone.utc).isoformat(),
                )
            ],
        ),
        projection_profiles={
            "design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE,
            "user_distillation": USER_WORK_ANCHOR_PROFILE,
        },
        artifact_observers={"user_distillation": observe},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        route_scope="design_thinking",
        lookback_days=30,
        policy_epoch="design-policy",
    )
    assert observed_routes == []

    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="user-policy",
    )
    assert observed_routes == [source.source_id]


def test_sidecar_user_work_profile_projects_authenticated_owner_only(tmp_path: Path) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = sidecar.state.enable_workspace(workspace_root, workspace_id="workspace-a")
    inbox = ConversationInbox(sidecar.state)
    refs = {"window_id_hash": "window-a", "session_id_hash": "session-a"}
    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "用户明确说先比较三个框架", "turn_id": "turn-1"},
        workspace,
        refs,
        identity,
    )
    inbox.capture(
        "codex",
        "afterAgentResponse",
        {"text": "助手建议直接实现", "turn_id": "turn-1"},
        workspace,
        refs,
        identity,
    )

    sidecar.conversation_runtime.ensure_adoption(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
        lookback_days=14,
        policy_epoch="profile-test",
        boundary_at=workspace.enabled_at,
    )
    sidecar.conversation_runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    projection = sidecar.conversation_runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    profile = sidecar.conversation_runtime.projection_profiles["user_distillation"]
    assert profile is USER_WORK_ANCHOR_PROFILE
    assert profile.message_mode == "authenticated_owner"
    assert profile.deduplicate_content is False
    assert projection["projection_version"] == "user-work-anchor.v3"
    assert projection["speaker_role"] == "user"
    assert projection["attribution_status"] == "authenticated_owner"
    assert projection["text"] == "用户明确说先比较三个框架"
    assert "助手建议直接实现" not in projection["text"]
    assert [
        (item["role"], item["evidence_role"], item["text"])
        for item in projection["projected_messages"]
    ] == [
        ("user", "owner_statement", "用户明确说先比较三个框架"),
        ("assistant", "context_only", "助手建议直接实现"),
    ]


def test_progress_profile_projects_assistant_final_as_agent_report(
    tmp_path: Path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = sidecar.state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    inbox = ConversationInbox(sidecar.state)
    refs = {"window_id_hash": "window-a", "session_id_hash": "session-a"}
    inbox.capture(
        "codex",
        "beforeSubmitPrompt",
        {"prompt": "继续完成任务路由工作包", "turn_id": "turn-1"},
        workspace,
        refs,
        identity,
    )
    inbox.capture(
        "codex",
        "afterAgentResponse",
        {
            "text": "任务路由已实现，专项测试通过，等待负责人验收。",
            "turn_id": "turn-1",
        },
        workspace,
        refs,
        identity,
    )

    sidecar.conversation_runtime.ensure_adoption(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
        lookback_days=30,
        policy_epoch="progress-agent-report-profile",
        boundary_at=workspace.enabled_at,
    )
    sidecar.conversation_runtime.reconcile(
        route_scope="public_project_work_progress",
        identity=identity,
        workspace=workspace,
    )
    projection = sidecar.conversation_runtime.claim_projection_batch(
        route_scope="public_project_work_progress",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    assert projection["projection_version"] == (
        PUBLIC_PROJECT_WORK_PROGRESS_PROFILE.profile_id
    )
    assert [
        (item["role"], item["evidence_role"])
        for item in projection["projected_messages"]
    ] == [
        ("user", "owner_statement"),
        ("assistant", "agent_progress_report"),
    ]


def test_assistant_echo_with_owner_content_hash_remains_context_only(
    tmp_path: Path,
) -> None:
    state, identity, workspace, _runtime, source = runtime_fixture(tmp_path)
    observed_at = datetime.now(timezone.utc).isoformat()
    text = "我会先比较方案再实现"
    shared_hash = sha256_text(text)
    source.end_cursor = 2
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=FakeResolverRegistry(
            source,
            [
                TranscriptMessage(
                    1,
                    "user",
                    text,
                    shared_hash,
                    observed_at,
                ),
                TranscriptMessage(
                    2,
                    "assistant",
                    text,
                    shared_hash,
                    observed_at,
                ),
            ],
        ),
        projection_profiles={
            "user_distillation": USER_WORK_ANCHOR_PROFILE
        },
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="assistant-echo-attribution",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    assert projection["text"] == text
    assert [
        (item["role"], item["evidence_role"])
        for item in projection["projected_messages"]
    ] == [
        ("user", "owner_statement"),
        ("assistant", "context_only"),
    ]


@pytest.mark.parametrize("agent_name", ["codex", "claude-code"])
def test_authenticated_owner_history_excludes_quoted_or_forwarded_text_but_keeps_owner_statement(
    tmp_path: Path,
    agent_name: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    timestamp = datetime.now(timezone.utc).isoformat()
    foreign_text = (
        "> 王工：我通常跳过调研直接实现"
        if agent_name == "codex"
        else "转发：王工说他通常跳过调研直接实现"
    )
    owner_statement = "我通常先横向调研，再纵向验证关键路径"

    codex_root = tmp_path / "codex"
    claude_root = tmp_path / "claude"
    if agent_name == "codex":
        transcript = codex_root / "session.jsonl"
        rows = [
            {"timestamp": timestamp, "type": "session_meta", "payload": {"cwd": str(workspace_root)}},
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {"type": "user_message", "message": foreign_text},
            },
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {"type": "user_message", "message": owner_statement},
            },
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {"type": "task_started", "turn_id": "turn-1"},
            },
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": "turn-1",
                    "last_agent_message": "收到",
                },
            },
        ]
    else:
        transcript = claude_root / "bound" / "session.jsonl"
        rows = [
            {
                "timestamp": timestamp,
                "type": "user",
                "cwd": str(workspace_root),
                "message": {"role": "user", "content": foreign_text},
            },
            {
                "timestamp": timestamp,
                "type": "user",
                "cwd": str(workspace_root),
                "message": {"role": "user", "content": owner_statement},
            },
            {
                "timestamp": timestamp,
                "type": "assistant",
                "cwd": str(workspace_root),
                "message": {"role": "assistant", "content": "收到"},
            },
        ]
    transcript.parent.mkdir(parents=True)
    transcript.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )

    registry = AgentHistoryResolverRegistry(
        codex_root=codex_root,
        claude_root=claude_root,
        cursor_root=tmp_path / "missing-cursor",
    )
    inventory = registry.inventory(workspace, history_since_at="2000-01-01T00:00:00+00:00")
    source = next(item for item in inventory.sources if item.agent_name == agent_name)
    chunk = registry.read_chunk(source, 0, source.end_cursor, max_messages=20, max_chars=24000)
    user_messages = [item for item in chunk.messages if item.role == "user"]

    assert [item.text for item in user_messages] == [foreign_text, owner_statement]
    assert [item.quoted_or_forwarded for item in user_messages] == [True, False]

    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=registry,
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch=f"{agent_name}-attribution-test",
    )
    projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=1,
    )[0]

    assert projection["text"] == owner_statement
    assert foreign_text not in projection["text"]
    assert projection["message_count"] == 1


def test_runtime_closes_sqlite_handles_before_derived_state_cleanup(tmp_path: Path) -> None:
    state, identity, workspace, runtime, _source = runtime_fixture(tmp_path)
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="cleanup-test",
    )
    runtime.capture_event_marker(
        route_scope="user_distillation",
        event=ContextEvent(
            actor_user_id=identity.user_id,
            action="service_reconcile",
            source="test",
            workspace_path=workspace.root_path,
        ),
        identity=identity,
        workspace=workspace,
    )
    assert runtime.pending_count("user_distillation", identity.user_id, workspace.workspace_id) >= 1

    runtime_root = runtime.root
    shutil.rmtree(runtime_root)
    assert not runtime_root.exists()


def write_correlated_native_conversation(
    path: Path,
    *,
    agent_name: str,
    workspace_root: Path,
    session_id: str,
    text: str,
    include_native_session_id: bool = True,
) -> None:
    timestamp = datetime.now(timezone.utc).isoformat()
    if agent_name == "codex":
        session_payload = {"cwd": str(workspace_root)}
        if include_native_session_id:
            session_payload["id"] = session_id
        rows = [
            {
                "timestamp": timestamp,
                "type": "session_meta",
                "payload": session_payload,
            },
            {
                "timestamp": timestamp,
                "type": "response_item",
                "payload": {
                    "type": "message",
                    "role": "user",
                    "content": [{"type": "input_text", "text": text}],
                },
            },
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {
                    "type": "task_started",
                    "turn_id": f"turn-{session_id}",
                },
            },
            {
                "timestamp": timestamp,
                "type": "event_msg",
                "payload": {
                    "type": "task_complete",
                    "turn_id": f"turn-{session_id}",
                    "last_agent_message": "收到",
                },
            },
        ]
    else:
        native_session = {"sessionId": session_id} if include_native_session_id else {}
        rows = [
            {
                "timestamp": timestamp,
                "type": "user",
                "cwd": str(workspace_root),
                **native_session,
                "message": {"role": "user", "content": text},
            },
            {
                "timestamp": timestamp,
                "type": "assistant",
                "cwd": str(workspace_root),
                **native_session,
                "message": {"role": "assistant", "content": "收到"},
            },
        ]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "\n".join(json.dumps(item, ensure_ascii=False) for item in rows) + "\n",
        encoding="utf-8",
    )


def capture_correlated_hook_prompt(
    inbox: ConversationInbox,
    *,
    agent_name: str,
    workspace,
    identity,
    session_id: str,
    text: str,
    transcript_path: Path | None,
    reliable_refs: bool = True,
) -> None:
    raw = {
        "prompt": text,
        "session_id": session_id,
        "window_id": f"window-{session_id}",
        "turn_id": f"turn-{session_id}",
    }
    if transcript_path is not None:
        raw["transcript_path"] = str(transcript_path)
    normalized = normalize_agent_hook(
        agent_name,
        "UserPromptSubmit",
        raw,
        workspace.root_path,
    )[0]
    if not reliable_refs:
        normalized.payload["session_identity_reliable"] = False
        normalized.payload["window_identity_reliable"] = False
    captured = inbox.capture(
        agent_name,
        "UserPromptSubmit",
        raw,
        workspace,
        normalized.payload,
        identity,
    )
    assert captured["status"] == "captured"
    if transcript_path is not None:
        baseline = inbox.capture_transcript_delta(
            agent_name,
            "UserPromptSubmit",
            raw,
            workspace,
            normalized.payload,
            identity,
        )
        assert baseline["status"] == "baseline_updated"


def repeated_evidence_claim(index: int, cluster_id: str) -> EvidenceClaim:
    return EvidenceClaim(
        claim_id=f"claim-{index}",
        owner_user_id="gz1001",
        candidate_anchor="same-candidate",
        card_type="user_lexicon_entry",
        safe_summary="同一个可复用术语。",
        evidence_mode="repeated_usage",
        claim_basis="observed_pattern",
        cluster_id=cluster_id,
        episode_id=f"episode-{index}",
        episode_boundary_ref=f"episode-boundary-{index}",
        episode_slice_ref=f"safe-slice-{index}",
        source_ref_id=f"source-{index}",
        source_generation=1,
        source_range_class="message_cursor_range",
        source_hmac_digest=f"hmac-sha256:{index}",
        hmac_key_id="test-key",
        projection_version="user-work-anchor.v3",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        scope_applications=[],
    )


def persisted_projection_claim(
    store: UserDistillationStore,
    projection: dict[str, object],
    *,
    claim_id: str,
) -> EvidenceClaim:
    safe_slice_ref = "safe-slice-owner-work-unit"
    episode_boundary_ref = safe_slice_ref
    cluster_id = store.evidence_subject_ref(
        owner_user_id="gz1001",
        subject_kind="evidence_cluster",
        semantic_value=str(projection["cluster_id"]),
    )
    key_id, digest = store.source_hmac_digest(
        owner_user_id="gz1001",
        source_ref_id=str(projection["source_ref_id"]),
        source_generation=int(projection["source_generation"]),
        cursor_range=str(projection["cursor_range"]),
        projection_digest=str(projection["projection_digest"]),
    )
    return EvidenceClaim(
        claim_id=claim_id,
        owner_user_id="gz1001",
        candidate_anchor="subject-hmac:same-candidate",
        card_type="user_lexicon_entry",
        safe_summary="心流表示减少切换并连续推进。",
        evidence_mode="repeated_usage",
        claim_basis="observed_pattern",
        cluster_id=cluster_id,
        episode_id=store.evidence_subject_ref(
            owner_user_id="gz1001",
            subject_kind="work_episode",
                semantic_value=(
                    f"{cluster_id}:{episode_boundary_ref}"
                ),
            ),
        episode_boundary_ref=episode_boundary_ref,
        episode_slice_ref=safe_slice_ref,
        source_ref_id=str(projection["source_ref_id"]),
        source_generation=int(projection["source_generation"]),
        source_range_class="message_cursor_range",
        source_hmac_digest=digest,
        hmac_key_id=key_id,
        projection_version="user-work-anchor.v3",
        occurred_at=datetime.now(timezone.utc).isoformat(),
        scope_applications=[],
        source_cursor_from=1,
        source_cursor_to=1,
        source_projection_digest=str(projection["projection_digest"]),
    )


@pytest.mark.parametrize("agent_name", ["codex", "claude-code"])
@pytest.mark.parametrize("association_mode", ["transcript", "session"])
def test_native_and_hook_same_verified_conversation_count_as_one_evidence_cluster(
    tmp_path: Path,
    monkeypatch,
    agent_name: str,
    association_mode: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    claude_root = tmp_path / "claude"
    native_root = codex_root if agent_name == "codex" else claude_root
    transcript = native_root / "bound" / "session-a.jsonl"
    text = "我说的心流是减少切换并连续推进。"
    write_correlated_native_conversation(
        transcript,
        agent_name=agent_name,
        workspace_root=workspace_root,
        session_id="session-a",
        text=text,
    )
    env_name = (
        "SHARED_CONTEXT_CODEX_SESSIONS_ROOT"
        if agent_name == "codex"
        else "SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT"
    )
    monkeypatch.setenv(env_name, str(native_root))
    capture_correlated_hook_prompt(
        ConversationInbox(state),
        agent_name=agent_name,
        workspace=workspace,
        identity=identity,
        session_id="session-a",
        text=text,
        transcript_path=(
            transcript if association_mode == "transcript" else None
        ),
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=claude_root,
            cursor_root=tmp_path / "missing-cursor",
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch=f"same-cross-surface:{agent_name}:{association_mode}",
    )
    projections = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )

    assert len(projections) == 1
    with sqlite3.connect(runtime.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM consumer_bindings"
        ).fetchone()[0] == 2
        assert connection.execute(
            "SELECT COUNT(*) FROM projection_tasks"
        ).fetchone()[0] == 1
    assert len({item["content_digest"] for item in projections}) == 1
    clusters = {item["cluster_id"] for item in projections}
    assert len(clusters) == 1
    evidence = [
        repeated_evidence_claim(index, item["cluster_id"])
        for index, item in enumerate(projections, start=1)
    ]
    assert not evidence_threshold("user_lexicon_entry", evidence)
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=projections[0]["processing_unit_id"],
        lease_token=projections[0]["lease_token"],
        target_receipts=[],
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    ) == []


@pytest.mark.parametrize("agent_name", ["codex", "claude-code"])
def test_same_native_session_snapshots_form_one_evidence_cluster(
    tmp_path: Path,
    agent_name: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    codex_root = tmp_path / "codex"
    claude_root = tmp_path / "claude"
    native_root = codex_root if agent_name == "codex" else claude_root
    text = "同一个 Agent session 的 rollout 快照只能形成一份证据。"
    for snapshot in ("first", "second"):
        write_correlated_native_conversation(
            native_root / "bound" / f"{snapshot}.jsonl",
            agent_name=agent_name,
            workspace_root=workspace_root,
            session_id="shared-native-session",
            text=text,
        )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=claude_root,
            cursor_root=tmp_path / "missing-cursor",
        ),
        projection_profiles={
            "user_distillation": USER_WORK_ANCHOR_PROFILE
        },
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch=f"same-native-session:{agent_name}",
    )
    projections = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )

    assert len(projections) == 1
    with sqlite3.connect(runtime.db_path) as connection:
        bindings = connection.execute(
            "SELECT logical_cluster_ref, triage_status, coverage_json "
            "FROM consumer_bindings"
        ).fetchall()
    assert len(bindings) == (1 if agent_name == "codex" else 2)
    assert len({str(row[0]) for row in bindings}) == 1
    assert projections[0]["cluster_id"] == str(bindings[0][0])
    assert sorted(str(row[1]) for row in bindings) == (
        ["relevant"]
        if agent_name == "codex"
        else ["cluster_alias", "relevant"]
    )
    primary_flags = [
        bool(json.loads(str(row[2]))["logical_conversation_cluster_primary"])
        for row in bindings
    ]
    assert sorted(primary_flags) == (
        [True] if agent_name == "codex" else [False, True]
    )


@pytest.mark.parametrize("agent_name", ["codex", "claude-code"])
def test_same_text_in_two_verified_conversations_remains_two_evidence_clusters(
    tmp_path: Path,
    monkeypatch,
    agent_name: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    claude_root = tmp_path / "claude"
    native_root = codex_root if agent_name == "codex" else claude_root
    env_name = (
        "SHARED_CONTEXT_CODEX_SESSIONS_ROOT"
        if agent_name == "codex"
        else "SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT"
    )
    monkeypatch.setenv(env_name, str(native_root))
    inbox = ConversationInbox(state)
    text = "我说的心流是减少切换并连续推进。"
    for session_id in ("session-a", "session-b"):
        transcript = native_root / "bound" / f"{session_id}.jsonl"
        write_correlated_native_conversation(
            transcript,
            agent_name=agent_name,
            workspace_root=workspace_root,
            session_id=session_id,
            text=text,
        )
        capture_correlated_hook_prompt(
            inbox,
            agent_name=agent_name,
            workspace=workspace,
            identity=identity,
            session_id=session_id,
            text=text,
            transcript_path=transcript,
        )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=claude_root,
            cursor_root=tmp_path / "missing-cursor",
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch=f"two-real-conversations:{agent_name}",
    )
    projections = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )

    assert len(projections) == 2
    assert len({item["content_digest"] for item in projections}) == 1
    clusters = {item["cluster_id"] for item in projections}
    assert len(clusters) == 2
    evidence = [
        repeated_evidence_claim(index, item["cluster_id"])
        for index, item in enumerate(projections, start=1)
    ]
    assert evidence_threshold("user_lexicon_entry", evidence)


@pytest.mark.parametrize("agent_name", ["codex", "claude-code"])
def test_equal_text_without_verified_cross_surface_ref_is_not_merged(
    tmp_path: Path,
    agent_name: str,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    claude_root = tmp_path / "claude"
    native_root = codex_root if agent_name == "codex" else claude_root
    transcript = native_root / "bound" / "native-without-session.jsonl"
    text = "完全相同的文字不能成为跨任务合并依据。"
    write_correlated_native_conversation(
        transcript,
        agent_name=agent_name,
        workspace_root=workspace_root,
        session_id="native-session",
        text=text,
        include_native_session_id=False,
    )
    capture_correlated_hook_prompt(
        ConversationInbox(state),
        agent_name=agent_name,
        workspace=workspace,
        identity=identity,
        session_id="unrelated-hook-session",
        text=text,
        transcript_path=None,
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=claude_root,
            cursor_root=tmp_path / "missing-cursor",
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch=f"no-content-merge:{agent_name}",
    )
    projections = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )

    assert len(projections) == 2
    assert len({item["content_digest"] for item in projections}) == 1
    assert len({item["cluster_id"] for item in projections}) == 2


def test_late_verified_cross_surface_alias_atomically_repairs_evidence_and_card(
    tmp_path: Path,
    monkeypatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    transcript = codex_root / "bound" / "session-a.jsonl"
    text = "我说的心流是减少切换并连续推进。"
    write_correlated_native_conversation(
        transcript,
        agent_name="codex",
        workspace_root=workspace_root,
        session_id="session-a",
        text=text,
    )
    monkeypatch.setenv("SHARED_CONTEXT_CODEX_SESSIONS_ROOT", str(codex_root))
    inbox = ConversationInbox(state)
    capture_correlated_hook_prompt(
        inbox,
        agent_name="codex",
        workspace=workspace,
        identity=identity,
        session_id="session-a",
        text=text,
        transcript_path=None,
        reliable_refs=False,
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=tmp_path / "missing-claude",
            cursor_root=tmp_path / "missing-cursor",
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="late-correlation",
    )
    projections = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(projections) == 2
    assert len({item["cluster_id"] for item in projections}) == 2

    store = UserDistillationStore(state.paths)
    claims = [
        persisted_projection_claim(
            store,
            projection,
            claim_id=f"claim-{index}",
        )
        for index, projection in enumerate(projections, start=1)
    ]
    for claim in claims:
        assert store.append_evidence(claim)["status"] == "created"
    assert evidence_threshold("user_lexicon_entry", claims)
    card = KnowledgeCardDraft(
        local_resource_id="lcard-late-cluster-alias",
        owner_user_id=identity.user_id,
        resource_type="user_lexicon_entry",
        title="心流",
        summary="减少切换并连续推进。",
        work_domain="technology",
        candidate_anchor="subject-hmac:same-candidate",
        candidate_identity="candidate-heart-flow",
        content_body=(
            "核心含义：减少切换并连续推进。\n\n"
            "语境义项：用于描述技术文档或产品交互连续、少跳跃。\n\n"
            "行动翻译：保持结构与操作路径连贯。\n\n"
            "常见误解：不等于无计划地持续工作。"
        ),
        person_specific_delta="这里的心流特指减少工作切换并保持连续推进，不是泛指专注状态。",
        scope_applications=[],
        evidence_refs=[item.claim_id for item in claims],
        future_use_questions=["他说心流时是什么意思？"],
    )
    store.record_card_control(card, 1, card.content_hash)
    assert store.get_card_control(card.local_resource_id)[
        "maintenance_state"
    ] == "clean"
    for projection in projections:
        runtime.commit_processing_unit(
            route_scope="user_distillation",
            processing_unit_id=str(projection["processing_unit_id"]),
            lease_token=str(projection["lease_token"]),
            target_receipts=[],
        )

    raw = {
        "prompt": text,
        "session_id": "session-a",
        "window_id": "window-session-a",
        "turn_id": "turn-session-a",
        "transcript_path": str(transcript),
    }
    safe_refs = normalize_agent_hook(
        "codex",
        "UserPromptSubmit",
        raw,
        workspace.root_path,
    )[0].payload
    assert inbox.capture_transcript_delta(
        "codex",
        "UserPromptSubmit",
        raw,
        workspace,
        safe_refs,
        identity,
    )["status"] == "baseline_updated"
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )
    pending_repairs = runtime.pending_logical_cluster_repairs(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert len(pending_repairs) == 1

    engine = UserDistillationRouteEngine(
        state,
        conversation_runtime=runtime,
        generated_assets=object(),
    )
    repaired = engine._drain_logical_cluster_repairs(
        AuthenticatedPrincipal.from_identity(identity),
        workspace,
        execution_guard=lambda: None,
    )
    assert repaired["repair_count"] == 1
    assert set(repaired["remapped_claim_ids"]) in (
        {claims[0].claim_id},
        {claims[1].claim_id},
    )
    remapped = store.list_evidence(
        identity.user_id,
        "subject-hmac:same-candidate",
        "user_lexicon_entry",
    )
    assert len({item.cluster_id for item in remapped}) == 1
    assert not evidence_threshold("user_lexicon_entry", remapped)
    assert store.get_card_control(card.local_resource_id)[
        "maintenance_state"
    ] == "needs_refresh"
    assert runtime.pending_logical_cluster_repairs(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    ) == []

    replay = persisted_projection_claim(
        store,
        projections[0],
        claim_id="claim-replay-same-source-range",
    )
    replayed = store.append_evidence(replay)
    assert replayed["status"] == "duplicate"
    assert len(
        {
            item.cluster_id
            for item in store.list_evidence(
                identity.user_id,
                "subject-hmac:same-candidate",
                "user_lexicon_entry",
            )
        }
    ) == 1


def test_native_cluster_is_stable_when_correlated_hook_appears_after_evidence(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root, workspace_id="workspace-a")
    codex_root = tmp_path / "codex"
    transcript = codex_root / "bound" / "session-a.jsonl"
    text = "我说的心流是减少切换并连续推进。"
    write_correlated_native_conversation(
        transcript,
        agent_name="codex",
        workspace_root=workspace_root,
        session_id="session-a",
        text=text,
    )
    runtime = ConversationGovernanceRuntime(
        state,
        resolvers=AgentHistoryResolverRegistry(
            codex_root=codex_root,
            claude_root=tmp_path / "missing-claude",
            cursor_root=tmp_path / "missing-cursor",
        ),
        projection_profiles={"user_distillation": USER_WORK_ANCHOR_PROFILE},
    )
    adopt_and_reconcile(
        runtime,
        identity,
        workspace,
        policy_epoch="native-first-stable-cluster",
    )
    native_projection = runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )[0]
    store = UserDistillationStore(state.paths)
    native_claim = persisted_projection_claim(
        store,
        native_projection,
        claim_id="claim-native-first",
    )
    store.append_evidence(native_claim)
    runtime.commit_processing_unit(
        route_scope="user_distillation",
        processing_unit_id=str(native_projection["processing_unit_id"]),
        lease_token=str(native_projection["lease_token"]),
        target_receipts=[],
    )

    capture_correlated_hook_prompt(
        ConversationInbox(state),
        agent_name="codex",
        workspace=workspace,
        identity=identity,
        session_id="session-a",
        text=text,
        transcript_path=None,
    )
    runtime.reconcile(
        route_scope="user_distillation",
        identity=identity,
        workspace=workspace,
    )

    assert runtime.claim_projection_batch(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    ) == []
    assert runtime.pending_logical_cluster_repairs(
        route_scope="user_distillation",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    ) == []
    persisted = store.list_evidence(
        identity.user_id,
        "subject-hmac:same-candidate",
        "user_lexicon_entry",
    )
    assert [item.cluster_id for item in persisted] == [native_claim.cluster_id]
