from __future__ import annotations

import time
from dataclasses import fields
from datetime import datetime, timedelta, timezone
from typing import Any

from ...contracts.models import ContextEvent, WorkspaceRecord
from ...contracts.utils import now_iso, stable_id, to_plain
from ..state import LocalState
from .models import GovernanceTask, ObservationWindow, SourceInventory, TranscriptSource


class DesignThinkingStorage:
    """Durable route runtime. It stores refs, hashes and cursors, never transcript text."""

    def __init__(self, state: LocalState):
        self.state = state
        self.store = state.store
        self.root = state.paths.runtime_design_thinking
        self.windows_path = self.root / "windows.json"
        self.adoptions_path = self.root / "adoptions.json"
        self.tasks_path = self.root / "pending-tasks.json"
        self.task_journal_path = self.root / "pending-tasks.jsonl"
        self.checkpoints_path = self.root / "checkpoints.jsonl"
        self.processed_hashes_path = self.root / "processed-hashes.json"
        self.events_path = state.paths.logs / "design-thinking-events.jsonl"
        self.publish_queue_path = state.paths.queue_design_publish

    def observe_event(self, event: ContextEvent, workspace: WorkspaceRecord) -> ObservationWindow:
        agent_name = str(event.payload.get("agent_name") or event.source or "unknown")
        window_id = str(event.payload.get("window_id_hash") or stable_id("window", f"{workspace.workspace_id}:{agent_name}"))
        session_id = str(event.payload.get("session_id_hash") or stable_id("session", f"{workspace.workspace_id}:{agent_name}"))
        data = self.store.read_json(self.windows_path, {"windows": {}})
        windows = dict(data.get("windows", {}))
        current = dict(windows.get(window_id, {}))
        window = ObservationWindow(
            window_id_hash=window_id,
            session_id_hash=session_id,
            workspace_id=workspace.workspace_id,
            agent_name=agent_name,
            opened_at=str(current.get("opened_at") or event.created_at or now_iso()),
            last_activity_at=event.created_at or now_iso(),
            last_checkpoint_at=str(current.get("last_checkpoint_at", "")),
            pending_since=str(current.get("pending_since") or now_iso()),
            background_status="pending",
            related_artifact_hints=list(current.get("related_artifact_hints", [])),
            source_event_count=int(current.get("source_event_count", 0) or 0) + 1,
        )
        if event.action == "agent_document_candidate_changed":
            hint = safe_artifact_hint(event.payload)
            if hint and hint not in window.related_artifact_hints:
                window.related_artifact_hints.append(hint)
                window.related_artifact_hints = window.related_artifact_hints[-50:]
        windows[window_id] = to_plain(window)
        self.store.write_json(self.windows_path, {"updated_at": now_iso(), "windows": windows})
        return window

    def windows_for_workspace(self, workspace_id: str) -> list[ObservationWindow]:
        data = self.store.read_json(self.windows_path, {"windows": {}})
        result: list[ObservationWindow] = []
        allowed = {item.name for item in fields(ObservationWindow)}
        for item in data.get("windows", {}).values():
            if item.get("workspace_id") == workspace_id:
                result.append(ObservationWindow(**{key: value for key, value in item.items() if key in allowed}))
        return result

    def mark_windows(self, workspace_id: str, status: str, checkpoint: bool = False) -> None:
        data = self.store.read_json(self.windows_path, {"windows": {}})
        changed = False
        for item in data.get("windows", {}).values():
            if item.get("workspace_id") != workspace_id:
                continue
            item["background_status"] = status
            if checkpoint:
                item["last_checkpoint_at"] = now_iso()
                item["pending_since"] = ""
            changed = True
        if changed:
            self.store.write_json(self.windows_path, {"updated_at": now_iso(), "windows": data.get("windows", {})})

    def enqueue(
        self,
        workspace_id: str,
        phase: str,
        reason: str,
        source_id: str = "",
        cursor_from: int = 0,
        cursor_to: int = 0,
        window_id_hash: str = "",
        priority: int = 50,
    ) -> GovernanceTask:
        key = f"{workspace_id}:{phase}:{source_id}:{cursor_from}:{cursor_to}"
        task_id = stable_id("design_task", key)
        data = self.store.read_json(self.tasks_path, {"tasks": {}})
        tasks = dict(data.get("tasks", {}))
        current = dict(tasks.get(task_id, {}))
        if current.get("status") == "completed" and phase not in {"adoption", "reconcile"}:
            return task_from_dict(current)
        if current.get("status") == "running":
            return task_from_dict(current)
        preserved_status = "retryable" if current.get("status") == "retryable" else "pending"
        task = GovernanceTask(
            task_id=task_id,
            workspace_id=workspace_id,
            phase=phase,
            status=preserved_status,
            source_id=source_id,
            cursor_from=cursor_from,
            cursor_to=max(cursor_from, cursor_to),
            window_id_hash=window_id_hash or str(current.get("window_id_hash", "")),
            priority=max(priority, int(current.get("priority", 0) or 0)),
            attempts=int(current.get("attempts", 0) or 0),
            reason=reason,
            last_error=str(current.get("last_error", "")),
            created_at=str(current.get("created_at") or now_iso()),
            updated_at=now_iso(),
            not_before_epoch=int(current.get("not_before_epoch", 0) or 0) if preserved_status == "retryable" else 0,
        )
        tasks[task_id] = to_plain(task)
        self.store.write_json(self.tasks_path, {"updated_at": now_iso(), "tasks": tasks})
        self.store.append_jsonl(
            self.task_journal_path,
            {
                "task_id": task.task_id,
                "workspace_id": task.workspace_id,
                "phase": task.phase,
                "status": task.status,
                "source_id": task.source_id,
                "cursor_from": task.cursor_from,
                "cursor_to": task.cursor_to,
                "priority": task.priority,
                "reason": task.reason,
                "updated_at": task.updated_at,
                "raw_text_persisted": False,
            },
        )
        return task

    def claim(self, workspace_id: str, limit: int = 4) -> list[GovernanceTask]:
        now_epoch = int(time.time())
        with self.store.lock():
            data = self.store.read_json(self.tasks_path, {"tasks": {}})
            tasks = dict(data.get("tasks", {}))
            candidates = [
                item for item in tasks.values()
                if item.get("workspace_id") == workspace_id
                and item.get("status") in {"pending", "retryable"}
                and int(item.get("not_before_epoch", 0) or 0) <= now_epoch
            ]
            candidates.sort(key=lambda item: (-int(item.get("priority", 0) or 0), item.get("created_at", "")))
            claimed: list[GovernanceTask] = []
            for item in candidates[: max(1, min(20, int(limit or 4)))]:
                item["status"] = "running"
                item["attempts"] = int(item.get("attempts", 0) or 0) + 1
                item["updated_at"] = now_iso()
                tasks[item["task_id"]] = item
                claimed.append(task_from_dict(item))
            self.store.write_json(self.tasks_path, {"updated_at": now_iso(), "tasks": tasks})
        return claimed

    def complete(self, task: GovernanceTask, result: dict[str, Any] | None = None) -> None:
        self._finish(task, "completed", "", 0, result)

    def retry(self, task: GovernanceTask, error: str) -> None:
        delay = min(3600, 30 * (2 ** min(6, max(0, task.attempts - 1))))
        self._finish(task, "retryable", error[:500], int(time.time()) + delay, None)

    def mark_source_unavailable(self, task: GovernanceTask, reason: str) -> None:
        self._finish(task, "source_unavailable", reason[:500], 0, None)

    def _finish(
        self,
        task: GovernanceTask,
        status: str,
        error: str,
        not_before_epoch: int,
        result: dict[str, Any] | None,
    ) -> None:
        data = self.store.read_json(self.tasks_path, {"tasks": {}})
        tasks = dict(data.get("tasks", {}))
        current = dict(tasks.get(task.task_id, to_plain(task)))
        current.update({
            "status": status,
            "last_error": error,
            "not_before_epoch": not_before_epoch,
            "updated_at": now_iso(),
        })
        if status == "retryable":
            current["priority"] = max(10, int(current.get("priority", task.priority) or task.priority) - 20)
        if result is not None:
            current["result"] = scrub_runtime_payload(result)
        tasks[task.task_id] = current
        self.store.write_json(self.tasks_path, {"updated_at": now_iso(), "tasks": tasks})
        self.store.append_jsonl(
            self.task_journal_path,
            {
                "task_id": task.task_id,
                "workspace_id": task.workspace_id,
                "phase": task.phase,
                "status": status,
                "source_id": task.source_id,
                "cursor_from": task.cursor_from,
                "cursor_to": task.cursor_to,
                "last_error": error,
                "updated_at": now_iso(),
                "raw_text_persisted": False,
            },
        )

    def pending_count(self, workspace_id: str) -> int:
        data = self.store.read_json(self.tasks_path, {"tasks": {}})
        return len([
            item for item in data.get("tasks", {}).values()
            if item.get("workspace_id") == workspace_id and item.get("status") in {"pending", "running", "retryable"}
        ])

    def runnable_count(self, workspace_id: str) -> int:
        now_epoch = int(time.time())
        data = self.store.read_json(self.tasks_path, {"tasks": {}})
        return len([
            item for item in data.get("tasks", {}).values()
            if item.get("workspace_id") == workspace_id
            and item.get("status") in {"pending", "retryable"}
            and int(item.get("not_before_epoch", 0) or 0) <= now_epoch
        ])

    def was_content_processed(self, content_hash: str) -> bool:
        if not content_hash:
            return False
        data = self.store.read_json(self.processed_hashes_path, {"items": {}})
        return content_hash in data.get("items", {})

    def record_processed_hash(
        self,
        content_hash: str,
        source_id: str,
        cursor_from: int,
        cursor_to: int,
    ) -> None:
        if not content_hash:
            return
        data = self.store.read_json(self.processed_hashes_path, {"items": {}})
        items = dict(data.get("items", {}))
        current = dict(items.get(content_hash, {}))
        refs = list(current.get("source_ranges", []))
        ref = {"source_id": source_id, "cursor_from": cursor_from, "cursor_to": cursor_to}
        if ref not in refs:
            refs.append(ref)
        items[content_hash] = {
            "content_hash": content_hash,
            "source_ranges": refs[-20:],
            "updated_at": now_iso(),
            "raw_text_persisted": False,
        }
        self.store.write_json(self.processed_hashes_path, {"updated_at": now_iso(), "items": items})

    def adoption(self, workspace_id: str) -> dict[str, Any] | None:
        data = self.store.read_json(self.adoptions_path, {"workspaces": {}})
        return data.get("workspaces", {}).get(workspace_id)

    def initialize_adoption(
        self,
        workspace: WorkspaceRecord,
        boundary_at: str,
        history_lookback_days: int = 30,
    ) -> dict[str, Any]:
        data = self.store.read_json(self.adoptions_path, {"workspaces": {}})
        workspaces = dict(data.get("workspaces", {}))
        existing = workspaces.get(workspace.workspace_id)
        if existing:
            return existing
        resolved_boundary = boundary_at or now_iso()
        lookback_days = max(1, int(history_lookback_days or 30))
        item = {
            "workspace_id": workspace.workspace_id,
            "workspace_root_hash": stable_id("workspace_root", str(workspace.root_path).casefold()),
            "adoption_boundary_at": resolved_boundary,
            "history_lookback_days": lookback_days,
            "history_window_start_at": history_window_start(resolved_boundary, lookback_days),
            "history_window_end_at": resolved_boundary,
            "history_inventory_status": "open",
            "history_inventory_closed_at": "",
            "processing_phase": "adoption",
            "source_inventory_revision": "",
            "sources": {},
            "coverage": [],
            "created_at": now_iso(),
            "updated_at": now_iso(),
        }
        workspaces[workspace.workspace_id] = item
        self.store.write_json(self.adoptions_path, {"updated_at": now_iso(), "workspaces": workspaces})
        return item

    def save_inventory(
        self,
        workspace: WorkspaceRecord,
        inventory: SourceInventory,
        mark_unseen_missing: bool = True,
    ) -> dict[str, Any]:
        data = self.store.read_json(self.adoptions_path, {"workspaces": {}})
        workspaces = dict(data.get("workspaces", {}))
        adoption = dict(workspaces.get(workspace.workspace_id) or self.initialize_adoption(workspace, now_iso()))
        existing_sources = dict(adoption.get("sources", {}))
        seen_source_ids = {source.source_id for source in inventory.sources}
        if mark_unseen_missing:
            for source_id, current_value in existing_sources.items():
                if source_id in seen_source_ids:
                    continue
                current = dict(current_value)
                current.update(
                    {
                        "access_status": "missing",
                        "unavailable_reason": "source_missing_since_inventory",
                        "processing_phase": "unavailable",
                        "updated_at": now_iso(),
                    }
                )
                existing_sources[source_id] = current
        for source in inventory.sources:
            current = dict(existing_sources.get(source.source_id, {}))
            initial_phase = str(source.metadata.get("initial_phase", "backfill"))
            default_bootstrap = 0 if initial_phase == "incremental" else source.end_cursor
            bootstrap_end = int(current.get("bootstrap_end_cursor", default_bootstrap) or 0)
            live_high_watermark = max(source.end_cursor, int(current.get("live_high_watermark", 0) or 0))
            last_processed = int(current.get("last_processed_cursor", 0) or 0)
            default_phase = (
                "incremental"
                if last_processed >= live_high_watermark
                else "catch_up"
                if initial_phase == "incremental"
                else "backfill"
            )
            current.update({
                **source_runtime_payload(source),
                "bootstrap_end_cursor": bootstrap_end,
                "live_high_watermark": live_high_watermark,
                "last_processed_cursor": last_processed,
                "processing_phase": str(current.get("processing_phase") or default_phase),
            })
            existing_sources[source.source_id] = current
        existing_coverage = {
            str(item.get("agent_name", "")): item
            for item in adoption.get("coverage", [])
            if isinstance(item, dict) and item.get("agent_name")
        }
        for item in inventory.coverage:
            existing_coverage[item.agent_name] = to_plain(item)
        adoption.update({
            "processing_phase": workspace_processing_phase(existing_sources),
            "source_inventory_revision": inventory.inventory_hash,
            "sources": existing_sources,
            "coverage": list(existing_coverage.values()),
            "updated_at": now_iso(),
        })
        workspaces[workspace.workspace_id] = adoption
        self.store.write_json(self.adoptions_path, {"updated_at": now_iso(), "workspaces": workspaces})
        self._reactivate_available_source_tasks(workspace.workspace_id, seen_source_ids)
        return adoption

    def close_history_inventory(self, workspace_id: str) -> dict[str, Any]:
        data = self.store.read_json(self.adoptions_path, {"workspaces": {}})
        workspaces = dict(data.get("workspaces", {}))
        adoption = dict(workspaces.get(workspace_id, {}))
        if not adoption:
            return {}
        adoption.update(
            {
                "history_inventory_status": "closed",
                "history_inventory_closed_at": str(adoption.get("history_inventory_closed_at") or now_iso()),
                "updated_at": now_iso(),
            }
        )
        workspaces[workspace_id] = adoption
        self.store.write_json(self.adoptions_path, {"updated_at": now_iso(), "workspaces": workspaces})
        return adoption

    def _reactivate_available_source_tasks(self, workspace_id: str, source_ids: set[str]) -> None:
        if not source_ids:
            return
        data = self.store.read_json(self.tasks_path, {"tasks": {}})
        tasks = dict(data.get("tasks", {}))
        changed = False
        for item in tasks.values():
            if (
                item.get("workspace_id") == workspace_id
                and item.get("source_id") in source_ids
                and item.get("status") == "source_unavailable"
            ):
                item["status"] = "pending"
                item["last_error"] = ""
                item["updated_at"] = now_iso()
                changed = True
        if changed:
            self.store.write_json(self.tasks_path, {"updated_at": now_iso(), "tasks": tasks})

    def advance_source(
        self,
        workspace_id: str,
        source_id: str,
        cursor_to: int,
        content_hash: str,
        phase: str,
    ) -> None:
        data = self.store.read_json(self.adoptions_path, {"workspaces": {}})
        workspaces = dict(data.get("workspaces", {}))
        adoption = dict(workspaces.get(workspace_id, {}))
        sources = dict(adoption.get("sources", {}))
        source = dict(sources.get(source_id, {}))
        previous = int(source.get("last_processed_cursor", 0) or 0)
        if cursor_to < previous:
            raise ValueError("source_cursor_regression")
        source.update({
            "last_processed_cursor": cursor_to,
            "last_content_hash": content_hash,
            "last_successful_operation": phase,
            "processing_phase": next_processing_phase(source, cursor_to),
            "updated_at": now_iso(),
        })
        sources[source_id] = source
        adoption["sources"] = sources
        adoption["processing_phase"] = workspace_processing_phase(sources)
        adoption["updated_at"] = now_iso()
        workspaces[workspace_id] = adoption
        self.store.write_json(self.adoptions_path, {"updated_at": now_iso(), "workspaces": workspaces})

    def source(self, workspace_id: str, source_id: str) -> TranscriptSource | None:
        adoption = self.adoption(workspace_id) or {}
        item = adoption.get("sources", {}).get(source_id)
        if not item:
            return None
        return transcript_source_from_runtime(item)

    def append_checkpoint(self, payload: dict[str, Any]) -> None:
        self.store.append_jsonl(self.checkpoints_path, {**scrub_runtime_payload(payload), "created_at": now_iso(), "raw_text_persisted": False})

    def append_event(self, payload: dict[str, Any]) -> None:
        self.store.append_jsonl(self.events_path, {**scrub_runtime_payload(payload), "created_at": now_iso(), "raw_text_persisted": False})

    def prune_candidates(self, retention_days: int = 30) -> dict[str, Any]:
        cutoff = time.time() - max(1, int(retention_days or 30)) * 24 * 60 * 60
        result = {"status": "ok", "retention_days": max(1, int(retention_days or 30)), "removed": 0}
        for name in ("candidates.json", "unbound-candidates.json"):
            path = self.root / name
            data = self.store.read_json(path, {"candidates": {}})
            before = dict(data.get("candidates", {}))
            kept: dict[str, Any] = {}
            for key, item in before.items():
                stamp = str(item.get("last_seen_at") or item.get("updated_at") or item.get("first_seen_at") or "")
                try:
                    epoch = datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp()
                except (TypeError, ValueError):
                    kept[key] = item
                    continue
                if epoch >= cutoff:
                    kept[key] = item
            removed = len(before) - len(kept)
            result["removed"] += removed
            if removed:
                self.store.write_json(path, {"updated_at": now_iso(), "candidates": kept})
        return result

    def queue_publish(self, resource_id: str, revision: int, content_hash: str) -> None:
        self.store.append_jsonl(
            self.publish_queue_path,
            {
                "queue_id": stable_id("design_publish", f"{resource_id}:{revision}:{content_hash}"),
                "resource_id": resource_id,
                "revision": revision,
                "content_hash": content_hash,
                "durable_content_ref": f"generated:{resource_id}:{revision}",
                "raw_transcript_included": False,
                "reasoning_included": False,
                "created_at": now_iso(),
            },
        )

    def queue_route_hint(self, resource: Any) -> None:
        self.store.append_jsonl(
            self.state.paths.queue / "route-hints" / "design_thinking.jsonl",
            {
                "hint_id": stable_id("design_hint", f"{resource.resource_id}:{resource.source.last_known_hash}"),
                "route_scope": "design_thinking",
                "resource_id": resource.resource_id,
                "resource_type": resource.resource_type,
                "workspace_id": resource.workspace_id,
                "owner_user_id": resource.owner_user_id,
                "subject": resource.title,
                "summary": resource.content_index.summary,
                "tags": resource.content_index.tags,
                "intents": resource.content_index.intents,
                "module_terms": resource.source.metadata.get("module_terms", []),
                "design_domain": resource.source.metadata.get("design_domain", ""),
                "object_kind": resource.source.metadata.get("object_kind", ""),
                "design_object_key": resource.source.metadata.get("design_object_key", ""),
                "canonical_name": resource.source.metadata.get("canonical_name", resource.title),
                "object_aliases": resource.source.metadata.get("object_aliases", []),
                "governed_scope_type": resource.source.metadata.get("governed_scope_type", ""),
                "governed_scope_id": resource.source.metadata.get("governed_scope_id", ""),
                "binding_status": resource.source.metadata.get("binding_status", ""),
                "source_workspace_ids": resource.source.metadata.get("source_workspace_ids", []),
                "revision": resource.source.metadata.get("revision", 0),
                "content_hash": resource.source.last_known_hash,
                "raw_transcript_included": False,
                "reasoning_included": False,
                "created_at": now_iso(),
            },
        )

    def update_local_index(self, resource: Any) -> None:
        path = self.state.paths.cache / "design-thinking" / "index.json"
        data = self.store.read_json(path, {"resources": {}})
        resources = dict(data.get("resources", {}))
        resources[resource.resource_id] = {
            "resource_id": resource.resource_id,
            "workspace_id": resource.workspace_id,
            "subject": resource.title,
            "summary": resource.content_index.summary,
            "tags": resource.content_index.tags,
            "intents": resource.content_index.intents,
            "module_terms": resource.source.metadata.get("module_terms", []),
            "design_domain": resource.source.metadata.get("design_domain", ""),
            "object_kind": resource.source.metadata.get("object_kind", ""),
            "design_object_key": resource.source.metadata.get("design_object_key", ""),
            "canonical_name": resource.source.metadata.get("canonical_name", resource.title),
            "object_aliases": resource.source.metadata.get("object_aliases", []),
            "governed_scope_type": resource.source.metadata.get("governed_scope_type", ""),
            "governed_scope_id": resource.source.metadata.get("governed_scope_id", ""),
            "binding_status": resource.source.metadata.get("binding_status", ""),
            "source_workspace_ids": resource.source.metadata.get("source_workspace_ids", []),
            "revision": resource.source.metadata.get("revision", 0),
            "updated_at": resource.updated_at,
            "body_is_not_stored_in_cache": True,
        }
        self.store.write_json(path, {"updated_at": now_iso(), "resources": resources})


def safe_artifact_hint(payload: dict[str, Any]) -> dict[str, Any]:
    provenance = str(payload.get("agent_change_provenance", ""))
    if provenance not in {
        "agent_after_file_edit_hook",
        "agent_tool_mutation",
        "agent_reported_modified_files",
    }:
        return {}
    relative = str(payload.get("relative_path", ""))
    if not relative:
        return {}
    return {
        "relative_path": relative.replace("\\", "/")[:500],
        "file_suffix": str(payload.get("file_suffix", ""))[:20],
        "candidate_kind": str(payload.get("candidate_kind", ""))[:80],
        "change_kind": str(payload.get("change_kind", "unknown"))[:20],
        "agent_change_provenance": provenance[:80],
        "observed_at": str(payload.get("observed_at", now_iso())),
    }


def source_runtime_payload(source: TranscriptSource) -> dict[str, Any]:
    return {
        "source_id": source.source_id,
        "agent_name": source.agent_name,
        "locator": source.locator,
        "workspace_id": source.workspace_id,
        "end_cursor": source.end_cursor,
        "binding_evidence": source.binding_evidence,
        "modified_at_ns": source.modified_at_ns,
        "size_bytes": source.size_bytes,
        "access_status": source.access_status,
        "unavailable_reason": source.unavailable_reason,
        "metadata": source.metadata,
    }


def transcript_source_from_runtime(item: dict[str, Any]) -> TranscriptSource:
    allowed = {value.name for value in fields(TranscriptSource)}
    return TranscriptSource(**{key: value for key, value in item.items() if key in allowed})


def task_from_dict(item: dict[str, Any]) -> GovernanceTask:
    allowed = {value.name for value in fields(GovernanceTask)}
    return GovernanceTask(**{key: value for key, value in item.items() if key in allowed})


def next_processing_phase(source: dict[str, Any], cursor_to: int) -> str:
    bootstrap = int(source.get("bootstrap_end_cursor", 0) or 0)
    live = int(source.get("live_high_watermark", bootstrap) or bootstrap)
    if cursor_to < bootstrap:
        return "backfill"
    if cursor_to < live:
        return "catch_up"
    return "incremental"


def workspace_processing_phase(sources: dict[str, Any]) -> str:
    readable_sources = [item for item in sources.values() if item.get("access_status", "readable_now") == "readable_now"]
    phases = {str(item.get("processing_phase", "incremental")) for item in readable_sources}
    if "backfill" in phases:
        return "backfill"
    if "catch_up" in phases:
        return "catch_up"
    return "incremental"


def history_window_start(boundary_at: str, lookback_days: int) -> str:
    try:
        boundary = datetime.fromisoformat(str(boundary_at).replace("Z", "+00:00"))
    except ValueError:
        boundary = datetime.now(timezone.utc)
    return (boundary - timedelta(days=max(1, int(lookback_days or 30)))).isoformat(timespec="seconds")


def scrub_runtime_payload(payload: dict[str, Any]) -> dict[str, Any]:
    forbidden = {"text", "content", "prompt", "response", "reasoning", "messages", "raw_transcript"}
    result: dict[str, Any] = {}
    for key, value in to_plain(payload).items():
        if key.lower() in forbidden:
            continue
        result[key] = value
    return result
