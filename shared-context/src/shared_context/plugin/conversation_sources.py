from __future__ import annotations

from contextlib import closing
import json
import os
import sqlite3
import stat as stat_module
import threading
import time
from bisect import bisect_right
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable, Protocol

import orjson
from urllib.parse import unquote, urlparse

from ..contracts.llm_transport import (
    INTERNAL_LLM_PROMPT_MARKER,
    is_cli_sandbox_path,
)
from ..contracts.models import WorkspaceRecord
from ..contracts.utils import sha256_text, stable_id
from .antigravity_transcript import visible_prompt as antigravity_visible_prompt
from .artifact_provenance import normalize_observation_path, record_artifact_observations
from .conversation_attribution import is_quoted_or_forwarded_text
from .conversation_inbox import INBOX_SCHEMA_VERSION
from .conversation_identity import (
    native_transcript_ref_id,
    session_ref_id,
    window_ref_id,
)
from .conversation_models import ResolverCoverage, SourceInventory, TranscriptChunk, TranscriptMessage, TranscriptSource
from .execution_fence import ExecutionFence, noop_execution_guard


SHARED_HISTORY_INVENTORY_TTL_SECONDS = 15 * 60
SHARED_HISTORY_INVENTORY_MAX_ENTRIES = 8
HISTORY_CANDIDATE_SNAPSHOT_TTL_SECONDS = 2 * 60 * 60
HISTORY_CANDIDATE_SNAPSHOT_MAX_ENTRIES = 8
SAFE_MESSAGE_CACHE_MAX_CHARS = 128 * 1024 * 1024
HISTORY_FILE_INSPECTION_CONCURRENCY = 4


@dataclass(frozen=True)
class HistoryFileInspection:
    binding_evidence: tuple[str, ...]
    messages: tuple[TranscriptMessage, ...]
    artifact_observations: tuple[dict[str, Any], ...]
    conversation_identity_refs: dict[str, str]
    modified_at_ns: int
    size_bytes: int


@dataclass(frozen=True)
class HistoryFilePreflight:
    binding_evidence: tuple[str, ...]
    conversation_identity_refs: dict[str, str]
    modified_at_ns: int
    size_bytes: int


@dataclass(frozen=True)
class HistoryCandidateSnapshot:
    cursors: tuple[str, ...]
    paths: tuple[Path, ...]


@dataclass(frozen=True)
class TranscriptRangeRequest:
    cursor_from: int
    cursor_to: int
    max_messages: int
    max_chars: int
    max_message_chars: int = 0

    def __post_init__(self) -> None:
        if int(self.cursor_from) < 0:
            raise ValueError("history_range_cursor_from_invalid")
        if int(self.cursor_to) <= int(self.cursor_from):
            raise ValueError("history_range_cursor_to_invalid")
        if int(self.max_messages) <= 0:
            raise ValueError("history_range_max_messages_invalid")
        if int(self.max_chars) <= 0:
            raise ValueError("history_range_max_chars_invalid")
        if int(self.max_message_chars) < 0:
            raise ValueError("history_range_max_message_chars_invalid")


class AgentHistoryResolver(Protocol):
    agent_name: str

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
        source_after: str = "",
        source_limit: int = 0,
    ) -> tuple[list[TranscriptSource], ResolverCoverage]: ...

    def read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        max_messages: int,
        max_chars: int,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> TranscriptChunk: ...

    def read_sampled_ranges(
        self,
        source: TranscriptSource,
        ranges: list[TranscriptRangeRequest],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[TranscriptChunk]: ...

    def refresh_source(
        self,
        source: TranscriptSource,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> TranscriptSource | None: ...


class JsonlAgentResolver:
    agent_name = "generic"
    projection_version = "safe_messages.v2"
    collapse_native_session_snapshots = False

    def __init__(self, root: Path):
        self.root = root.expanduser()
        self._message_cache_lock = threading.RLock()
        self._message_cache: OrderedDict[
            tuple[str, int, int], tuple[tuple[TranscriptMessage, ...], int]
        ] = OrderedDict()
        self._message_cache_chars = 0
        self._candidate_snapshot_lock = threading.RLock()
        self._candidate_snapshots: OrderedDict[
            tuple[str, str, str], tuple[float, HistoryCandidateSnapshot]
        ] = OrderedDict()

    def candidate_files(
        self,
        _workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[Path]:
        guard = execution_guard or noop_execution_guard
        guard()
        if not self.root.exists():
            return
        for path in self.root.rglob("*.jsonl"):
            guard()
            yield path
        guard()

    def _ordered_candidate_snapshot(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str,
        *,
        execution_guard: Callable[[], None],
    ) -> tuple[HistoryCandidateSnapshot, bool]:
        """Return one stable ordered path set shared by paginated discovery."""

        execution_guard()
        cache_key = (
            str(workspace.workspace_id),
            str(Path(workspace.root_path).resolve()),
            str(history_since_at or ""),
        )
        with self._candidate_snapshot_lock:
            current = time.monotonic()
            expired = [
                key
                for key, (expires_at, _snapshot) in self._candidate_snapshots.items()
                if expires_at <= current
            ]
            for key in expired:
                self._candidate_snapshots.pop(key, None)
            cached = self._candidate_snapshots.get(cache_key)
            if cached is not None:
                snapshot = cached[1]
                self._candidate_snapshots[cache_key] = (
                    current + HISTORY_CANDIDATE_SNAPSHOT_TTL_SECONDS,
                    snapshot,
                )
                self._candidate_snapshots.move_to_end(cache_key)
                execution_guard()
                return snapshot, True

            candidates: list[tuple[str, Path]] = []
            for path in self.candidate_files(
                workspace,
                execution_guard=execution_guard,
            ):
                execution_guard()
                candidates.append(
                    (
                        f"{self.agent_name}|{self.source_id(path)}",
                        path,
                    )
                )
            candidates.sort(
                key=lambda item: item[0]
            )
            snapshot = HistoryCandidateSnapshot(
                cursors=tuple(item[0] for item in candidates),
                paths=tuple(item[1] for item in candidates),
            )
            refreshed_at = time.monotonic()
            self._candidate_snapshots[cache_key] = (
                refreshed_at + HISTORY_CANDIDATE_SNAPSHOT_TTL_SECONDS,
                snapshot,
            )
            self._candidate_snapshots.move_to_end(cache_key)
            while (
                len(self._candidate_snapshots)
                > HISTORY_CANDIDATE_SNAPSHOT_MAX_ENTRIES
            ):
                self._candidate_snapshots.popitem(last=False)
            execution_guard()
            return snapshot, False

    def binding_evidence(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[str]:
        guard = execution_guard or noop_execution_guard
        guard()
        root = Path(workspace.root_path).resolve()
        evidence: list[str] = []
        checked_user_message = False
        for index, item in enumerate(
            iter_jsonl(path, limit=50, execution_guard=guard),
            start=1,
        ):
            guard()
            for candidate in record_workspace_paths(item):
                guard()
                if is_cli_sandbox_path(candidate):
                    return []
                if not evidence and paths_bind(candidate, root):
                    evidence.append("history_cwd_matches_workspace")
            for role, text, _ts in messages_from_record(item):
                if str(text or "").lstrip().startswith(INTERNAL_LLM_PROMPT_MARKER):
                    return []
                if role == "user":
                    checked_user_message = True
            if evidence and (checked_user_message or index >= 15):
                break
        return evidence

    def inspect_file(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        history_since_at: str,
        *,
        execution_guard: Callable[[], None],
    ) -> HistoryFileInspection | None:
        """Build all safe native-source facts for one stable file snapshot."""

        execution_guard()
        evidence = self.binding_evidence(
            path,
            workspace,
            execution_guard=execution_guard,
        )
        if not evidence:
            return None
        stat = path.stat()
        messages = self._projected_messages_for_snapshot(
            path,
            stat.st_mtime_ns,
            stat.st_size,
            execution_guard=execution_guard,
        )
        artifact_observations = (
            _guarded_transcript_artifact_observations(
                path,
                self.agent_name,
                history_since_at=history_since_at,
                workspace_root=Path(workspace.root_path),
                execution_guard=execution_guard,
            )
            if self.agent_name in {"codex", "claude-code", "antigravity"}
            else []
        )
        conversation_identity_refs = (
            native_conversation_identity_refs(
                path,
                self.agent_name,
                execution_guard=execution_guard,
            )
            if self.agent_name in {"codex", "claude-code", "antigravity"}
            else {}
        )
        current = path.stat()
        if (
            int(current.st_mtime_ns) != int(stat.st_mtime_ns)
            or int(current.st_size) != int(stat.st_size)
        ):
            raise OSError("history_source_changed_during_inspection")
        return HistoryFileInspection(
            tuple(evidence),
            messages,
            tuple(artifact_observations),
            conversation_identity_refs,
            int(stat.st_mtime_ns),
            int(stat.st_size),
        )

    def inspect_file_preflight(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None],
    ) -> HistoryFilePreflight | None:
        """Read only binding and opaque identity before any full projection."""

        execution_guard()
        stat = path.stat()
        evidence = self.binding_evidence(
            path,
            workspace,
            execution_guard=execution_guard,
        )
        if not evidence:
            return None
        identities = native_conversation_identity_refs(
            path,
            self.agent_name,
            execution_guard=execution_guard,
        )
        current = path.stat()
        if (
            int(current.st_mtime_ns) != int(stat.st_mtime_ns)
            or int(current.st_size) != int(stat.st_size)
        ):
            raise OSError("history_source_changed_during_preflight")
        return HistoryFilePreflight(
            tuple(evidence),
            identities,
            int(stat.st_mtime_ns),
            int(stat.st_size),
        )

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
        source_after: str = "",
        source_limit: int = 0,
    ) -> tuple[list[TranscriptSource], ResolverCoverage]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        if not self.root.exists():
            return [], ResolverCoverage(self.agent_name, "unavailable", unavailable_reason="history_root_missing")
        sources: list[TranscriptSource] = []
        inspected = 0
        unreadable = 0
        excluded_outside_lookback = 0
        candidates, candidate_snapshot_reused = (
            self._ordered_candidate_snapshot(
                workspace,
                history_since_at,
                execution_guard=guard,
            )
        )
        guard()
        candidate_start = (
            bisect_right(candidates.cursors, str(source_after))
            if source_after
            else 0
        )
        bounded_limit = max(0, int(source_limit))
        candidate_stop = (
            min(len(candidates.paths), candidate_start + bounded_limit)
            if bounded_limit
            else len(candidates.paths)
        )
        selected = candidates.paths[candidate_start:candidate_stop]
        selected_cursors = candidates.cursors[
            candidate_start:candidate_stop
        ]
        candidate_scan_exhausted = (
            candidate_stop >= len(candidates.paths)
        )
        candidate_scan_cursor = (
            ""
            if candidate_scan_exhausted or not selected
            else selected_cursors[-1]
        )
        selected_cursor_by_path = dict(zip(selected, selected_cursors))

        def candidate_key(path: Path) -> str:
            guard()
            return selected_cursor_by_path[path]

        guard()
        selected_files: list[Path] = []
        for path in selected:
            guard()
            if not path.is_file():
                continue
            inspected += 1
            selected_files.append(path)

        full_scan_files = list(selected_files)
        preflight_checked = 0
        preflight_bound = 0
        collapsed_snapshot_candidates = 0
        snapshot_group_count = 0
        if self.collapse_native_session_snapshots and len(selected_files) > 1:
            preflights: dict[Path, HistoryFilePreflight | None] = {}
            with ThreadPoolExecutor(
                max_workers=min(
                    HISTORY_FILE_INSPECTION_CONCURRENCY,
                    len(selected_files),
                ),
                thread_name_prefix=f"{self.agent_name}-history-preflight",
            ) as executor:
                futures = {
                    path: executor.submit(
                        self.inspect_file_preflight,
                        path,
                        workspace,
                        execution_guard=guard,
                    )
                    for path in selected_files
                }
                for path in selected_files:
                    preflight_checked += 1
                    try:
                        preflights[path] = futures[path].result()
                    except (OSError, UnicodeError, json.JSONDecodeError):
                        unreadable += 1

            groups: dict[tuple[str, str], list[tuple[Path, HistoryFilePreflight]]] = {}
            for path in selected_files:
                preflight = preflights.get(path)
                if preflight is None:
                    continue
                preflight_bound += 1
                refs = preflight.conversation_identity_refs
                session_ref = str(refs.get("session", ""))
                window_ref = str(refs.get("window", ""))
                group_key = (
                    ("session", session_ref)
                    if session_ref
                    else ("window", window_ref)
                    if window_ref
                    else ("source", self.source_id(path))
                )
                groups.setdefault(group_key, []).append((path, preflight))

            representatives: set[Path] = set()
            for group in groups.values():
                if len(group) == 1:
                    representatives.add(group[0][0])
                    continue
                snapshot_group_count += 1
                largest = max(
                    group,
                    key=lambda item: (
                        item[1].size_bytes,
                        item[1].modified_at_ns,
                        str(item[0]),
                    ),
                )[0]
                newest = max(
                    group,
                    key=lambda item: (
                        item[1].modified_at_ns,
                        item[1].size_bytes,
                        str(item[0]),
                    ),
                )[0]
                representatives.update((largest, newest))
                collapsed_snapshot_candidates += len(group) - len(
                    {largest, newest}
                )
            full_scan_files = sorted(representatives, key=candidate_key)

        inspections: dict[Path, HistoryFileInspection | None] = {}
        if len(full_scan_files) <= 1:
            for path in full_scan_files:
                try:
                    inspections[path] = self.inspect_file(
                        path,
                        workspace,
                        history_since_at,
                        execution_guard=guard,
                    )
                except (OSError, UnicodeError, json.JSONDecodeError):
                    unreadable += 1
        else:
            with ThreadPoolExecutor(
                max_workers=min(
                    HISTORY_FILE_INSPECTION_CONCURRENCY,
                    len(full_scan_files),
                ),
                thread_name_prefix=f"{self.agent_name}-history-inspect",
            ) as executor:
                futures = {
                    path: executor.submit(
                        self.inspect_file,
                        path,
                        workspace,
                        history_since_at,
                        execution_guard=guard,
                    )
                    for path in full_scan_files
                }
                # Consume in candidate order so source ordering and partial
                # coverage remain deterministic regardless of completion order.
                for path in full_scan_files:
                    try:
                        inspections[path] = futures[path].result()
                    except (OSError, UnicodeError, json.JSONDecodeError):
                        unreadable += 1

        guard()
        for path in full_scan_files:
            inspection = inspections.get(path)
            if inspection is None:
                continue
            try:
                evidence = list(inspection.binding_evidence)
                projected_messages = inspection.messages
                end_cursor = 0
                retained_from_cursor = 0
                evidence_window_start = ""
                evidence_window_end = ""
                logical_content_hashes: list[str] = []
                eligible_message_count = 0
                for message in projected_messages:
                    guard()
                    logical_content_hashes.append(message.content_hash)
                    end_cursor = max(end_cursor, int(message.cursor))
                    if not timestamp_in_window(
                        message.timestamp,
                        history_since_at,
                    ):
                        continue
                    eligible_message_count += 1
                    retained_from_cursor = (
                        int(message.cursor)
                        if retained_from_cursor <= 0
                        else min(retained_from_cursor, int(message.cursor))
                    )
                    if message.timestamp:
                        evidence_window_start = min(
                            evidence_window_start or message.timestamp,
                            message.timestamp,
                        )
                        evidence_window_end = max(evidence_window_end, message.timestamp)
                guard()
            except (OSError, UnicodeError, json.JSONDecodeError):
                unreadable += 1
                continue
            if end_cursor <= 0 or retained_from_cursor <= 0:
                excluded_outside_lookback += 1
                continue
            guard()
            source_id = self.source_id(path)
            guard()
            artifact_observations = list(
                inspection.artifact_observations
            )
            conversation_identity_refs = dict(
                inspection.conversation_identity_refs
            )
            guard()
            sources.append(
                TranscriptSource(
                    source_id=source_id,
                    agent_name=self.agent_name,
                    locator=str(path.resolve()),
                    workspace_id=workspace.workspace_id,
                    end_cursor=end_cursor,
                    binding_evidence=evidence,
                    modified_at_ns=inspection.modified_at_ns,
                    size_bytes=inspection.size_bytes,
                    metadata={
                        "format": "jsonl",
                        "current_os_user_only": True,
                        "projection_version": self.projection_version,
                        "history_since_at": history_since_at,
                        "evidence_window_start": evidence_window_start,
                        "evidence_window_end": evidence_window_end,
                        "retained_from_cursor": retained_from_cursor,
                        "logical_message_count": len(logical_content_hashes),
                        "eligible_message_count": eligible_message_count,
                        "source_revision_proof": sha256_text(
                            "\n".join(logical_content_hashes)
                        ),
                        "runtime_injected_content_excluded": True,
                        "artifact_observations": artifact_observations,
                        "artifact_observation_mode": "transcript_tool_headers_only",
                        "logical_conversation_identity_refs": (
                            conversation_identity_refs
                        ),
                    },
                )
            )
            guard()
        status = "complete" if unreadable == 0 else "partial"
        reason = "" if inspected else "no_history_files"
        if inspected and unreadable:
            reason = "some_history_files_unreadable"
        fence.force()
        return sources, ResolverCoverage(
            self.agent_name,
            status,
            source_count=len(sources),
            unavailable_reason=reason,
            details={
                "inspected_files": inspected,
                "fully_inspected_files": len(full_scan_files),
                "preflight_checked_files": preflight_checked,
                "preflight_bound_files": preflight_bound,
                "exact_session_snapshot_groups": snapshot_group_count,
                "exact_session_snapshot_candidates_collapsed": (
                    collapsed_snapshot_candidates
                ),
                "snapshot_representative_policy": (
                    "largest_and_newest"
                    if self.collapse_native_session_snapshots
                    else "disabled"
                ),
                "candidate_scanned": len(selected),
                "candidate_snapshot_reused": candidate_snapshot_reused,
                "candidate_snapshot_ttl_seconds": (
                    HISTORY_CANDIDATE_SNAPSHOT_TTL_SECONDS
                ),
                "candidate_snapshot_sliding_expiry": True,
                "candidate_snapshot_size": len(candidates.paths),
                "unreadable_files": unreadable,
                "excluded_outside_lookback": excluded_outside_lookback,
                "history_since_at": history_since_at,
                "projection_version": self.projection_version,
                "candidate_scan_cursor": candidate_scan_cursor,
                "candidate_scan_exhausted": candidate_scan_exhausted,
                "candidate_limit": bounded_limit,
            },
        )

    def refresh_source(
        self,
        source: TranscriptSource,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> TranscriptSource | None:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        path = Path(source.locator)
        if self.source_id(path) != source.source_id or not path.is_file():
            return None
        stat = path.stat()
        if (
            source.access_status == "readable"
            and int(source.modified_at_ns or 0) == int(stat.st_mtime_ns)
            and int(source.size_bytes or 0) == int(stat.st_size)
            and str(source.metadata.get("history_since_at", ""))
            == str(history_since_at or "")
        ):
            fence.force()
            return source
        inspection = self.inspect_file(
            path,
            workspace,
            history_since_at,
            execution_guard=guard,
        )
        if inspection is None:
            return None
        evidence = list(inspection.binding_evidence)
        end_cursor = 0
        retained_from_cursor = 0
        evidence_window_start = ""
        evidence_window_end = ""
        logical_content_hashes: list[str] = []
        eligible_message_count = 0
        projected_messages = inspection.messages
        for message in projected_messages:
            guard()
            cursor = int(message.cursor)
            end_cursor = max(end_cursor, cursor)
            logical_content_hashes.append(message.content_hash)
            if not timestamp_in_window(
                message.timestamp,
                history_since_at,
            ):
                continue
            eligible_message_count += 1
            retained_from_cursor = (
                cursor
                if retained_from_cursor <= 0
                else min(retained_from_cursor, cursor)
            )
            if message.timestamp:
                evidence_window_start = min(
                    evidence_window_start or message.timestamp,
                    message.timestamp,
                )
                evidence_window_end = max(evidence_window_end, message.timestamp)
        if end_cursor <= 0 or retained_from_cursor <= 0:
            return None
        fence.force()
        artifact_observations = list(inspection.artifact_observations)
        conversation_identity_refs = dict(
            inspection.conversation_identity_refs
        )
        fence.force()
        return TranscriptSource(
            source_id=source.source_id,
            agent_name=self.agent_name,
            locator=str(path.resolve()),
            workspace_id=workspace.workspace_id,
            end_cursor=end_cursor,
            binding_evidence=evidence,
            modified_at_ns=inspection.modified_at_ns,
            size_bytes=inspection.size_bytes,
            metadata={
                **dict(source.metadata),
                "source_snapshot_deferred": False,
                "source_snapshot_deferred_reason": "",
                "format": "jsonl",
                "current_os_user_only": True,
                "projection_version": self.projection_version,
                "history_since_at": history_since_at,
                "evidence_window_start": evidence_window_start,
                "evidence_window_end": evidence_window_end,
                "retained_from_cursor": retained_from_cursor,
                "logical_message_count": end_cursor,
                "eligible_message_count": eligible_message_count,
                "source_revision_proof": sha256_text(
                    "\n".join(logical_content_hashes)
                ),
                "runtime_injected_content_excluded": True,
                "artifact_observations": artifact_observations,
                "artifact_observation_mode": "transcript_tool_headers_only",
                "logical_conversation_identity_refs": (
                    conversation_identity_refs
                ),
            },
        )

    def source_id(self, path: Path) -> str:
        return stable_id(
            "history",
            f"{self.agent_name}:{path.resolve()}:{self.projection_version}",
        )

    def _projected_messages_for_snapshot(
        self,
        path: Path,
        modified_at_ns: int,
        size_bytes: int,
        *,
        execution_guard: Callable[[], None],
    ) -> tuple[TranscriptMessage, ...]:
        """Return one immutable safe-message projection for a file snapshot.

        Inventory, history triage and every Route projection otherwise parse
        the same multi-megabyte JSONL from the beginning.  This cache contains
        only the resolver's already-sanitized user/final/summary messages; it
        never contains reasoning, tool output or raw JSONL records and is not
        persisted.
        """

        execution_guard()
        key = self._message_snapshot_key(
            path,
            modified_at_ns,
            size_bytes,
        )
        cached = self._load_projected_messages(key)
        if cached is not None:
            return cached
        messages = tuple(
            self.iter_messages(
                path,
                history_since_at="",
                execution_guard=execution_guard,
            )
        )
        execution_guard()
        current = path.stat()
        if (
            int(current.st_mtime_ns) != int(modified_at_ns)
            or int(current.st_size) != int(size_bytes)
        ):
            raise OSError("history_source_changed_during_projection")
        self._store_projected_messages(key, messages)
        return messages

    @staticmethod
    def _message_snapshot_key(
        path: Path,
        modified_at_ns: int,
        size_bytes: int,
    ) -> tuple[str, int, int]:
        return (
            str(path.resolve()),
            int(modified_at_ns),
            int(size_bytes),
        )

    def _load_projected_messages(
        self,
        key: tuple[str, int, int],
    ) -> tuple[TranscriptMessage, ...] | None:
        with self._message_cache_lock:
            cached = self._message_cache.get(key)
            if cached is None:
                return None
            self._message_cache.move_to_end(key)
            return cached[0]

    def _store_projected_messages(
        self,
        key: tuple[str, int, int],
        messages: tuple[TranscriptMessage, ...],
    ) -> None:
        char_count = sum(len(item.text) for item in messages)
        # A single pathological session is still usable, but it should not
        # evict and then duplicate the entire bounded cache.
        if char_count <= SAFE_MESSAGE_CACHE_MAX_CHARS:
            with self._message_cache_lock:
                existing = self._message_cache.pop(key, None)
                if existing is not None:
                    self._message_cache_chars -= int(existing[1])
                self._message_cache[key] = (messages, char_count)
                self._message_cache_chars += char_count
                while (
                    self._message_cache
                    and self._message_cache_chars
                    > SAFE_MESSAGE_CACHE_MAX_CHARS
                ):
                    _old_key, (_old_messages, old_chars) = (
                        self._message_cache.popitem(last=False)
                    )
                    self._message_cache_chars -= int(old_chars)

    def iter_messages(
        self,
        path: Path,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[TranscriptMessage]:
        guard = execution_guard or noop_execution_guard
        guard()
        cursor = 0
        for record in iter_jsonl(path, execution_guard=guard):
            guard()
            for role, text, timestamp in messages_from_record(record):
                guard()
                cleaned = clean_message_text(text)
                if not cleaned or is_runtime_injected_message(role, cleaned):
                    continue
                cursor += 1
                if not timestamp_in_window(timestamp, history_since_at):
                    continue
                yield TranscriptMessage(
                    cursor=cursor,
                    role=role,
                    text=cleaned,
                    content_hash=sha256_text(f"{role}:{cleaned}"),
                    timestamp=timestamp,
                )

    def read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        max_messages: int = 40,
        max_chars: int = 24000,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> TranscriptChunk:
        guard = execution_guard or noop_execution_guard
        projected_messages = self._validated_projected_messages(
            source,
            execution_guard=guard,
        )
        return self._chunk_from_projected_messages(
            source,
            projected_messages,
            TranscriptRangeRequest(
                cursor_from=int(cursor_from),
                cursor_to=int(cursor_to),
                max_messages=int(max_messages),
                max_chars=int(max_chars),
            ),
            execution_guard=guard,
        )

    def read_sampled_ranges(
        self,
        source: TranscriptSource,
        ranges: list[TranscriptRangeRequest],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[TranscriptChunk]:
        """Read many bounded cursor ranges from one immutable safe snapshot."""

        guard = execution_guard or noop_execution_guard
        guard()
        if not ranges:
            return []
        projected_messages = self._validated_projected_messages(
            source,
            execution_guard=guard,
        )
        chunks: list[TranscriptChunk] = []
        for request in ranges:
            guard()
            chunks.append(
                self._chunk_from_projected_messages(
                    source,
                    projected_messages,
                    request,
                    execution_guard=guard,
                )
            )
        guard()
        return chunks

    def _validated_projected_messages(
        self,
        source: TranscriptSource,
        *,
        execution_guard: Callable[[], None],
    ) -> tuple[TranscriptMessage, ...]:
        execution_guard()
        path = Path(source.locator)
        if self.source_id(path) != source.source_id:
            raise PermissionError("history_source_identity_mismatch")
        stat = path.stat()
        if (
            int(stat.st_mtime_ns) != int(source.modified_at_ns)
            or int(stat.st_size) != int(source.size_bytes)
        ):
            raise OSError("history_source_snapshot_changed")
        projected_messages = self._projected_messages_for_snapshot(
            path,
            stat.st_mtime_ns,
            stat.st_size,
            execution_guard=execution_guard,
        )
        execution_guard()
        current = path.stat()
        if (
            int(current.st_mtime_ns) != int(source.modified_at_ns)
            or int(current.st_size) != int(source.size_bytes)
        ):
            raise OSError("history_source_snapshot_changed")
        return projected_messages

    def _chunk_from_projected_messages(
        self,
        source: TranscriptSource,
        projected_messages: tuple[TranscriptMessage, ...],
        request: TranscriptRangeRequest,
        *,
        execution_guard: Callable[[], None],
    ) -> TranscriptChunk:
        execution_guard()
        cursor_from = int(request.cursor_from)
        cursor_to = int(request.cursor_to)
        max_messages = int(request.max_messages)
        max_chars = int(request.max_chars)
        max_message_chars = int(request.max_message_chars)
        history_since_at = str(source.metadata.get("history_since_at", ""))
        start_index = bisect_right(
            projected_messages,
            cursor_from,
            key=lambda item: int(item.cursor),
        )
        stop_index = bisect_right(
            projected_messages,
            cursor_to,
            lo=start_index,
            key=lambda item: int(item.cursor),
        )
        messages: list[TranscriptMessage] = []
        char_count = 0
        truncated = False
        text_truncated_cursors: list[int] = []
        for index in range(start_index, stop_index):
            execution_guard()
            message = projected_messages[index]
            if not timestamp_in_window(message.timestamp, history_since_at):
                continue
            if len(messages) >= max_messages:
                truncated = True
                break
            if max_message_chars and len(message.text) > max_message_chars:
                message = replace(
                    message,
                    text=message.text[:max_message_chars],
                )
                text_truncated_cursors.append(int(message.cursor))
                truncated = True
            if char_count + len(message.text) > max_chars:
                if not messages:
                    message = replace(
                        message,
                        text=message.text[:max_chars],
                    )
                    messages.append(message)
                    char_count = len(message.text)
                    if int(message.cursor) not in text_truncated_cursors:
                        text_truncated_cursors.append(int(message.cursor))
                truncated = True
                break
            messages.append(message)
            char_count += len(message.text)
        execution_guard()
        actual_to = messages[-1].cursor if messages else cursor_from
        content_hashes: list[str] = []
        message_roles: set[str] = set()
        evidence_window_start = ""
        evidence_window_end = ""
        for message in messages:
            execution_guard()
            content_hashes.append(message.content_hash)
            message_roles.add(message.role)
            if message.timestamp:
                evidence_window_start = min(
                    evidence_window_start or message.timestamp,
                    message.timestamp,
                )
                evidence_window_end = max(evidence_window_end, message.timestamp)
        execution_guard()
        digest = sha256_text("\n".join(content_hashes))
        execution_guard()
        return TranscriptChunk(
            source=source,
            cursor_from=cursor_from,
            cursor_to=actual_to,
            messages=messages,
            content_hash=digest,
            truncated=truncated or actual_to < cursor_to,
            coverage={
                "requested_cursor_to": cursor_to,
                "message_count": len(messages),
                "message_roles": sorted(message_roles),
                "message_text_truncated": bool(text_truncated_cursors),
                "message_text_truncated_cursors": text_truncated_cursors,
                "truncated_message_content_hash_preserved": bool(
                    text_truncated_cursors
                ),
                "projection_version": str(source.metadata.get("projection_version", "")),
                "history_since_at": history_since_at,
                "evidence_window_start": evidence_window_start,
                "evidence_window_end": evidence_window_end,
                "raw_transcript_persisted": False,
                "reasoning_content_excluded": True,
                "tool_execution_content_excluded": True,
                "runtime_injected_content_excluded": True,
            },
        )


class CodexHistoryResolver(JsonlAgentResolver):
    agent_name = "codex"
    projection_version = "codex_native_window.v4"
    collapse_native_session_snapshots = True

    def binding_evidence(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[str]:
        evidence = super().binding_evidence(
            path,
            workspace,
            execution_guard=execution_guard,
        )
        return ["codex_session_meta_cwd", *evidence] if evidence else []

    def inspect_file(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        history_since_at: str,
        *,
        execution_guard: Callable[[], None],
    ) -> HistoryFileInspection | None:
        """Inspect Codex messages, Artifact headers and identity in one pass."""

        execution_guard()
        evidence = self.binding_evidence(
            path,
            workspace,
            execution_guard=execution_guard,
        )
        if not evidence:
            return None
        stat = path.stat()
        messages, observations, identity_refs = self._scan_codex_file(
            path,
            message_history_since_at="",
            artifact_history_since_at=history_since_at,
            workspace_root=Path(workspace.root_path),
            collect_artifacts=True,
            collect_identities=True,
            execution_guard=execution_guard,
        )
        current = path.stat()
        if (
            int(current.st_mtime_ns) != int(stat.st_mtime_ns)
            or int(current.st_size) != int(stat.st_size)
        ):
            raise OSError("history_source_changed_during_inspection")
        key = self._message_snapshot_key(
            path,
            stat.st_mtime_ns,
            stat.st_size,
        )
        self._store_projected_messages(key, messages)
        return HistoryFileInspection(
            tuple(evidence),
            messages,
            observations,
            identity_refs,
            int(stat.st_mtime_ns),
            int(stat.st_size),
        )

    def iter_messages(
        self,
        path: Path,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[TranscriptMessage]:
        guard = execution_guard or noop_execution_guard
        messages, _observations, _identity_refs = self._scan_codex_file(
            path,
            message_history_since_at=history_since_at,
            artifact_history_since_at="",
            workspace_root=None,
            collect_artifacts=False,
            collect_identities=False,
            execution_guard=guard,
        )
        for message in messages:
            guard()
            yield message

    def _scan_codex_file(
        self,
        path: Path,
        *,
        message_history_since_at: str,
        artifact_history_since_at: str,
        workspace_root: Path | None,
        collect_artifacts: bool,
        collect_identities: bool,
        execution_guard: Callable[[], None],
    ) -> tuple[
        tuple[TranscriptMessage, ...],
        tuple[dict[str, Any], ...],
        dict[str, str],
    ]:
        guard = execution_guard
        guard()
        projected: list[TranscriptMessage] = []
        observations: list[dict[str, Any]] = []
        identity_refs = {
            "native_transcript": native_transcript_ref_id(
                self.agent_name,
                path,
            )
        }
        session_values: set[str] = set()
        window_values: set[str] = set()
        has_native_boundary = False
        cursor = 0
        pending_users: list[tuple[str, str, str]] = []
        pending_hashes: set[str] = set()
        turn_started_at = ""
        turn_is_recent = False
        last_assistant: tuple[str, str] | None = None

        def emit(role: str, text: str, timestamp: str) -> TranscriptMessage | None:
            nonlocal cursor
            guard()
            cleaned = clean_message_text(text)
            if not cleaned:
                return None
            cursor += 1
            return TranscriptMessage(
                cursor=cursor,
                role=role,
                text=cleaned,
                content_hash=sha256_text(f"{role}:{cleaned}"),
                timestamp=timestamp,
                quoted_or_forwarded=role == "user" and is_quoted_or_forwarded_text(cleaned),
            )

        for record_index, record in enumerate(
            iter_jsonl(path, execution_guard=guard),
            start=1,
        ):
            guard()
            if is_codex_native_turn_boundary(record):
                has_native_boundary = True
            record_type = str(record.get("type", "")).lower()
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            payload_type = str(payload.get("type", "")).lower()
            timestamp = str(record.get("timestamp") or record.get("created_at") or "")

            if collect_identities and record_index <= 100:
                containers: list[dict[str, Any]] = [record]
                if record_type == "session_meta":
                    containers.insert(0, payload)
                for container in containers:
                    guard()
                    session_value = first_identity_scalar(
                        container,
                        (
                            "session_id",
                            "sessionId",
                            "conversation_id",
                            "conversationId",
                            *(("id",) if record_type == "session_meta" else ()),
                        ),
                    )
                    if session_value:
                        session_values.add(session_value)
                    window_value = first_identity_scalar(
                        container,
                        (
                            "window_id",
                            "windowId",
                            "conversation_id",
                            "conversationId",
                        ),
                    )
                    if window_value:
                        window_values.add(window_value)

            if (
                collect_artifacts
                and len(observations) < 1000
                and timestamp_in_window(
                    timestamp,
                    artifact_history_since_at,
                )
            ):
                for observation in record_artifact_observations(
                    record,
                    self.agent_name,
                    timestamp,
                ):
                    guard()
                    normalized = normalize_observation_path(
                        observation,
                        workspace_root,
                    )
                    if normalized:
                        observations.append(normalized)
                    if len(observations) >= 1000:
                        break

            if record_type == "compacted":
                if timestamp_in_window(
                    timestamp,
                    message_history_since_at,
                ):
                    message = emit("summary", str(payload.get("message", "")), timestamp)
                    if message is not None:
                        projected.append(message)
                pending_users.clear()
                pending_hashes.clear()
                last_assistant = None
                continue

            extracted = messages_from_record(record)
            for role, text, message_timestamp in extracted:
                guard()
                cleaned = clean_message_text(text)
                if not cleaned or is_runtime_injected_message(role, cleaned):
                    continue
                digest = sha256_text(f"{role}:{cleaned}")
                if role == "user" and digest not in pending_hashes:
                    pending_users.append((cleaned, message_timestamp or timestamp, digest))
                    pending_hashes.add(digest)
                elif role == "assistant":
                    last_assistant = (cleaned, message_timestamp or timestamp)

            if record_type != "event_msg":
                continue
            if payload_type == "task_started":
                turn_started_at = normalized_event_timestamp(payload.get("started_at"), timestamp)
                turn_is_recent = timestamp_in_window(
                    turn_started_at,
                    message_history_since_at,
                )
                last_assistant = None
                continue
            if payload_type not in {"task_complete", "turn_aborted"}:
                continue

            completed_at = normalized_event_timestamp(payload.get("completed_at"), timestamp or turn_started_at)
            if turn_is_recent or (
                not turn_started_at
                and timestamp_in_window(
                    completed_at,
                    message_history_since_at,
                )
            ):
                for user_text, user_timestamp, _digest in pending_users:
                    guard()
                    message = emit("user", user_text, user_timestamp or turn_started_at or completed_at)
                    if message is not None:
                        projected.append(message)
                if payload_type == "task_complete":
                    final_text = str(payload.get("last_agent_message", "")).strip()
                    final_timestamp = completed_at
                    if not final_text and last_assistant is not None:
                        final_text, final_timestamp = last_assistant
                    message = emit("assistant", final_text, final_timestamp)
                    if message is not None:
                        projected.append(message)

            pending_users.clear()
            pending_hashes.clear()
            turn_started_at = ""
            turn_is_recent = False
            last_assistant = None

        for user_text, user_timestamp, _digest in pending_users:
            guard()
            if not timestamp_in_window(
                user_timestamp,
                message_history_since_at,
            ):
                continue
            message = emit("user", user_text, user_timestamp)
            if message is not None:
                projected.append(message)
        guard()
        if not has_native_boundary:
            return (), (), {}
        if collect_identities:
            if len(session_values) == 1:
                identity_refs["session"] = session_ref_id(
                    self.agent_name,
                    next(iter(session_values)),
                )
            if len(window_values) == 1:
                identity_refs["window"] = window_ref_id(
                    self.agent_name,
                    next(iter(window_values)),
                )
        deduped_observations = (
            tuple(_guarded_dedupe_observations(observations, guard))
            if collect_artifacts
            else ()
        )
        guard()
        return (
            tuple(projected),
            deduped_observations,
            identity_refs if collect_identities else {},
        )

class ClaudeHistoryResolver(JsonlAgentResolver):
    agent_name = "claude-code"
    projection_version = "claude_native_window.v3"

    def binding_evidence(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[str]:
        guard = execution_guard or noop_execution_guard
        evidence = super().binding_evidence(
            path,
            workspace,
            execution_guard=guard,
        )
        guard()
        if evidence:
            return ["claude_record_cwd", *evidence]
        encoded = claude_project_key(Path(workspace.root_path))
        if encoded and encoded.casefold() == path.parent.name.casefold():
            return ["claude_project_directory_binding"]
        return []

    def iter_messages(
        self,
        path: Path,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[TranscriptMessage]:
        guard = execution_guard or noop_execution_guard
        guard()
        projected: list[tuple[str, str, str]] = []
        pending_users: list[tuple[str, str]] = []
        last_assistant: tuple[str, str] | None = None

        def flush_turn() -> None:
            nonlocal last_assistant
            guard()
            for text, timestamp in pending_users:
                guard()
                projected.append(("user", text, timestamp))
            pending_users.clear()
            if last_assistant is not None:
                projected.append(("assistant", last_assistant[0], last_assistant[1]))
                last_assistant = None

        for record in iter_jsonl(path, execution_guard=guard):
            guard()
            record_type = str(record.get("type", "")).lower()
            timestamp = str(record.get("timestamp") or record.get("created_at") or "")
            if record_type in {"summary", "compact", "compacted"}:
                if pending_users or last_assistant is not None:
                    flush_turn()
                summary = clean_message_text(str(record.get("summary") or record.get("compact_summary") or ""))
                if summary and timestamp_in_window(timestamp, history_since_at):
                    projected.append(("summary", summary, timestamp))
                continue
            for role, text, message_timestamp in messages_from_record(record):
                guard()
                cleaned = clean_message_text(text)
                observed_at = message_timestamp or timestamp
                if (
                    not cleaned
                    or is_runtime_injected_message(role, cleaned)
                    or not timestamp_in_window(observed_at, history_since_at)
                ):
                    continue
                if role == "user":
                    if pending_users and last_assistant is not None:
                        flush_turn()
                    if not pending_users or pending_users[-1][0] != cleaned:
                        pending_users.append((cleaned, observed_at))
                elif role == "assistant":
                    last_assistant = (cleaned, observed_at)
        if pending_users or last_assistant is not None:
            flush_turn()

        cursor = 0
        last_hash = ""
        for role, text, timestamp in projected:
            guard()
            digest = sha256_text(f"{role}:{text}")
            if digest == last_hash:
                continue
            last_hash = digest
            cursor += 1
            yield TranscriptMessage(
                cursor=cursor,
                role=role,
                text=text,
                content_hash=digest,
                timestamp=timestamp,
                quoted_or_forwarded=role == "user" and is_quoted_or_forwarded_text(text),
            )


class AntigravityHistoryResolver(JsonlAgentResolver):
    agent_name = "antigravity"
    projection_version = "antigravity_native_window.v1"

    def _summary_workspace_map(
        self,
        *,
        execution_guard: Callable[[], None],
    ) -> dict[str, tuple[list[str], str]] | None:
        execution_guard()
        db_path = self.root / "conversation_summaries.db"
        if not db_path.is_file():
            return None
        mapping: dict[str, tuple[list[str], str]] = {}
        try:
            with closing(
                sqlite3.connect(f"file:{db_path}?mode=ro", uri=True, timeout=2.0)
            ) as conn:
                rows = conn.execute(
                    """
                    SELECT conversation_id, workspace_uris, title
                    FROM conversation_summaries
                    WHERE COALESCE(nesting_depth, 0) = 0
                      AND COALESCE(parent_conversation_id, '') = ''
                    """
                ).fetchall()
                for cid, raw_uris, title in rows:
                    execution_guard()
                    if not isinstance(cid, str) or not cid.strip():
                        continue
                    try:
                        uris = json.loads(raw_uris) if isinstance(raw_uris, str) and raw_uris.strip() else []
                    except ValueError:
                        uris = []
                    if isinstance(uris, list):
                        mapping[cid.strip()] = (
                            [str(u) for u in uris if isinstance(u, str) and u.strip()],
                            str(title or "").strip(),
                        )
        except sqlite3.Error:
            return None
        return mapping

    def _preferred_transcript_for_session(self, session_id: str) -> Path | None:
        if not session_id or "/" in session_id or "\\" in session_id or session_id in {".", ".."}:
            return None
        logs_dir = self.root / "brain" / session_id / ".system_generated" / "logs"
        for filename in ("transcript_full.jsonl", "transcript.jsonl"):
            candidate = logs_dir / filename
            if candidate.is_file():
                return candidate
        return None

    def candidate_files(
        self,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[Path]:
        guard = execution_guard or noop_execution_guard
        guard()
        if not self.root.exists():
            return
        workspace_root = Path(workspace.root_path).resolve()
        summary_map = self._summary_workspace_map(execution_guard=guard)
        if summary_map is not None:
            for session_id, (uris, _title) in sorted(summary_map.items()):
                guard()
                if any(paths_bind(path_from_uri(uri), workspace_root) for uri in uris):
                    candidate = self._preferred_transcript_for_session(session_id)
                    if candidate is not None:
                        yield candidate
            guard()
            return
        brain_root = self.root / "brain"
        if not brain_root.is_dir():
            return
        for session_dir in sorted(brain_root.iterdir()):
            guard()
            if not session_dir.is_dir():
                continue
            candidate = self._preferred_transcript_for_session(session_dir.name)
            if candidate is not None:
                yield candidate
        guard()

    def binding_evidence(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[str]:
        guard = execution_guard or noop_execution_guard
        guard()
        session_id = _antigravity_session_id_from_path(path)
        if not session_id:
            return []
        for record in iter_jsonl(path, limit=30, execution_guard=guard):
            guard()
            if record.get("type") == "USER_INPUT":
                text = str(record.get("content") or "")
                if antigravity_visible_prompt(text).lstrip().startswith(INTERNAL_LLM_PROMPT_MARKER):
                    return []
                break
        workspace_root = Path(workspace.root_path).resolve()
        summary_map = self._summary_workspace_map(execution_guard=guard)
        if summary_map is not None:
            entry = summary_map.get(session_id)
            if entry is not None:
                uris, _title = entry
                if any(paths_bind(path_from_uri(uri), workspace_root) for uri in uris):
                    return ["antigravity_summary_workspace_uri"]
            return []
        evidence = super().binding_evidence(path, workspace, execution_guard=guard)
        if evidence:
            return ["antigravity_transcript_cwd", *evidence]
        for record in iter_jsonl(path, limit=80, execution_guard=guard):
            guard()
            for obs in record_artifact_observations(record, self.agent_name):
                raw_fp = str(obs.get("file_path") or "").strip()
                if raw_fp and paths_bind(Path(raw_fp), workspace_root):
                    return ["antigravity_transcript_workspace_path"]
        return []

    def iter_messages(
        self,
        path: Path,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[TranscriptMessage]:
        guard = execution_guard or noop_execution_guard
        guard()
        projected: list[tuple[str, str, str]] = []
        pending_users: list[tuple[str, str]] = []
        last_assistant: tuple[str, str] | None = None

        def flush_turn() -> None:
            nonlocal last_assistant
            guard()
            for text, timestamp in pending_users:
                guard()
                projected.append(("user", text, timestamp))
            pending_users.clear()
            if last_assistant is not None:
                projected.append(("assistant", last_assistant[0], last_assistant[1]))
                last_assistant = None

        for record in iter_jsonl(path, execution_guard=guard):
            guard()
            record_type = str(record.get("type", ""))
            source = str(record.get("source", ""))
            timestamp = str(record.get("created_at") or record.get("timestamp") or "")
            if record_type == "USER_INPUT" and source == "USER_EXPLICIT":
                raw_text = str(record.get("content") or "")
                if raw_text.lstrip().startswith("<CONTEXT_SUMMARY>") and "</CONTEXT_SUMMARY>" in raw_text:
                    if pending_users or last_assistant is not None:
                        flush_turn()
                    summary_body = raw_text.split("<CONTEXT_SUMMARY>", 1)[1].split("</CONTEXT_SUMMARY>", 1)[0]
                    cleaned_summary = clean_message_text(summary_body)
                    if cleaned_summary and timestamp_in_window(timestamp, history_since_at):
                        projected.append(("summary", cleaned_summary, timestamp))
                    continue
                cleaned = clean_message_text(antigravity_visible_prompt(raw_text))
                if (
                    not cleaned
                    or is_runtime_injected_message("user", cleaned)
                    or not timestamp_in_window(timestamp, history_since_at)
                ):
                    continue
                if pending_users and last_assistant is not None:
                    flush_turn()
                if not pending_users or pending_users[-1][0] != cleaned:
                    pending_users.append((cleaned, timestamp))
            elif record_type == "PLANNER_RESPONSE" and source == "MODEL":
                if record.get("tool_calls") or record.get("status", "DONE") != "DONE":
                    continue
                cleaned = clean_message_text(str(record.get("content") or ""))
                if (
                    not cleaned
                    or is_runtime_injected_message("assistant", cleaned)
                    or not timestamp_in_window(timestamp, history_since_at)
                ):
                    continue
                last_assistant = (cleaned, timestamp)

        if pending_users or last_assistant is not None:
            flush_turn()

        cursor = 0
        last_hash = ""
        for role, text, timestamp in projected:
            guard()
            digest = sha256_text(f"{role}:{text}")
            if digest == last_hash:
                continue
            last_hash = digest
            cursor += 1
            yield TranscriptMessage(
                cursor=cursor,
                role=role,
                text=text,
                content_hash=digest,
                timestamp=timestamp,
                quoted_or_forwarded=role == "user" and is_quoted_or_forwarded_text(text),
            )


class CursorHistoryResolver(JsonlAgentResolver):
    agent_name = "cursor"

    def candidate_files(
        self,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> Iterable[Path]:
        guard = execution_guard or noop_execution_guard
        guard()
        if not self.root.exists():
            return
        for storage in self.root.iterdir():
            guard()
            if not storage.is_dir() or not cursor_storage_binds(storage, Path(workspace.root_path)):
                continue
            for path in storage.rglob("*.jsonl"):
                guard()
                yield path
        guard()

    def binding_evidence(
        self,
        path: Path,
        workspace: WorkspaceRecord,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[str]:
        guard = execution_guard or noop_execution_guard
        for parent in [path.parent, *path.parents]:
            guard()
            if parent == self.root.parent:
                break
            if cursor_storage_binds(parent, Path(workspace.root_path)):
                return ["cursor_workspace_storage_binding"]
        return []

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
        source_after: str = "",
        source_limit: int = 0,
    ) -> tuple[list[TranscriptSource], ResolverCoverage]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        sources, coverage = super().inventory(
            workspace,
            history_since_at=history_since_at,
            execution_guard=guard,
            source_after=source_after,
            source_limit=source_limit,
        )
        guard()
        if sources or coverage.status == "unavailable":
            fence.force()
            return sources, coverage
        bound_storages: list[Path] = []
        if self.root.exists():
            for item in self.root.iterdir():
                guard()
                if item.is_dir() and cursor_storage_binds(item, Path(workspace.root_path)):
                    bound_storages.append(item)
        has_db = False
        for item in bound_storages:
            guard()
            if (item / "state.vscdb").exists():
                has_db = True
                break
        if has_db:
            coverage.status = "unavailable"
            coverage.unavailable_reason = "cursor_workspace_bound_but_chat_storage_not_safely_decodable"
            coverage.details["workspace_binding_found"] = True
            coverage.details["state_database_detected"] = True
        fence.force()
        return sources, coverage


def first_hook_retained_cursor(
    path: Path,
    *,
    execution_guard: Callable[[], None],
) -> int:
    execution_guard()
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            execution_guard()
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(item, dict):
                continue
            cursor = int(item.get("cursor", 0) or 0)
            if cursor > 0:
                return cursor
    execution_guard()
    return 0


class HookInboxResolver:
    agent_name = "hook-inbox"
    projection_version = "hook_inbox.v2"

    def __init__(self, root: Path, index_path: Path):
        self.root = root
        self.index_path = index_path

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> tuple[list[TranscriptSource], ResolverCoverage]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        del history_since_at
        if not self.index_path.exists():
            return [], ResolverCoverage(
                self.agent_name,
                "complete",
                source_count=0,
                unavailable_reason="no_hook_inbox",
                details={"projection_version": self.projection_version},
            )
        try:
            guard()
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
            guard()
        except (OSError, json.JSONDecodeError):
            return [], ResolverCoverage(
                self.agent_name,
                "partial",
                source_count=0,
                unavailable_reason="hook_inbox_index_unreadable",
                details={"projection_version": self.projection_version},
            )
        if data.get("schema_version") != INBOX_SCHEMA_VERSION:
            return [], ResolverCoverage(
                self.agent_name,
                "unavailable",
                source_count=0,
                unavailable_reason="hook_inbox_schema_reset_required",
                details={"projection_version": self.projection_version},
            )
        sources: list[TranscriptSource] = []
        missing_files = 0
        for inbox_ref_id, item in data.get("windows", {}).items():
            guard()
            if str(item.get("workspace_id", "")) != workspace.workspace_id:
                continue
            path = self.root / f"{inbox_ref_id}.jsonl"
            high_watermark = int(item.get("high_watermark", 0) or 0)
            if high_watermark <= 0:
                continue
            retained_from_cursor = int(
                item.get("retained_from_cursor", 1) or 1
            )
            pruned_through_cursor = int(
                item.get("pruned_through_cursor", 0) or 0
            )
            compaction_generation = int(
                item.get("retention_compaction_generation", 0) or 0
            )
            access_status = "readable"
            unavailable_reason = ""
            source_stat = None
            try:
                source_stat = path.stat()
                if not stat_module.S_ISREG(source_stat.st_mode):
                    access_status = "missing"
                    unavailable_reason = "hook_inbox_body_missing"
                else:
                    actual_retained_from = first_hook_retained_cursor(
                        path,
                        execution_guard=guard,
                    )
                    retained_record_count = int(
                        item.get("retained_record_count", 0) or 0
                    )
                    if retained_record_count > 0 and actual_retained_from <= 0:
                        access_status = "missing"
                        unavailable_reason = "hook_inbox_body_missing"
                    elif actual_retained_from > 0:
                        retained_from_cursor = max(
                            retained_from_cursor,
                            actual_retained_from,
                        )
                        pruned_through_cursor = max(
                            pruned_through_cursor,
                            actual_retained_from - 1,
                        )
            except FileNotFoundError:
                access_status = "missing"
                unavailable_reason = "hook_inbox_file_missing"
            except PermissionError:
                access_status = "permission_lost"
                unavailable_reason = "hook_inbox_permission_lost"
            if access_status != "readable":
                missing_files += 1
            size_bytes = int(source_stat.st_size) if source_stat is not None else 0
            modified_at_ns = (
                int(source_stat.st_mtime_ns) if source_stat is not None else 0
            )
            sources.append(
                # A Hook source may be correlated only through opaque refs
                # attested by the agent hook or a validated native transcript
                # locator.  Raw text and content hashes are never correlation
                # inputs.
                TranscriptSource(
                    source_id=self.source_id(str(inbox_ref_id)),
                    agent_name=self.agent_name,
                    locator=str(path.resolve()),
                    workspace_id=workspace.workspace_id,
                    end_cursor=high_watermark,
                    binding_evidence=[
                        "hook_workspace_enabled_binding",
                        "hook_window_opaque_ref",
                    ],
                    modified_at_ns=modified_at_ns,
                    size_bytes=size_bytes,
                    access_status=access_status,
                    unavailable_reason=unavailable_reason,
                    metadata={
                        "format": "jsonl",
                        "current_os_user_only": True,
                        "projection_version": self.projection_version,
                        "source_kind": "hook_inbox",
                        "cursor_semantics": "monotonic_retained_prefix",
                        "initial_phase": "incremental",
                        "inbox_ref_id": str(inbox_ref_id),
                        "original_agent_name": str(item.get("agent_name", "unknown")),
                        "window_id_hash": str(item.get("window_id_hash", "")),
                        "session_id_hash": str(item.get("session_id_hash", "")),
                        "session_identity_reliable": bool(
                            item.get("session_identity_reliable", False)
                        ),
                        "window_identity_reliable": bool(
                            item.get("window_identity_reliable", False)
                        ),
                        "native_transcript_ref_id": str(
                            item.get("native_transcript_ref_id", "")
                        ),
                        "logical_conversation_identity_refs": (
                            hook_conversation_identity_refs(item)
                        ),
                        "evidence_window_start": str(item.get("first_observed_at", "")),
                        "evidence_window_end": str(item.get("last_observed_at", "")),
                        "retention_days": int(item.get("retention_days", 14) or 14),
                        "retained_from_cursor": retained_from_cursor,
                        "pruned_through_cursor": pruned_through_cursor,
                        "retention_compaction_generation": compaction_generation,
                        "source_unavailable_reason": unavailable_reason,
                        "source_revision_proof": (
                            sha256_text(
                                f"{high_watermark}:{size_bytes}:"
                                f"{retained_from_cursor}:"
                                f"{compaction_generation}"
                            )
                            if access_status == "readable"
                            else ""
                        ),
                    },
                )
            )
            guard()
        fence.force()
        status = "partial" if missing_files else "complete"
        return sources, ResolverCoverage(
            self.agent_name,
            status,
            source_count=len(sources),
            unavailable_reason="hook_inbox_files_missing" if missing_files else "",
            details={
                "projection_version": self.projection_version,
                "missing_files": missing_files,
                "raw_text_stored_only_in_local_queue": True,
            },
        )

    def read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        max_messages: int = 80,
        max_chars: int = 64000,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> TranscriptChunk:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        inbox_ref_id = str(source.metadata.get("inbox_ref_id", ""))
        expected_path = (self.root / f"{inbox_ref_id}.jsonl").resolve()
        path = Path(source.locator).resolve()
        if not inbox_ref_id or path != expected_path or source.source_id != self.source_id(inbox_ref_id):
            raise PermissionError("hook_inbox_source_identity_mismatch")
        messages: list[TranscriptMessage] = []
        char_count = 0
        truncated = False
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                guard()
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                cursor = int(item.get("cursor", 0) or 0)
                if cursor <= cursor_from:
                    continue
                if cursor > cursor_to:
                    break
                text = clean_message_text(str(item.get("text", "")))
                role = str(item.get("role", ""))
                if role not in {"user", "assistant", "summary"} or not text:
                    continue
                if len(messages) >= max_messages or char_count + len(text) > max_chars:
                    truncated = True
                    break
                messages.append(
                    TranscriptMessage(
                        cursor=cursor,
                        role=role,
                        text=text,
                        content_hash=str(item.get("content_hash") or sha256_text(f"{role}:{text}")),
                        timestamp=str(item.get("observed_at", "")),
                        actor_user_id=str(item.get("actor_user_id", "")),
                        authenticated_endpoint_id=str(item.get("authenticated_endpoint_id", "")),
                        attribution_status=str(item.get("attribution_status", "")),
                        quoted_or_forwarded=bool(item.get("quoted_or_forwarded", False)),
                        captured_at_epoch=int(item.get("captured_at_epoch", 0) or 0),
                    )
                )
                char_count += len(text)
        guard()
        actual_to = messages[-1].cursor if messages else cursor_from
        retained_from_cursor = int(source.metadata.get("retained_from_cursor", 1) or 1)
        content_hashes: list[str] = []
        message_roles: set[str] = set()
        evidence_window_start = ""
        evidence_window_end = ""
        for item in messages:
            guard()
            content_hashes.append(item.content_hash)
            message_roles.add(item.role)
            if item.timestamp:
                evidence_window_start = min(
                    evidence_window_start or item.timestamp,
                    item.timestamp,
                )
                evidence_window_end = max(evidence_window_end, item.timestamp)
        guard()
        content_hash = sha256_text("\n".join(content_hashes))
        guard()
        fence.force()
        return TranscriptChunk(
            source=source,
            cursor_from=cursor_from,
            cursor_to=actual_to,
            messages=messages,
            content_hash=content_hash,
            truncated=truncated or actual_to < cursor_to,
            coverage={
                "requested_cursor_to": cursor_to,
                "message_count": len(messages),
                "message_roles": sorted(message_roles),
                "projection_version": self.projection_version,
                "source_kind": "hook_inbox",
                "history_since_at": "",
                "evidence_window_start": evidence_window_start,
                "evidence_window_end": evidence_window_end,
                "raw_transcript_persisted_locally_until_retention": True,
                "raw_transcript_published_centrally": False,
                "reasoning_content_excluded": True,
                "tool_execution_content_excluded": True,
                "retained_from_cursor": retained_from_cursor,
                "pruned_through_cursor": int(source.metadata.get("pruned_through_cursor", 0) or 0),
                "retention_gap_before_requested_range": cursor_from + 1 < retained_from_cursor,
            },
        )

    def source_id(self, inbox_ref_id: str) -> str:
        return stable_id("history", f"{self.agent_name}:{self.projection_version}:{inbox_ref_id}")


class AgentHistoryResolverRegistry:
    def __init__(
        self,
        codex_root: Path | None = None,
        claude_root: Path | None = None,
        cursor_root: Path | None = None,
        antigravity_root: Path | None = None,
        resolvers: list[AgentHistoryResolver] | None = None,
    ):
        if resolvers is not None:
            self.resolvers = resolvers
        else:
            self.resolvers = [
                CodexHistoryResolver(codex_root or env_path("SHARED_CONTEXT_CODEX_SESSIONS_ROOT", Path.home() / ".codex" / "sessions")),
                ClaudeHistoryResolver(claude_root or env_path("SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT", Path.home() / ".claude" / "projects")),
                CursorHistoryResolver(cursor_root or env_path("SHARED_CONTEXT_CURSOR_WORKSPACE_STORAGE_ROOT", default_cursor_root())),
                AntigravityHistoryResolver(antigravity_root or env_path("SHARED_CONTEXT_ANTIGRAVITY_DATA_ROOT", Path.home() / ".gemini" / "antigravity")),
            ]
        self._by_name = {resolver.agent_name: resolver for resolver in self.resolvers}
        if len(self._by_name) != len(self.resolvers):
            raise ValueError("history_resolver_agent_name_duplicate")
        # A workspace event is dispatched to multiple independent Routes.  Its
        # native-history inventory is route-neutral and may be several
        # gigabytes, so consumers of the same exact adoption boundary share
        # one immutable in-process snapshot.  Each caller receives a deep copy
        # because logical clusters and Artifact candidate refs are
        # Route-specific mutations applied later by ConversationRuntime.
        self._inventory_cache_lock = threading.RLock()
        self._inventory_cache: OrderedDict[
            tuple[Any, ...], tuple[float, SourceInventory]
        ] = OrderedDict()

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
        source_after: str = "",
        source_limit: int = 0,
    ) -> SourceInventory:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        cache_key = self._shared_inventory_cache_key(
            workspace,
            history_since_at=history_since_at,
            source_after=source_after,
            source_limit=source_limit,
        )
        cached = self._load_shared_inventory(cache_key)
        if cached is not None:
            cached = self._validate_cached_inventory(
                cached,
                workspace,
                history_since_at=history_since_at,
                execution_guard=fence,
            )
            for item in cached.coverage:
                if item.agent_name == "agent-history-page":
                    item.details["shared_inventory_reused"] = True
                    item.details["shared_inventory_scope"] = (
                        "workspace_event_boundary"
                    )
            fence.force()
            return cached
        sources: list[TranscriptSource] = []
        coverage: list[ResolverCoverage] = []
        bounded_limit = max(0, int(source_limit))
        clean_after = str(source_after or "")
        start_index = 0
        if clean_after:
            if "|" not in clean_after:
                raise ValueError("history_discovery_cursor_invalid")
            cursor_agent = clean_after.split("|", 1)[0]
            resolver_names = [resolver.agent_name for resolver in self.resolvers]
            if cursor_agent not in resolver_names:
                raise ValueError("history_discovery_cursor_resolver_unknown")
            start_index = resolver_names.index(cursor_agent)

        remaining = bounded_limit
        candidate_scanned = 0
        next_cursor = ""
        exhausted = True
        visited_resolvers = 0
        for resolver_index, resolver in enumerate(self.resolvers):
            guard()
            if resolver_index < start_index:
                continue
            if bounded_limit and remaining <= 0:
                next_cursor = f"{resolver.agent_name}|"
                exhausted = False
                break
            resolver_after = (
                clean_after
                if clean_after and resolver_index == start_index
                else ""
            )
            resolver_limit = remaining if bounded_limit else 0
            resolved, resolved_coverage = resolver.inventory(
                workspace,
                history_since_at=history_since_at,
                execution_guard=guard,
                source_after=resolver_after,
                source_limit=resolver_limit,
            )
            fence.force()
            visited_resolvers += 1
            for source in resolved:
                guard()
                sources.append(source)
            coverage.append(resolved_coverage)
            details = dict(resolved_coverage.details)
            scanned = int(details.get("candidate_scanned", len(resolved)) or 0)
            resolver_exhausted = bool(
                details.get("candidate_scan_exhausted", True)
            )
            resolver_cursor = str(details.get("candidate_scan_cursor", "") or "")
            if scanned < 0 or (
                bounded_limit and scanned > resolver_limit
            ):
                raise ValueError("history_resolver_candidate_count_invalid")
            if not resolver_exhausted and (scanned <= 0 or not resolver_cursor):
                raise ValueError("history_resolver_pagination_cursor_required")
            candidate_scanned += scanned
            if bounded_limit:
                remaining -= scanned
            if not resolver_exhausted:
                next_cursor = resolver_cursor
                exhausted = False
                break
        unique: dict[str, TranscriptSource] = {}
        for source in sources:
            guard()
            unique[source.source_id] = source
        fence.force()
        ordered = sorted(
            unique.values(),
            key=lambda item: _guarded_source_sort_key(item, guard),
        )
        fence.force()
        digest_rows: list[str] = []
        for item in ordered:
            guard()
            digest_rows.append(
                f"{item.source_id}:{item.end_cursor}:"
                f"{item.metadata.get('source_revision_proof', '')}:{item.size_bytes}"
            )
        fence.force()
        inventory_hash = sha256_text("\n".join(digest_rows))
        coverage.append(
            ResolverCoverage(
                "agent-history-page",
                "complete" if exhausted else "partial",
                source_count=len(ordered),
                unavailable_reason=(
                    "" if exhausted else "bounded_history_discovery_pending"
                ),
                details={
                    "inventory_mode": "bounded_history_discovery",
                    "candidate_limit": bounded_limit,
                    "candidate_scanned": candidate_scanned,
                    "visited_resolvers": visited_resolvers,
                    "next_cursor": next_cursor,
                    "exhausted": exhausted,
                    "shared_inventory_reused": False,
                    "shared_inventory_scope": (
                        "workspace_event_boundary"
                    ),
                },
            )
        )
        fence.force()
        result = SourceInventory(ordered, coverage, inventory_hash)
        self._store_shared_inventory(cache_key, result)
        return deepcopy(result)

    def _shared_inventory_cache_key(
        self,
        workspace: WorkspaceRecord,
        *,
        history_since_at: str,
        source_after: str,
        source_limit: int,
    ) -> tuple[Any, ...]:
        resolver_signature = tuple(
            (
                resolver.agent_name,
                str(getattr(resolver, "projection_version", "")),
                str(getattr(resolver, "root", "")),
            )
            for resolver in self.resolvers
        )
        return (
            workspace.workspace_id,
            workspace.root_path,
            workspace.updated_at,
            str(history_since_at or ""),
            str(source_after or ""),
            max(0, int(source_limit)),
            resolver_signature,
        )

    def _load_shared_inventory(
        self,
        cache_key: tuple[Any, ...],
    ) -> SourceInventory | None:
        now_value = time.monotonic()
        with self._inventory_cache_lock:
            expired = [
                key
                for key, (expires_at, _value) in self._inventory_cache.items()
                if expires_at <= now_value
            ]
            for key in expired:
                self._inventory_cache.pop(key, None)
            entry = self._inventory_cache.get(cache_key)
            if entry is None:
                return None
            self._inventory_cache.move_to_end(cache_key)
            return deepcopy(entry[1])

    def _store_shared_inventory(
        self,
        cache_key: tuple[Any, ...],
        inventory: SourceInventory,
    ) -> None:
        with self._inventory_cache_lock:
            self._inventory_cache[cache_key] = (
                time.monotonic() + SHARED_HISTORY_INVENTORY_TTL_SECONDS,
                deepcopy(inventory),
            )
            self._inventory_cache.move_to_end(cache_key)
            while (
                len(self._inventory_cache)
                > SHARED_HISTORY_INVENTORY_MAX_ENTRIES
            ):
                self._inventory_cache.popitem(last=False)

    def _validate_cached_inventory(
        self,
        inventory: SourceInventory,
        workspace: WorkspaceRecord,
        *,
        history_since_at: str,
        execution_guard: Callable[[], None],
    ) -> SourceInventory:
        """Revalidate only files that changed since the shared page was built.

        Design and User Routes intentionally share the expensive history page,
        but the currently open Agent transcript can keep growing between those
        consumers.  An unchanged source remains a cheap stat check.  A changed
        source is refreshed once; if it changes again while being inspected we
        retain only its opaque locator binding and defer content governance to
        the next reconcile.
        """

        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        validated: list[TranscriptSource] = []
        changed = 0
        refreshed = 0
        deferred = 0
        missing = 0
        permission_lost = 0
        for source in inventory.sources:
            guard()
            resolver = self._by_name.get(source.agent_name)
            if resolver is None:
                raise ValueError("history_resolver_unavailable")
            path = Path(source.locator)
            try:
                stat = path.stat()
                source_changed = bool(
                    int(stat.st_mtime_ns) != int(source.modified_at_ns)
                    or int(stat.st_size) != int(source.size_bytes)
                )
                if not source_changed:
                    validated.append(source)
                    continue
                changed += 1
                current = resolver.refresh_source(
                    source,
                    workspace,
                    history_since_at=history_since_at,
                    execution_guard=guard,
                )
            except FileNotFoundError:
                missing += 1
                current = unavailable_bound_source(
                    source,
                    "missing",
                    "cached_history_source_missing",
                )
            except PermissionError:
                permission_lost += 1
                current = unavailable_bound_source(
                    source,
                    "permission_lost",
                    "cached_history_source_permission_lost",
                )
            except (OSError, UnicodeError, json.JSONDecodeError) as exc:
                deferred += 1
                current = deferred_history_source(source, exc)
            if current is None:
                deferred += 1
                current = deferred_history_source(
                    source,
                    OSError("history_source_refresh_deferred"),
                )
            elif current.access_status == "readable" and not bool(
                current.metadata.get("source_snapshot_deferred", False)
            ):
                refreshed += 1
            validated.append(current)

        fence.force()
        ordered = sorted(
            validated,
            key=lambda item: _guarded_source_sort_key(item, guard),
        )
        digest_rows: list[str] = []
        for item in ordered:
            guard()
            digest_rows.append(
                f"{item.source_id}:{item.end_cursor}:"
                f"{item.metadata.get('source_revision_proof', '')}:{item.size_bytes}:"
                f"{bool(item.metadata.get('source_snapshot_deferred', False))}"
            )
        coverage = list(inventory.coverage)
        coverage.append(
            ResolverCoverage(
                "agent-history-cache-validation",
                "partial" if deferred or missing or permission_lost else "complete",
                source_count=len(ordered),
                unavailable_reason=(
                    "changed_history_source_deferred"
                    if deferred
                    else (
                        "cached_history_source_unavailable"
                        if missing or permission_lost
                        else ""
                    )
                ),
                details={
                    "inventory_mode": "shared_page_source_validation",
                    "checked_sources": len(inventory.sources),
                    "changed_sources": changed,
                    "refreshed_sources": refreshed,
                    "deferred_sources": deferred,
                    "missing_sources": missing,
                    "permission_lost_sources": permission_lost,
                },
            )
        )
        fence.force()
        return SourceInventory(
            ordered,
            coverage,
            sha256_text("\n".join(digest_rows)),
        )

    def refresh_sources(
        self,
        sources: list[TranscriptSource],
        workspace: WorkspaceRecord,
        history_since_at: str = "",
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> SourceInventory:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        refreshed: list[TranscriptSource] = []
        counts: dict[str, dict[str, int]] = {
            resolver.agent_name: {"requested": 0, "refreshed": 0, "unavailable": 0}
            for resolver in self.resolvers
        }
        for source in sources:
            guard()
            resolver = self._by_name.get(source.agent_name)
            if resolver is None:
                raise ValueError("bound_history_resolver_not_registered")
            stats = counts.setdefault(
                source.agent_name,
                {"requested": 0, "refreshed": 0, "unavailable": 0},
            )
            stats["requested"] += 1
            try:
                current = resolver.refresh_source(
                    source,
                    workspace,
                    history_since_at=history_since_at,
                    execution_guard=guard,
                )
            except FileNotFoundError:
                current = unavailable_bound_source(
                    source,
                    "missing",
                    "bound_history_source_missing",
                )
            except PermissionError:
                current = unavailable_bound_source(
                    source,
                    "permission_lost",
                    "bound_history_source_permission_lost",
                )
            except (OSError, UnicodeError, json.JSONDecodeError):
                status = bound_source_locator_status(source)
                current = (
                    unavailable_bound_source(
                        source,
                        status,
                        f"bound_history_source_{status}",
                    )
                    if status
                    else None
                )
            if current is None:
                status = bound_source_locator_status(source)
                if status:
                    current = unavailable_bound_source(
                        source,
                        status,
                        f"bound_history_source_{status}",
                    )
            if current is None:
                stats["unavailable"] += 1
                continue
            refreshed.append(current)
            if current.access_status == "readable":
                stats["refreshed"] += 1
            else:
                stats["unavailable"] += 1
        fence.force()
        ordered = sorted(
            refreshed,
            key=lambda item: _guarded_source_sort_key(item, guard),
        )
        digest_rows: list[str] = []
        for item in ordered:
            guard()
            digest_rows.append(
                f"{item.source_id}:{item.end_cursor}:{item.metadata.get('source_revision_proof', '')}"
            )
        coverage: list[ResolverCoverage] = []
        for agent_name, stats in sorted(counts.items()):
            guard()
            unavailable = int(stats["unavailable"])
            coverage.append(
                ResolverCoverage(
                    agent_name,
                    "partial" if unavailable else "complete",
                    source_count=int(stats["refreshed"]),
                    unavailable_reason=(
                        "bound_history_source_unavailable" if unavailable else ""
                    ),
                    details={
                        **stats,
                        "inventory_mode": "bound_source_refresh",
                    },
                )
            )
        fence.force()
        return SourceInventory(
            ordered,
            coverage,
            sha256_text("\n".join(digest_rows)),
        )

    def read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        max_messages: int = 40,
        max_chars: int = 24000,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> TranscriptChunk:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        resolver = self._by_name.get(source.agent_name)
        if resolver is None:
            raise RuntimeError("history_resolver_unavailable")
        chunk = resolver.read_chunk(
            source,
            cursor_from,
            cursor_to,
            max_messages,
            max_chars,
            execution_guard=guard,
        )
        fence.force()
        return chunk

    def read_sampled_ranges(
        self,
        source: TranscriptSource,
        ranges: list[TranscriptRangeRequest],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[TranscriptChunk]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        resolver = self._by_name.get(source.agent_name)
        if resolver is None:
            raise RuntimeError("history_resolver_unavailable")
        chunks = resolver.read_sampled_ranges(
            source,
            ranges,
            execution_guard=guard,
        )
        fence.force()
        if len(chunks) != len(ranges):
            raise RuntimeError("history_sampled_range_result_count_mismatch")
        return chunks


def iter_jsonl(
    path: Path,
    limit: int = 0,
    *,
    execution_guard: Callable[[], None] | None = None,
) -> Iterable[dict[str, Any]]:
    guard = execution_guard or noop_execution_guard
    guard()
    with path.open("rb") as handle:
        yielded = 0
        for line in handle:
            guard()
            if not line.strip():
                continue
            try:
                item = orjson.loads(line)
            except orjson.JSONDecodeError:
                continue
            if isinstance(item, dict):
                yield item
                yielded += 1
                if limit and yielded >= limit:
                    break
    guard()


def _antigravity_session_id_from_path(path: Path) -> str:
    try:
        parts = path.parts
        if (
            len(parts) >= 5
            and parts[-1] in {"transcript.jsonl", "transcript_full.jsonl"}
            and parts[-2] == "logs"
            and parts[-3] == ".system_generated"
            and parts[-5] == "brain"
        ):
            sid = str(parts[-4]).strip()
            if sid and sid not in {".", ".."}:
                return sid
    except (IndexError, AttributeError):
        pass
    return ""


def native_conversation_identity_refs(
    path: Path,
    agent_name: str,
    *,
    execution_guard: Callable[[], None] | None = None,
) -> dict[str, str]:
    """Extract closed opaque identities that can be verified across surfaces.

    The transcript path is already inside the resolver's trusted root.  Native
    session/window ids are accepted only when the file presents one consistent
    value; ambiguous files fail closed to the transcript-only identity.
    """

    guard = execution_guard or noop_execution_guard
    guard()
    refs = {
        "native_transcript": native_transcript_ref_id(agent_name, path),
    }
    session_values: set[str] = set()
    window_values: set[str] = set()
    normalized_agent = str(agent_name).strip().lower()
    if normalized_agent == "antigravity":
        agy_sid = _antigravity_session_id_from_path(path)
        if agy_sid:
            refs["session"] = session_ref_id(agent_name, agy_sid)
            refs["window"] = window_ref_id(agent_name, agy_sid)
        return refs
    for record in iter_jsonl(path, limit=100, execution_guard=guard):
        guard()
        record_type = str(record.get("type", "")).lower()
        containers: list[dict[str, Any]] = [record]
        if normalized_agent == "codex" and record_type == "session_meta":
            payload = (
                record.get("payload")
                if isinstance(record.get("payload"), dict)
                else {}
            )
            containers.insert(0, payload)
        for container in containers:
            guard()
            session_value = first_identity_scalar(
                container,
                (
                    "session_id",
                    "sessionId",
                    "conversation_id",
                    "conversationId",
                    *(('id',) if record_type == "session_meta" else ()),
                ),
            )
            if session_value:
                session_values.add(session_value)
            window_value = first_identity_scalar(
                container,
                ("window_id", "windowId", "conversation_id", "conversationId"),
            )
            if window_value:
                window_values.add(window_value)
        if len(session_values) > 1 and len(window_values) > 1:
            break
    guard()
    if len(session_values) == 1:
        refs["session"] = session_ref_id(
            agent_name,
            next(iter(session_values)),
        )
    if len(window_values) == 1:
        refs["window"] = window_ref_id(
            agent_name,
            next(iter(window_values)),
        )
    return refs


def hook_conversation_identity_refs(item: dict[str, Any]) -> dict[str, str]:
    """Return only hook identities whose provenance is explicitly reliable."""

    refs: dict[str, str] = {}
    transcript_ref = str(item.get("native_transcript_ref_id", ""))
    if transcript_ref.startswith("transcript_"):
        refs["native_transcript"] = transcript_ref
    session_ref = str(item.get("session_id_hash", ""))
    if bool(item.get("session_identity_reliable", False)) and session_ref.startswith(
        "session_"
    ):
        refs["session"] = session_ref
    window_ref = str(item.get("window_id_hash", ""))
    if bool(item.get("window_identity_reliable", False)) and window_ref.startswith(
        "window_"
    ):
        refs["window"] = window_ref
    return refs


def first_identity_scalar(
    value: dict[str, Any],
    keys: tuple[str, ...],
) -> str:
    for key in keys:
        candidate = value.get(key)
        if isinstance(candidate, (str, int)) and str(candidate).strip():
            return str(candidate)
    return ""


def _guarded_source_sort_key(
    source: TranscriptSource,
    execution_guard: Callable[[], None],
) -> tuple[int, str, str]:
    execution_guard()
    return (-int(source.modified_at_ns or 0), source.agent_name, source.source_id)


def _guarded_transcript_artifact_observations(
    path: Path,
    agent_name: str,
    *,
    history_since_at: str,
    workspace_root: Path,
    execution_guard: Callable[[], None],
    limit: int = 1000,
) -> list[dict[str, Any]]:
    observations: list[dict[str, Any]] = []
    try:
        for record in iter_jsonl(path, execution_guard=execution_guard):
            execution_guard()
            timestamp = str(record.get("timestamp") or record.get("created_at") or "")
            if history_since_at and not timestamp_in_window(timestamp, history_since_at):
                continue
            for observation in record_artifact_observations(
                record,
                agent_name,
                timestamp,
            ):
                execution_guard()
                normalized = normalize_observation_path(observation, workspace_root)
                if normalized:
                    observations.append(normalized)
                if len(observations) >= max(1, int(limit)):
                    return _guarded_dedupe_observations(
                        observations,
                        execution_guard,
                    )
    except OSError:
        return []
    execution_guard()
    return _guarded_dedupe_observations(observations, execution_guard)


def _guarded_dedupe_observations(
    values: list[dict[str, Any]],
    execution_guard: Callable[[], None],
) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    seen: set[tuple[str, str, str]] = set()
    for item in values:
        execution_guard()
        path = str(item.get("relative_path") or item.get("file_path") or "").casefold()
        key = (path, str(item.get("change_kind", "")), str(item.get("observed_at", "")))
        if not path or key in seen:
            continue
        seen.add(key)
        result.append(item)
    execution_guard()
    return result


def messages_from_record(record: dict[str, Any]) -> list[tuple[str, str, str]]:
    timestamp = str(record.get("timestamp") or record.get("created_at") or "")
    record_type = str(record.get("type", "")).lower()
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    message = record.get("message") if isinstance(record.get("message"), dict) else {}

    if record_type == "event_msg":
        event_type = str(payload.get("type", "")).lower()
        if event_type == "user_message":
            return [("user", str(payload.get("message", "")), timestamp)]
        if event_type == "agent_message":
            return [("assistant", str(payload.get("message", "")), timestamp)]
        return []
    if record_type == "response_item":
        payload_type = str(payload.get("type", "")).lower()
        if payload_type != "message":
            return []
        role = normalize_role(payload.get("role"))
        text = extract_safe_content(payload.get("content"))
        return [(role, text, timestamp)] if role and text else []
    if record_type in {"user", "assistant"} and message:
        role = normalize_role(message.get("role") or record_type)
        text = extract_safe_content(message.get("content"))
        return [(role, text, timestamp)] if role and text else []
    role = normalize_role(record.get("role"))
    text = extract_safe_content(record.get("content"))
    return [(role, text, timestamp)] if role and text else []


def extract_safe_content(value: Any) -> str:
    if isinstance(value, str):
        return value
    if not isinstance(value, list):
        return ""
    result: list[str] = []
    for item in value:
        if isinstance(item, str):
            result.append(item)
        elif isinstance(item, dict) and str(item.get("type", "")).lower() in {"text", "input_text", "output_text"}:
            text = item.get("text")
            if isinstance(text, str):
                result.append(text)
    return "\n".join(result)


def normalize_role(value: Any) -> str:
    role = str(value or "").lower()
    if role in {"user", "human"}:
        return "user"
    if role in {"assistant", "agent"}:
        return "assistant"
    return ""


def clean_message_text(value: str) -> str:
    text = value.replace("\x00", "").strip()
    return text[:12000]


def is_runtime_injected_message(role: str, text: str) -> bool:
    if role != "user":
        return False
    cleaned = str(text or "").strip()
    if cleaned.startswith(INTERNAL_LLM_PROMPT_MARKER):
        return True
    lowered = cleaned.casefold()
    if lowered.startswith("# agents.md instructions for ") and "<instructions>" in lowered:
        return True
    paired_tags = (
        ("<environment_context>", "</environment_context>"),
        ("<turn_aborted>", "</turn_aborted>"),
        ("<system-reminder>", "</system-reminder>"),
    )
    return any(lowered.startswith(start) and lowered.endswith(end) for start, end in paired_tags)


def timestamp_in_window(timestamp: str, history_since_at: str) -> bool:
    if not history_since_at:
        return True
    observed = parse_timestamp(timestamp)
    boundary = parse_timestamp(history_since_at)
    if observed is None or boundary is None:
        return False
    if observed.tzinfo is None:
        observed = observed.replace(tzinfo=timezone.utc)
    if boundary.tzinfo is None:
        boundary = boundary.replace(tzinfo=timezone.utc)
    return observed >= boundary


def bound_source_locator_status(source: TranscriptSource) -> str:
    """Return only durable access loss; transient decode/read failures stay retryable."""

    try:
        locator_stat = Path(source.locator).stat()
    except FileNotFoundError:
        return "missing"
    except PermissionError:
        return "permission_lost"
    except OSError:
        return ""
    return "" if stat_module.S_ISREG(locator_stat.st_mode) else "missing"


def unavailable_bound_source(
    source: TranscriptSource,
    access_status: str,
    reason: str,
) -> TranscriptSource:
    if access_status not in {"missing", "permission_lost"}:
        raise ValueError("conversation_source_unavailable_status_invalid")
    metadata = dict(source.metadata)
    metadata["source_unavailable_reason"] = str(reason)
    return TranscriptSource(
        source_id=source.source_id,
        agent_name=source.agent_name,
        locator=source.locator,
        workspace_id=source.workspace_id,
        end_cursor=source.end_cursor,
        binding_evidence=list(source.binding_evidence),
        modified_at_ns=source.modified_at_ns,
        size_bytes=source.size_bytes,
        access_status=access_status,
        unavailable_reason=str(reason),
        metadata=metadata,
    )


def deferred_history_source(
    source: TranscriptSource,
    error: BaseException,
) -> TranscriptSource:
    """Keep an opaque binding for a normal, actively changing transcript."""

    metadata = dict(source.metadata)
    metadata["source_snapshot_deferred"] = True
    metadata["source_snapshot_deferred_reason"] = (
        f"{type(error).__name__}:{str(error)}"[:300]
    )
    return TranscriptSource(
        source_id=source.source_id,
        agent_name=source.agent_name,
        locator=source.locator,
        workspace_id=source.workspace_id,
        end_cursor=source.end_cursor,
        binding_evidence=list(source.binding_evidence),
        modified_at_ns=source.modified_at_ns,
        size_bytes=source.size_bytes,
        access_status="readable",
        unavailable_reason="",
        metadata=metadata,
    )


def parse_timestamp(value: str) -> datetime | None:
    cleaned = str(value or "").strip()
    if not cleaned:
        return None
    try:
        return datetime.fromisoformat(cleaned.replace("Z", "+00:00"))
    except ValueError:
        return None


def normalized_event_timestamp(value: Any, fallback: str = "") -> str:
    if isinstance(value, (int, float)):
        seconds = float(value)
        if seconds > 10_000_000_000:
            seconds /= 1000.0
        try:
            return datetime.fromtimestamp(seconds, tz=timezone.utc).isoformat()
        except (OSError, OverflowError, ValueError):
            return str(fallback or "")
    cleaned = str(value or "").strip()
    if cleaned.isdigit():
        return normalized_event_timestamp(int(cleaned), fallback)
    return cleaned if parse_timestamp(cleaned) is not None else str(fallback or "")


def is_codex_native_turn_boundary(record: dict[str, Any]) -> bool:
    if str(record.get("type", "")).lower() != "event_msg":
        return False
    payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
    return str(payload.get("type", "")).lower() in {"task_started", "task_complete", "turn_aborted"}


def record_workspace_paths(record: dict[str, Any]) -> list[Path]:
    result: list[Path] = []
    containers = [record]
    for key in ["payload", "metadata"]:
        value = record.get(key)
        if isinstance(value, dict):
            containers.append(value)
    for container in containers:
        for key in ["cwd", "workspace_path", "workspacePath", "project_dir", "current_working_directory"]:
            value = container.get(key)
            if isinstance(value, str) and value.strip():
                result.append(path_from_uri(value))
    return result


def paths_bind(candidate: Path, workspace_root: Path) -> bool:
    try:
        candidate_resolved = candidate.expanduser().resolve()
        workspace_resolved = workspace_root.resolve()
    except OSError:
        return False
    if os.path.normcase(str(candidate_resolved)) == os.path.normcase(str(workspace_resolved)):
        return True
    try:
        candidate_resolved.relative_to(workspace_resolved)
        return True
    except ValueError:
        return False


def cursor_storage_binds(storage: Path, workspace_root: Path) -> bool:
    workspace_json = storage / "workspace.json"
    if not workspace_json.exists():
        return False
    try:
        data = json.loads(workspace_json.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return False
    for key in ["folder", "workspace", "workspacePath"]:
        value = data.get(key)
        if isinstance(value, str) and paths_bind(path_from_uri(value), workspace_root):
            return True
    return False


def path_from_uri(value: str) -> Path:
    parsed = urlparse(value)
    if parsed.scheme == "file":
        path_value = unquote(parsed.path)
        if os.name == "nt" and path_value.startswith("/") and len(path_value) > 2 and path_value[2] == ":":
            path_value = path_value[1:]
        return Path(path_value)
    return Path(value)


def claude_project_key(path: Path) -> str:
    value = str(path.expanduser().resolve()).replace(":", "-")
    return value.replace("\\", "-").replace("/", "-")


def env_path(name: str, default: Path) -> Path:
    value = os.environ.get(name, "").strip()
    return Path(value).expanduser() if value else default


def default_cursor_root() -> Path:
    if os.name == "nt":
        appdata = Path(os.environ.get("APPDATA", str(Path.home() / "AppData" / "Roaming")))
        return appdata / "Cursor" / "User" / "workspaceStorage"
    return Path.home() / ".config" / "Cursor" / "User" / "workspaceStorage"
