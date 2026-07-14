from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Protocol
from urllib.parse import unquote, urlparse

from ...contracts.models import WorkspaceRecord
from ...contracts.utils import sha256_text, stable_id
from ..artifact_provenance import transcript_artifact_observations
from .models import ResolverCoverage, SourceInventory, TranscriptChunk, TranscriptMessage, TranscriptSource


class AgentHistoryResolver(Protocol):
    agent_name: str

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
    ) -> tuple[list[TranscriptSource], ResolverCoverage]: ...

    def read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        max_messages: int,
        max_chars: int,
    ) -> TranscriptChunk: ...


class JsonlAgentResolver:
    agent_name = "generic"
    projection_version = "safe_messages.v2"

    def __init__(self, root: Path):
        self.root = root.expanduser()

    def candidate_files(self, _workspace: WorkspaceRecord) -> Iterable[Path]:
        if not self.root.exists():
            return []
        return self.root.rglob("*.jsonl")

    def binding_evidence(self, path: Path, workspace: WorkspaceRecord) -> list[str]:
        root = Path(workspace.root_path).resolve()
        evidence: list[str] = []
        for item in iter_jsonl(path, limit=50):
            for candidate in record_workspace_paths(item):
                if paths_bind(candidate, root):
                    evidence.append("history_cwd_matches_workspace")
                    break
            if evidence:
                break
        return evidence

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
    ) -> tuple[list[TranscriptSource], ResolverCoverage]:
        if not self.root.exists():
            return [], ResolverCoverage(self.agent_name, "unavailable", unavailable_reason="history_root_missing")
        sources: list[TranscriptSource] = []
        inspected = 0
        unreadable = 0
        excluded_outside_lookback = 0
        for path in sorted(self.candidate_files(workspace)):
            if not path.is_file():
                continue
            inspected += 1
            try:
                evidence = self.binding_evidence(path, workspace)
                if not evidence:
                    continue
                messages = list(self.iter_messages(path, history_since_at=history_since_at))
                end_cursor = len(messages)
                stat = path.stat()
            except (OSError, UnicodeError, json.JSONDecodeError):
                unreadable += 1
                continue
            if end_cursor <= 0:
                excluded_outside_lookback += 1
                continue
            source_id = self.source_id(path, history_since_at)
            timestamps = [item.timestamp for item in messages if item.timestamp]
            sources.append(
                TranscriptSource(
                    source_id=source_id,
                    agent_name=self.agent_name,
                    locator=str(path.resolve()),
                    workspace_id=workspace.workspace_id,
                    end_cursor=end_cursor,
                    binding_evidence=evidence,
                    modified_at_ns=stat.st_mtime_ns,
                    size_bytes=stat.st_size,
                    metadata={
                        "format": "jsonl",
                        "current_os_user_only": True,
                        "projection_version": self.projection_version,
                        "history_since_at": history_since_at,
                        "evidence_window_start": min(timestamps) if timestamps else "",
                        "evidence_window_end": max(timestamps) if timestamps else "",
                        "logical_message_count": end_cursor,
                        "runtime_injected_content_excluded": True,
                        "artifact_observations": transcript_artifact_observations(
                            path,
                            self.agent_name,
                            history_since_at=history_since_at,
                            workspace_root=Path(workspace.root_path),
                        ) if self.agent_name in {"codex", "claude-code"} else [],
                        "artifact_observation_mode": "transcript_tool_headers_only",
                    },
                )
            )
        status = "complete" if unreadable == 0 else "partial"
        reason = "" if inspected else "no_history_files"
        if inspected and unreadable:
            reason = "some_history_files_unreadable"
        return sources, ResolverCoverage(
            self.agent_name,
            status,
            source_count=len(sources),
            unavailable_reason=reason,
            details={
                "inspected_files": inspected,
                "unreadable_files": unreadable,
                "excluded_outside_lookback": excluded_outside_lookback,
                "history_since_at": history_since_at,
                "projection_version": self.projection_version,
            },
        )

    def source_id(self, path: Path, history_since_at: str = "") -> str:
        return stable_id(
            "history",
            f"{self.agent_name}:{path.resolve()}:{self.projection_version}:{history_since_at}",
        )

    def iter_messages(
        self,
        path: Path,
        history_since_at: str = "",
    ) -> Iterable[TranscriptMessage]:
        cursor = 0
        for record in iter_jsonl(path):
            for role, text, timestamp in messages_from_record(record):
                cleaned = clean_message_text(text)
                if (
                    not cleaned
                    or is_runtime_injected_message(role, cleaned)
                    or not timestamp_in_window(timestamp, history_since_at)
                ):
                    continue
                cursor += 1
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
    ) -> TranscriptChunk:
        path = Path(source.locator)
        history_since_at = str(source.metadata.get("history_since_at", ""))
        if self.source_id(path, history_since_at) != source.source_id:
            raise PermissionError("history_source_identity_mismatch")
        messages: list[TranscriptMessage] = []
        char_count = 0
        truncated = False
        for message in self.iter_messages(path, history_since_at=history_since_at):
            if message.cursor <= cursor_from:
                continue
            if message.cursor > cursor_to:
                break
            if len(messages) >= max_messages or char_count + len(message.text) > max_chars:
                truncated = True
                break
            messages.append(message)
            char_count += len(message.text)
        actual_to = messages[-1].cursor if messages else cursor_from
        digest = sha256_text("\n".join(message.content_hash for message in messages))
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
                "message_roles": sorted({item.role for item in messages}),
                "projection_version": str(source.metadata.get("projection_version", "")),
                "history_since_at": history_since_at,
                "evidence_window_start": min((item.timestamp for item in messages if item.timestamp), default=""),
                "evidence_window_end": max((item.timestamp for item in messages if item.timestamp), default=""),
                "raw_transcript_persisted": False,
                "reasoning_content_excluded": True,
                "tool_execution_content_excluded": True,
                "runtime_injected_content_excluded": True,
            },
        )


class CodexHistoryResolver(JsonlAgentResolver):
    agent_name = "codex"
    projection_version = "codex_native_window.v4"

    def binding_evidence(self, path: Path, workspace: WorkspaceRecord) -> list[str]:
        evidence = super().binding_evidence(path, workspace)
        return ["codex_session_meta_cwd", *evidence] if evidence else []

    def iter_messages(
        self,
        path: Path,
        history_since_at: str = "",
    ) -> Iterable[TranscriptMessage]:
        records = list(iter_jsonl(path))
        if not any(is_codex_native_turn_boundary(item) for item in records):
            return
        cursor = 0
        pending_users: list[tuple[str, str, str]] = []
        pending_hashes: set[str] = set()
        turn_started_at = ""
        turn_is_recent = False
        last_assistant: tuple[str, str] | None = None

        def emit(role: str, text: str, timestamp: str) -> TranscriptMessage | None:
            nonlocal cursor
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
            )

        for record in records:
            record_type = str(record.get("type", "")).lower()
            payload = record.get("payload") if isinstance(record.get("payload"), dict) else {}
            payload_type = str(payload.get("type", "")).lower()
            timestamp = str(record.get("timestamp") or record.get("created_at") or "")

            if record_type == "compacted":
                if timestamp_in_window(timestamp, history_since_at):
                    message = emit("summary", str(payload.get("message", "")), timestamp)
                    if message is not None:
                        yield message
                pending_users.clear()
                pending_hashes.clear()
                last_assistant = None
                continue

            extracted = messages_from_record(record)
            for role, text, message_timestamp in extracted:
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
                turn_is_recent = timestamp_in_window(turn_started_at, history_since_at)
                last_assistant = None
                continue
            if payload_type not in {"task_complete", "turn_aborted"}:
                continue

            completed_at = normalized_event_timestamp(payload.get("completed_at"), timestamp or turn_started_at)
            if turn_is_recent or (not turn_started_at and timestamp_in_window(completed_at, history_since_at)):
                for user_text, user_timestamp, _digest in pending_users:
                    message = emit("user", user_text, user_timestamp or turn_started_at or completed_at)
                    if message is not None:
                        yield message
                if payload_type == "task_complete":
                    final_text = str(payload.get("last_agent_message", "")).strip()
                    final_timestamp = completed_at
                    if not final_text and last_assistant is not None:
                        final_text, final_timestamp = last_assistant
                    message = emit("assistant", final_text, final_timestamp)
                    if message is not None:
                        yield message

            pending_users.clear()
            pending_hashes.clear()
            turn_started_at = ""
            turn_is_recent = False
            last_assistant = None

        for user_text, user_timestamp, _digest in pending_users:
            if not timestamp_in_window(user_timestamp, history_since_at):
                continue
            message = emit("user", user_text, user_timestamp)
            if message is not None:
                yield message

class ClaudeHistoryResolver(JsonlAgentResolver):
    agent_name = "claude-code"
    projection_version = "claude_native_window.v3"

    def binding_evidence(self, path: Path, workspace: WorkspaceRecord) -> list[str]:
        evidence = super().binding_evidence(path, workspace)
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
    ) -> Iterable[TranscriptMessage]:
        projected: list[tuple[str, str, str]] = []
        pending_users: list[tuple[str, str]] = []
        last_assistant: tuple[str, str] | None = None

        def flush_turn() -> None:
            nonlocal last_assistant
            projected.extend(("user", text, timestamp) for text, timestamp in pending_users)
            pending_users.clear()
            if last_assistant is not None:
                projected.append(("assistant", last_assistant[0], last_assistant[1]))
                last_assistant = None

        for record in iter_jsonl(path):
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
            digest = sha256_text(f"{role}:{text}")
            if digest == last_hash:
                continue
            last_hash = digest
            cursor += 1
            yield TranscriptMessage(cursor, role, text, digest, timestamp)


class CursorHistoryResolver(JsonlAgentResolver):
    agent_name = "cursor"

    def candidate_files(self, workspace: WorkspaceRecord) -> Iterable[Path]:
        if not self.root.exists():
            return []
        result: list[Path] = []
        for storage in self.root.iterdir():
            if not storage.is_dir() or not cursor_storage_binds(storage, Path(workspace.root_path)):
                continue
            result.extend(storage.rglob("*.jsonl"))
        return result

    def binding_evidence(self, path: Path, workspace: WorkspaceRecord) -> list[str]:
        for parent in [path.parent, *path.parents]:
            if parent == self.root.parent:
                break
            if cursor_storage_binds(parent, Path(workspace.root_path)):
                return ["cursor_workspace_storage_binding"]
        return []

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
    ) -> tuple[list[TranscriptSource], ResolverCoverage]:
        sources, coverage = super().inventory(workspace, history_since_at=history_since_at)
        if sources or coverage.status == "unavailable":
            return sources, coverage
        bound_storages = [
            item for item in self.root.iterdir()
            if item.is_dir() and cursor_storage_binds(item, Path(workspace.root_path))
        ] if self.root.exists() else []
        has_db = any((item / "state.vscdb").exists() for item in bound_storages)
        if has_db:
            coverage.status = "unavailable"
            coverage.unavailable_reason = "cursor_workspace_bound_but_chat_storage_not_safely_decodable"
            coverage.details["workspace_binding_found"] = True
            coverage.details["state_database_detected"] = True
        return sources, coverage


class HookInboxResolver:
    agent_name = "hook-inbox"
    projection_version = "hook_inbox.v1"

    def __init__(self, root: Path, index_path: Path):
        self.root = root
        self.index_path = index_path

    def inventory(
        self,
        workspace: WorkspaceRecord,
        history_since_at: str = "",
    ) -> tuple[list[TranscriptSource], ResolverCoverage]:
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
            data = json.loads(self.index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return [], ResolverCoverage(
                self.agent_name,
                "partial",
                source_count=0,
                unavailable_reason="hook_inbox_index_unreadable",
                details={"projection_version": self.projection_version},
            )
        sources: list[TranscriptSource] = []
        missing_files = 0
        for inbox_ref_id, item in data.get("windows", {}).items():
            if str(item.get("workspace_id", "")) != workspace.workspace_id:
                continue
            path = self.root / f"{inbox_ref_id}.jsonl"
            high_watermark = int(item.get("high_watermark", 0) or 0)
            if high_watermark <= 0:
                continue
            if not path.is_file():
                missing_files += 1
                continue
            stat = path.stat()
            sources.append(
                TranscriptSource(
                    source_id=self.source_id(str(inbox_ref_id)),
                    agent_name=self.agent_name,
                    locator=str(path.resolve()),
                    workspace_id=workspace.workspace_id,
                    end_cursor=high_watermark,
                    binding_evidence=["hook_workspace_enabled_binding", "hook_window_opaque_ref"],
                    modified_at_ns=stat.st_mtime_ns,
                    size_bytes=stat.st_size,
                    metadata={
                        "format": "jsonl",
                        "current_os_user_only": True,
                        "projection_version": self.projection_version,
                        "source_kind": "hook_inbox",
                        "initial_phase": "incremental",
                        "inbox_ref_id": str(inbox_ref_id),
                        "original_agent_name": str(item.get("agent_name", "unknown")),
                        "window_id_hash": str(item.get("window_id_hash", "")),
                        "session_id_hash": str(item.get("session_id_hash", "")),
                        "evidence_window_start": str(item.get("first_observed_at", "")),
                        "evidence_window_end": str(item.get("last_observed_at", "")),
                        "retention_days": int(item.get("retention_days", 14) or 14),
                        "retained_from_cursor": int(item.get("retained_from_cursor", 1) or 1),
                        "pruned_through_cursor": int(item.get("pruned_through_cursor", 0) or 0),
                    },
                )
            )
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
    ) -> TranscriptChunk:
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
                    )
                )
                char_count += len(text)
        actual_to = messages[-1].cursor if messages else cursor_from
        retained_from_cursor = int(source.metadata.get("retained_from_cursor", 1) or 1)
        content_hash = sha256_text("\n".join(item.content_hash for item in messages))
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
                "message_roles": sorted({item.role for item in messages}),
                "projection_version": self.projection_version,
                "source_kind": "hook_inbox",
                "history_since_at": "",
                "evidence_window_start": min((item.timestamp for item in messages if item.timestamp), default=""),
                "evidence_window_end": max((item.timestamp for item in messages if item.timestamp), default=""),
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
        resolvers: list[AgentHistoryResolver] | None = None,
    ):
        if resolvers is not None:
            self.resolvers = resolvers
        else:
            self.resolvers = [
                CodexHistoryResolver(codex_root or env_path("SHARED_CONTEXT_CODEX_SESSIONS_ROOT", Path.home() / ".codex" / "sessions")),
                ClaudeHistoryResolver(claude_root or env_path("SHARED_CONTEXT_CLAUDE_PROJECTS_ROOT", Path.home() / ".claude" / "projects")),
                CursorHistoryResolver(cursor_root or env_path("SHARED_CONTEXT_CURSOR_WORKSPACE_STORAGE_ROOT", default_cursor_root())),
            ]
        self._by_name = {resolver.agent_name: resolver for resolver in self.resolvers}

    def inventory(self, workspace: WorkspaceRecord, history_since_at: str = "") -> SourceInventory:
        sources: list[TranscriptSource] = []
        coverage: list[ResolverCoverage] = []
        for resolver in self.resolvers:
            resolved, resolved_coverage = resolver.inventory(workspace, history_since_at=history_since_at)
            sources.extend(resolved)
            coverage.append(resolved_coverage)
        unique: dict[str, TranscriptSource] = {}
        for source in sources:
            unique[source.source_id] = source
        ordered = sorted(
            unique.values(),
            key=lambda item: (-int(item.modified_at_ns or 0), item.agent_name, item.source_id),
        )
        inventory_hash = sha256_text(
            "\n".join(f"{item.source_id}:{item.end_cursor}:{item.modified_at_ns}:{item.size_bytes}" for item in ordered)
        )
        return SourceInventory(ordered, coverage, inventory_hash)

    def read_chunk(
        self,
        source: TranscriptSource,
        cursor_from: int,
        cursor_to: int,
        max_messages: int = 40,
        max_chars: int = 24000,
    ) -> TranscriptChunk:
        resolver = self._by_name.get(source.agent_name)
        if resolver is None:
            raise RuntimeError("history_resolver_unavailable")
        return resolver.read_chunk(source, cursor_from, cursor_to, max_messages, max_chars)


def iter_jsonl(path: Path, limit: int = 0) -> Iterable[dict[str, Any]]:
    with path.open("r", encoding="utf-8", errors="replace") as handle:
        yielded = 0
        for line in handle:
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict):
                yield item
                yielded += 1
                if limit and yielded >= limit:
                    break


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
