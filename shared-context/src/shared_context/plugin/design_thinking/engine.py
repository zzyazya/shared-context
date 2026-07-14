from __future__ import annotations

import re
from pathlib import Path
from typing import Any

from ...contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ContextEvent,
    GeneratedContentRevision,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from ...contracts.utils import now_iso, sha256_text, stable_id, to_plain
from ..conversation_inbox import ConversationInbox
from ..artifact_inbox import ArtifactInbox
from ..route_registry import RouteRuntimeServices
from ..state import LocalState, repo_fingerprint_for_path
from .llm import DesignThinkingLLM, DesignThinkingLLMError
from .models import (
    DesignDetection,
    DesignEffect,
    DesignMaterialBundle,
    DesignNoteCandidate,
    DesignObjectCandidate,
    DesignPlan,
    GovernanceTask,
    SourceInventory,
)
from .resolvers import AgentHistoryResolverRegistry, HookInboxResolver
from .storage import DesignThinkingStorage
from .artifacts import DesignArtifactIndexer


DESIGN_SUBSCRIPTIONS = frozenset(
    {
        "workspace_enabled",
        "workspace_opened",
        "agent_session_started",
        "agent_user_input_observed",
        "agent_response_observed",
        "agent_turn_completed",
        "agent_document_candidate_changed",
        "agent_conversation_compacting",
        "agent_conversation_compacted",
        "agent_session_ended",
        "agent_window_long_silence_observed",
        "service_reconcile",
        "explicit_refresh",
    }
)


def combine_inventories(*inventories: SourceInventory) -> SourceInventory:
    sources = {
        source.source_id: source
        for inventory in inventories
        for source in inventory.sources
    }
    coverage = {
        item.agent_name: item
        for inventory in inventories
        for item in inventory.coverage
    }
    ordered = sorted(
        sources.values(),
        key=lambda item: (-int(item.modified_at_ns or 0), item.agent_name, item.source_id),
    )
    inventory_hash = sha256_text(
        "\n".join(
            f"{item.source_id}:{item.end_cursor}:{item.modified_at_ns}:{item.size_bytes}"
            for item in ordered
        )
    )
    return SourceInventory(ordered, list(coverage.values()), inventory_hash)


def merge_artifact_processing(*results: dict[str, Any]) -> dict[str, Any]:
    processed = [item for result in results for item in result.get("processed", [])]
    resource_ids = sorted(
        {
            str(resource_id)
            for result in results
            for resource_id in result.get("resource_ids", [])
            if resource_id
        }
    )
    return {
        "status": "ok" if any(result.get("status") == "ok" for result in results) else "skipped",
        "processed": processed,
        "resource_ids": resource_ids,
        "publish_resource_ids": sorted(
            {
                str(resource_id)
                for result in results
                for resource_id in result.get("publish_resource_ids", [])
                if resource_id
            }
        ),
        "revoke_resource_ids": sorted(
            {
                str(resource_id)
                for result in results
                for resource_id in result.get("revoke_resource_ids", [])
                if resource_id
            }
        ),
        "pending_count": int(results[-1].get("pending_count", 0) or 0) if results else 0,
        "passes": list(results),
    }


class DesignThinkingRouteEngine:
    route_scope = "design_thinking"
    subscriptions = DESIGN_SUBSCRIPTIONS

    def __init__(
        self,
        state: LocalState,
        services: RouteRuntimeServices | None = None,
        resolvers: AgentHistoryResolverRegistry | None = None,
        llm: DesignThinkingLLM | None = None,
        task_batch_size: int = 8,
        source_chunk_messages: int = 80,
        history_lookback_days: int = 30,
        hook_inbox_resolver: HookInboxResolver | None = None,
        artifact_indexer: DesignArtifactIndexer | None = None,
    ):
        self.state = state
        self.services = services or RouteRuntimeServices()
        self.storage = DesignThinkingStorage(state)
        self.resolvers = resolvers or AgentHistoryResolverRegistry()
        self.llm = llm or DesignThinkingLLM()
        self.task_batch_size = max(1, min(20, task_batch_size))
        self.source_chunk_messages = max(4, min(100, source_chunk_messages))
        self.history_lookback_days = max(1, min(365, int(history_lookback_days or 30)))
        self.conversation_inbox = ConversationInbox(state)
        self.artifact_inbox = ArtifactInbox(state)
        self.artifact_indexer = artifact_indexer or DesignArtifactIndexer(state, self.artifact_inbox)
        self.hook_inbox_resolver = hook_inbox_resolver or HookInboxResolver(
            state.paths.conversation_inbox,
            state.paths.conversation_inbox_index,
        )

    def accepts(self, event: ContextEvent) -> bool:
        return event.action in self.subscriptions

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        if not policies.route_enabled:
            return self._skipped(event, "route_disabled", status="forbidden")
        if event.action not in {"explicit_refresh", "service_reconcile", "workspace_enabled"} and not policies.hook_observation_enabled:
            return self._skipped(event, "hook_observation_disabled")
        if not policies.workspace_index_enabled:
            return self._skipped(event, "workspace_index_disabled", status="forbidden")

        retention = {"status": "not_run"}
        candidate_retention = {"status": "not_run"}
        if event.action in {"service_reconcile", "agent_window_long_silence_observed"}:
            retention = self.conversation_inbox.prune_expired(workspace_id=workspace.workspace_id)
            candidate_retention = self.storage.prune_candidates(retention_days=30)

        window = self.storage.observe_event(event, workspace)
        queued: list[str] = []
        processed: list[dict[str, Any]] = []
        recovery: dict[str, Any] = {"status": "not_run"}
        publish_retry: dict[str, Any] = {"status": "not_run"}
        artifact_processing: dict[str, Any] = {"status": "not_run", "processed": []}

        if event.action == "workspace_enabled":
            self.storage.initialize_adoption(workspace, event.created_at, self.history_lookback_days)
            task = self.storage.enqueue(
                workspace.workspace_id,
                "adoption",
                "workspace_enabled",
                window_id_hash=window.window_id_hash,
                priority=100,
            )
            queued.append(task.task_id)
        elif event.action in {
            "workspace_opened",
            "agent_session_started",
            "agent_user_input_observed",
            "agent_response_observed",
            "agent_turn_completed",
            "agent_document_candidate_changed",
            "agent_conversation_compacting",
            "agent_conversation_compacted",
            "agent_session_ended",
        }:
            adoption = self.storage.adoption(workspace.workspace_id) or {}
            inventory_ready = bool(adoption.get("source_inventory_revision"))
            task = self.storage.enqueue(
                workspace.workspace_id,
                "reconcile",
                event.action,
                window_id_hash=window.window_id_hash,
                priority=(135 if event.action in {"agent_session_ended", "agent_conversation_compacting"} else 125) if inventory_ready else 50,
            )
            queued.append(task.task_id)
        elif event.action == "explicit_refresh":
            task = self.storage.enqueue(
                workspace.workspace_id,
                "reconcile",
                "explicit_refresh",
                window_id_hash=window.window_id_hash,
                priority=145,
            )
            queued.append(task.task_id)
        elif event.action in {"service_reconcile", "agent_window_long_silence_observed"}:
            if self.services.recover_generated_resources is not None:
                recovery = self.services.recover_generated_resources(identity, workspace)
            if self.services.publish_generated_revision_ids is not None:
                pending_publish_ids = [
                    resource.resource_id
                    for resource in self.state.list_resources()
                    if resource.resource_type == "design_evolution"
                    and (
                        resource.workspace_id == workspace.workspace_id
                        or workspace.workspace_id in resource.source.metadata.get("source_workspace_ids", [])
                    )
                    and resource.source.metadata.get("binding_status") == "bound"
                    and resource.source.metadata.get("persistence_status") in {"pending_backup", "pending"}
                ]
                publish_retry = self.services.publish_generated_revision_ids(pending_publish_ids, identity)
            existing_adoption = self.storage.adoption(workspace.workspace_id) or {}
            adoption = self.storage.initialize_adoption(
                workspace,
                str(existing_adoption.get("adoption_boundary_at") or now_iso()),
                self.history_lookback_days,
            )
            inventory_ready = bool(
                adoption.get("source_inventory_revision")
                and adoption.get("history_inventory_status") == "closed"
            )
            task = self.storage.enqueue(
                workspace.workspace_id,
                "reconcile" if inventory_ready else "adoption",
                event.action,
                window_id_hash=window.window_id_hash,
                priority=(135 if event.action == "agent_window_long_silence_observed" else 125) if inventory_ready else 50,
            )
            queued.append(task.task_id)
            artifact_before_history = self._process_artifacts(identity, workspace, policies)
            processed = self._process_pending(identity, workspace, policies)
            artifact_after_history = self._process_artifacts(identity, workspace, policies)
            artifact_processing = merge_artifact_processing(artifact_before_history, artifact_after_history)

        pending = self.storage.pending_count(workspace.workspace_id)
        artifact_pending = self.artifact_inbox.pending_count(workspace.workspace_id)
        artifact_runnable = self.artifact_inbox.runnable_count(workspace.workspace_id)
        runnable = self.storage.runnable_count(workspace.workspace_id) + artifact_runnable
        any_pending = bool(pending or artifact_pending)
        self.storage.mark_windows(
            workspace.workspace_id,
            "pending" if any_pending else "idle",
            checkpoint=not any_pending and bool(processed or artifact_processing.get("processed")),
        )
        return {
            "status": "ok",
            "route_scope": self.route_scope,
            "route_action": (
                "reconcile_design_governance"
                if processed or artifact_processing.get("processed")
                else "mark_design_governance_candidate"
            ),
            "source_event": {"action": event.action, "source": event.source},
            "pipeline": [
                "ContextEvent",
                "SourceCollector",
                "MaterialBundle",
                "Detector",
                "RouteRule",
                "Ability",
                "ContextEffect",
                "EffectApplier",
            ],
            "queued_task_ids": queued,
            "processed_tasks": processed,
            "pending_tasks": pending,
            "runnable_tasks": runnable,
            "artifact_processing": artifact_processing,
            "artifact_pending_tasks": artifact_pending,
            "artifact_runnable_tasks": artifact_runnable,
            "recovery": recovery,
            "publish_retry": publish_retry,
            "does_not_persist_raw_transcript": True,
            "does_not_persist_raw_transcript_in_route_runtime": True,
            "hook_inbox_raw_text_is_local_and_bounded": True,
            "hook_inbox_retention": retention,
            "design_candidate_retention": candidate_retention,
            "does_not_persist_reasoning": True,
            "runtime_summary": {
                "tasks_queued": len(queued),
                "tasks_processed": len(processed),
                "resources_changed": sum(len(item.get("resource_ids", [])) for item in processed),
                "pending_tasks": pending,
                "runnable_tasks": runnable,
                "artifact_resources_changed": len(artifact_processing.get("resource_ids", [])),
                "artifact_pending_tasks": artifact_pending,
            },
        }

    def _process_artifacts(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        result = self.artifact_indexer.process_pending(identity, workspace, policies)
        publish = {"status": "not_requested"}
        revoke = {"status": "not_requested"}
        retry_publish_ids = [
            resource.resource_id
            for resource in self.state.list_resources()
            if resource.resource_type == "design_artifact"
            and resource.workspace_id == workspace.workspace_id
            and resource.status != "revoked"
            and resource.source.metadata.get("route_auto_publish_status") != "ok"
        ]
        retry_revoke_ids = [
            resource.resource_id
            for resource in self.state.list_resources()
            if resource.resource_type == "design_artifact"
            and resource.workspace_id == workspace.workspace_id
            and resource.status == "revoked"
            and resource.source.metadata.get("central_revoke_status") in {"pending", "failed"}
        ]
        publish_ids = sorted(set([*result.get("publish_resource_ids", []), *retry_publish_ids]))
        revoke_ids = sorted(set([*result.get("revoke_resource_ids", []), *retry_revoke_ids]))
        if publish_ids and self.services.publish_manifest_ids is not None:
            publish = self.services.publish_manifest_ids(publish_ids, identity)
        if revoke_ids and self.services.revoke_manifest_ids is not None:
            revoke = self.services.revoke_manifest_ids(revoke_ids, identity)
            revoked_ids = {
                str(item.get("resource_id", ""))
                for item in revoke.get("revoked", [])
                if isinstance(item, dict)
            }
            for resource_id in revoke_ids:
                resource = self.state.find_resource(resource_id)
                if resource is None:
                    continue
                resource.source.metadata["central_revoke_status"] = "confirmed" if resource_id in revoked_ids else "failed"
                resource.source.metadata["central_revoke_checked_at"] = now_iso()
                self.state.upsert_resource(resource)
        return {**result, "publish": publish, "revoke": revoke}

    def _process_pending(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        # Claim one task at a time so an adoption task can schedule source ranges and have the
        # first ranges consumed in this same background pass. A fixed claim snapshot forced every
        # new workspace to wait for another maintenance interval before any useful extraction.
        while len(results) < self.task_batch_size:
            claimed = self.storage.claim(workspace.workspace_id, 1)
            if not claimed:
                break
            task = claimed[0]
            try:
                result = self._process_task(task, identity, workspace, policies)
                if result.get("status") == "source_unavailable":
                    self.storage.mark_source_unavailable(task, str(result.get("reason", "source_unavailable")))
                else:
                    self.storage.complete(task, result)
                results.append({"task_id": task.task_id, "phase": task.phase, **result})
            except DesignThinkingLLMError as exc:
                self.storage.retry(task, str(exc))
                results.append({"task_id": task.task_id, "phase": task.phase, "status": "retryable", "reason": str(exc), "cursor_advanced": False})
            except Exception as exc:
                self.storage.retry(task, f"{type(exc).__name__}:{exc}")
                results.append({"task_id": task.task_id, "phase": task.phase, "status": "retryable", "reason": f"{type(exc).__name__}:{exc}", "cursor_advanced": False})
        return results

    def _process_task(
        self,
        task: GovernanceTask,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        if task.phase == "adoption":
            adoption_state = self.storage.adoption(workspace.workspace_id) or self.storage.initialize_adoption(
                workspace,
                now_iso(),
                self.history_lookback_days,
            )
            history_inventory = self.resolvers.inventory(
                workspace,
                history_since_at=str(adoption_state.get("history_window_start_at", "")),
            )
            inbox_sources, inbox_coverage = self.hook_inbox_resolver.inventory(workspace)
            inventory = combine_inventories(
                history_inventory,
                SourceInventory(inbox_sources, [inbox_coverage], ""),
            )
            artifact_capture = self._capture_inventory_artifacts(inventory, workspace)
            adoption = self.storage.save_inventory(workspace, inventory)
            self.storage.close_history_inventory(workspace.workspace_id)
            scheduled = self._schedule_ranges(workspace, adoption)
            self.storage.append_checkpoint(
                {
                    "checkpoint_id": stable_id("checkpoint", task.task_id),
                    "workspace_id": workspace.workspace_id,
                    "trigger_reason": task.reason,
                    "processing_phase": "adoption",
                    "source_inventory_revision": inventory.inventory_hash,
                    "coverage": [to_plain(item) for item in inventory.coverage],
                    "scheduled_task_count": scheduled,
                }
            )
            return {
                "status": "ok",
                "phase": "adoption",
                "sources": len(inventory.sources),
                "scheduled_tasks": scheduled,
                "artifact_capture": artifact_capture,
                "resource_ids": [],
            }
        if task.phase == "reconcile":
            adoption_state = self.storage.adoption(workspace.workspace_id)
            if self.storage.adoption(workspace.workspace_id) is None:
                adoption_state = self.storage.initialize_adoption(
                    workspace,
                    now_iso(),
                    self.history_lookback_days,
                )
            inbox_sources, inbox_coverage = self.hook_inbox_resolver.inventory(workspace)
            inventory = SourceInventory(
                sources=inbox_sources,
                coverage=[inbox_coverage],
                inventory_hash=sha256_text(
                    "\n".join(f"{item.source_id}:{item.end_cursor}:{item.modified_at_ns}" for item in inbox_sources)
                ),
            )
            adoption = self.storage.save_inventory(workspace, inventory, mark_unseen_missing=False)
            scheduled = self._schedule_ranges(workspace, adoption)
            return {
                "status": "ok",
                "phase": "reconcile",
                "sources": len(inventory.sources),
                "scheduled_tasks": scheduled,
                "history_inventory_reopened": False,
                "source_mode": "steady_state_hook_inbox",
                "resource_ids": [],
            }
        return self._govern_source_range(task, identity, workspace, policies)

    def _capture_inventory_artifacts(self, inventory: SourceInventory, workspace: WorkspaceRecord) -> dict[str, Any]:
        captured = 0
        duplicates = 0
        rejected = 0
        source_count = 0
        for source in inventory.sources:
            observations = list(source.metadata.pop("artifact_observations", []))
            if not observations:
                continue
            source_count += 1
            result = self.artifact_inbox.capture_observations(
                workspace,
                observations,
                default_agent_name=source.agent_name,
                default_provenance=f"{source.agent_name}_history",
                coverage="history_backfill_tool_headers_only",
            )
            captured += int(result.get("captured_count", 0) or 0)
            duplicates += int(result.get("duplicate_count", 0) or 0)
            rejected += int(result.get("rejected_count", 0) or 0)
        return {
            "status": "ok",
            "source_count": source_count,
            "captured_count": captured,
            "duplicate_count": duplicates,
            "rejected_count": rejected,
            "does_not_store_patch_content": True,
        }

    def _schedule_ranges(self, workspace: WorkspaceRecord, adoption: dict[str, Any]) -> int:
        scheduled = 0
        for source_id, source in adoption.get("sources", {}).items():
            if source.get("access_status", "readable_now") != "readable_now":
                continue
            last = int(source.get("last_processed_cursor", 0) or 0)
            bootstrap = int(source.get("bootstrap_end_cursor", 0) or 0)
            high = int(source.get("live_high_watermark", bootstrap) or bootstrap)
            if last < bootstrap:
                phase = "backfill"
                target = min(bootstrap, last + self.source_chunk_messages)
            elif last < high:
                phase = "incremental" if source.get("metadata", {}).get("source_kind") == "hook_inbox" else "catch_up"
                target = min(high, last + self.source_chunk_messages)
            else:
                continue
            self.storage.enqueue(
                workspace.workspace_id,
                phase,
                f"{phase}_source_range",
                source_id=source_id,
                cursor_from=last,
                cursor_to=target,
                priority=45 if phase == "backfill" else 130 if phase == "incremental" else 120,
            )
            scheduled += 1
        return scheduled

    def _govern_source_range(
        self,
        task: GovernanceTask,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        source = self.storage.source(workspace.workspace_id, task.source_id)
        if source is None:
            raise RuntimeError("history_source_missing")
        if source.access_status != "readable_now":
            self.storage.append_checkpoint(
                {
                    "checkpoint_id": stable_id("checkpoint", f"{task.task_id}:unavailable"),
                    "workspace_id": workspace.workspace_id,
                    "trigger_reason": task.reason,
                    "processing_phase": task.phase,
                    "input_cursor_from": task.cursor_from,
                    "input_cursor_to": task.cursor_to,
                    "affected_resource_ids": [],
                    "status": "source_unavailable",
                    "coverage": {"access_status": source.access_status, "unavailable_reason": source.unavailable_reason},
                }
            )
            return {
                "status": "source_unavailable",
                "phase": task.phase,
                "resource_ids": [],
                "reason": source.unavailable_reason or source.access_status,
                "cursor_advanced": False,
            }
        source_reader = self.hook_inbox_resolver if source.metadata.get("source_kind") == "hook_inbox" else self.resolvers
        chunk = source_reader.read_chunk(
            source,
            task.cursor_from,
            task.cursor_to,
            max_messages=self.source_chunk_messages,
            max_chars=max(8000, min(64000, policies.max_read_bytes * 2)),
        )
        if not chunk.messages:
            self.storage.advance_source(workspace.workspace_id, source.source_id, task.cursor_to, chunk.content_hash, task.phase)
            return {"status": "ok", "phase": task.phase, "resource_ids": [], "reason": "empty_range", "cursor_advanced": True}
        if self.storage.was_content_processed(chunk.content_hash):
            self.storage.advance_source(workspace.workspace_id, source.source_id, chunk.cursor_to, chunk.content_hash, task.phase)
            self.storage.append_checkpoint(
                {
                    "checkpoint_id": stable_id("checkpoint", f"{task.task_id}:{chunk.content_hash}"),
                    "workspace_id": workspace.workspace_id,
                    "trigger_reason": "cross_agent_content_hash_deduplicated",
                    "input_cursor_from": task.cursor_from,
                    "input_cursor_to": chunk.cursor_to,
                    "input_hash": chunk.content_hash,
                    "affected_resource_ids": [],
                    "status": "deduplicated",
                }
            )
            self._schedule_remainder(task, chunk.cursor_to)
            return {"status": "ok", "phase": task.phase, "resource_ids": [], "reason": "content_hash_deduplicated", "cursor_advanced": True}

        collector = DesignSourceCollector(self.state, self.storage)
        source_material = collector.collect(workspace, chunk, identity)
        materials = DesignMaterialBuilder().build(workspace, chunk, source_material)
        detection = DesignActivityDetector(self.llm).detect(materials)
        plans = DesignRouteRule().plan(detection, materials, identity, workspace)
        effects = DesignEvolutionAbility().effects(plans, detection, materials, identity, workspace, policies)
        applied = DesignEffectApplier(self.state, self.storage).apply(effects, identity, workspace, policies)
        self.storage.record_processed_hash(chunk.content_hash, source.source_id, task.cursor_from, chunk.cursor_to)
        self.storage.advance_source(workspace.workspace_id, source.source_id, chunk.cursor_to, chunk.content_hash, task.phase)
        self._schedule_remainder(task, chunk.cursor_to)
        publish = {"status": "not_requested"}
        if applied["publish_resource_ids"] and self.services.publish_generated_revision_ids is not None:
            publish = self.services.publish_generated_revision_ids(applied["publish_resource_ids"], identity)
        self.storage.append_checkpoint(
            {
                "checkpoint_id": stable_id("checkpoint", f"{task.task_id}:{chunk.content_hash}"),
                "window_id_hash": task.window_id_hash,
                "workspace_id": workspace.workspace_id,
                "trigger_reason": task.reason,
                "processing_phase": task.phase,
                "input_cursor_from": task.cursor_from,
                "input_cursor_to": chunk.cursor_to,
                "input_hash": chunk.content_hash,
                "affected_resource_ids": applied["resource_ids"],
                "unbound_candidate_ids": applied["unbound_candidate_ids"],
                "admission_states": sorted({item.binding_status for item in detection.admissions}),
                "artifact_ref_hashes": [sha256_text(value) for value in applied["artifact_refs"]],
                "status": "completed",
                "coverage": chunk.coverage,
            }
        )
        return {
            "status": "ok",
            "phase": task.phase,
            "resource_ids": applied["resource_ids"],
            "unbound_candidate_ids": applied["unbound_candidate_ids"],
            "publish": publish,
            "design_activity": detection.is_design_activity,
            "plans": [item.action for item in plans],
            "effects": applied["effect_counts"],
            "cursor_advanced": True,
        }

    def _schedule_remainder(self, task: GovernanceTask, actual_cursor_to: int) -> None:
        if actual_cursor_to < task.cursor_to:
            self.storage.enqueue(
                task.workspace_id,
                task.phase,
                "truncated_range_remainder",
                source_id=task.source_id,
                cursor_from=actual_cursor_to,
                cursor_to=task.cursor_to,
                priority=task.priority,
            )
            return
        adoption = self.storage.adoption(task.workspace_id) or {}
        self._schedule_ranges_for_source(task.workspace_id, task.source_id, adoption)

    def _schedule_ranges_for_source(self, workspace_id: str, source_id: str, adoption: dict[str, Any]) -> None:
        source = adoption.get("sources", {}).get(source_id, {})
        if source.get("access_status", "readable_now") != "readable_now":
            return
        last = int(source.get("last_processed_cursor", 0) or 0)
        bootstrap = int(source.get("bootstrap_end_cursor", 0) or 0)
        high = int(source.get("live_high_watermark", bootstrap) or bootstrap)
        if last >= high:
            return
        phase = (
            "backfill"
            if last < bootstrap
            else "incremental"
            if source.get("metadata", {}).get("source_kind") == "hook_inbox"
            else "catch_up"
        )
        target = min(bootstrap if phase == "backfill" else high, last + self.source_chunk_messages)
        self.storage.enqueue(
            workspace_id,
            phase,
            f"continue_{phase}",
            source_id=source_id,
            cursor_from=last,
            cursor_to=target,
            priority=45 if phase == "backfill" else 130 if phase == "incremental" else 120,
        )

    def _skipped(self, event: ContextEvent, reason: str, status: str = "skipped") -> dict[str, Any]:
        return {
            "status": status,
            "route_scope": self.route_scope,
            "source_event": event.action,
            "reason": reason,
            "runtime_summary": {"reason": reason},
        }


class DesignSourceCollector:
    def __init__(self, state: LocalState, storage: DesignThinkingStorage):
        self.state = state
        self.storage = storage

    def collect(self, workspace: WorkspaceRecord, chunk, identity: Identity) -> dict[str, Any]:
        notes: list[dict[str, Any]] = []
        for resource in self.state.list_resources():
            if (
                resource.resource_type != "design_evolution"
                or resource.owner_user_id != identity.user_id
                or resource.source.metadata.get("binding_status") != "bound"
                or resource.source.metadata.get("submission_mode")
                not in {"design_change_proposal", "central_canonical_revision"}
            ):
                continue
            revision = self.state.read_generated_revision(resource.resource_id)
            if revision is None:
                continue
            summary, evolution = split_design_content(revision.content)
            metadata = resource.source.metadata
            notes.append(
                {
                    "resource_id": resource.resource_id,
                    "subject": resource.title,
                    "summary": summary or resource.content_index.summary,
                    "evolution_text": evolution,
                    "revision": revision.revision,
                    "design_domain": str(metadata.get("design_domain", "")),
                    "object_kind": str(metadata.get("object_kind", "")),
                    "object_level": str(metadata.get("object_level", "")),
                    "standalone_value": str(metadata.get("standalone_value", "")),
                    "parent_object_key": str(metadata.get("parent_object_key", "")),
                    "object_key": str(metadata.get("design_object_key", "")),
                    "canonical_name": str(metadata.get("canonical_name", resource.title)),
                    "aliases": list(metadata.get("object_aliases", [])),
                    "governed_scope_type": str(metadata.get("governed_scope_type", "")),
                    "governed_scope_id": str(metadata.get("governed_scope_id", resource.workspace_id)),
                    "scope_relation": str(metadata.get("scope_relation", "existing_scope")),
                    "binding_basis": list(metadata.get("binding_basis", ["existing_note"])),
                    "binding_status": "bound",
                    "source_workspace_ids": list(metadata.get("source_workspace_ids", [])),
                    "proposal_only": metadata.get("submission_mode") == "design_change_proposal",
                }
            )
        artifact_hints = [
            hint
            for window in self.storage.windows_for_workspace(workspace.workspace_id)
            for hint in window.related_artifact_hints
        ]
        for resource in self.state.list_resources():
            if (
                resource.resource_type != "design_artifact"
                or resource.workspace_id != workspace.workspace_id
                or resource.status == "revoked"
                or resource.source.metadata.get("binding_status") != "bound"
            ):
                continue
            artifact_hints.append(
                {
                    "relative_path": resource.source.relative_path,
                    "resource_id": resource.resource_id,
                    "content_hash": resource.source.last_known_hash,
                    "design_domain": resource.source.metadata.get("design_domain", ""),
                    "object_kind": resource.source.metadata.get("object_kind", ""),
                    "design_object_key": resource.source.metadata.get("design_object_key", ""),
                    "canonical_name": resource.source.metadata.get("canonical_name", resource.title),
                    "module_terms": resource.source.metadata.get("module_terms", []),
                    "document_role": resource.source.metadata.get("document_role", "unknown"),
                    "lifecycle_state": resource.source.metadata.get("lifecycle_state", "unknown"),
                    "binding_status": "bound",
                    "governed_artifact": True,
                }
            )
        member_data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "artifact-members.json",
            {"members": {}},
        )
        for member in member_data.get("members", {}).values():
            if member.get("workspace_id") != workspace.workspace_id or member.get("status") != "active":
                continue
            artifact_hints.append(
                {
                    "relative_path": member.get("relative_path", ""),
                    "content_hash": member.get("content_hash", ""),
                    "design_domain": member.get("design_domain", ""),
                    "object_kind": member.get("object_kind", ""),
                    "object_level": "child_detail",
                    "standalone_value": "insufficient",
                    "parent_object_key": member.get("parent_object_key", ""),
                    "design_object_key": member.get("design_object_key", ""),
                    "canonical_name": member.get("canonical_name", ""),
                    "module_terms": member.get("module_terms", []),
                    "document_role": member.get("document_role", "unknown"),
                    "lifecycle_state": member.get("lifecycle_state", "unknown"),
                    "binding_status": "bound",
                    "artifact_member": True,
                    "governed_artifact": True,
                }
            )
        artifact_hints = list({
            str(item.get("relative_path", "")): item
            for item in artifact_hints
            if item.get("relative_path")
        }.values())
        chunk_text = chunk.text.casefold()
        notes.sort(
            key=lambda item: (
                str(item.get("subject", "")).casefold() in chunk_text,
                workspace.workspace_id in item.get("source_workspace_ids", []),
                int(item.get("revision", 0)),
            ),
            reverse=True,
        )
        low_confidence_data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "candidates.json",
            {"candidates": {}},
        )
        unbound_data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "unbound-candidates.json",
            {"candidates": {}},
        )
        repo_fingerprint = repo_fingerprint_for_path(Path(workspace.root_path))
        scope_candidates: list[dict[str, Any]] = [
            {
                "scope_type": "project",
                "scope_id": workspace.workspace_id,
                "display_name": workspace.display_name,
                "aliases": [workspace.display_name, Path(workspace.root_path).name],
                "source_workspace_id": workspace.workspace_id,
                "binding_evidence_refs": [
                    f"artifact:{item['relative_path']}"
                    for item in artifact_hints
                    if item.get("governed_artifact")
                ][:50],
                "workspace_identity_is_provenance_only": True,
            }
        ]
        seen_scopes = {("project", workspace.workspace_id)}
        for note in notes:
            key = (str(note.get("governed_scope_type", "")), str(note.get("governed_scope_id", "")))
            if not all(key) or key in seen_scopes:
                continue
            seen_scopes.add(key)
            scope_candidates.append(
                {
                    "scope_type": key[0],
                    "scope_id": key[1],
                    "display_name": str(note.get("canonical_name", "")),
                    "aliases": list(note.get("aliases", [])),
                    "source_workspace_id": "",
                    "binding_evidence_refs": [f"existing_note:{note['resource_id']}"],
                }
            )
        return {
            "source_ref": {
                "source_type": "chat_window_delta",
                "source_id": chunk.source.source_id,
                "cursor_from": chunk.cursor_from,
                "cursor_to": chunk.cursor_to,
            },
            "existing_notes": notes,
            "artifact_hints": artifact_hints,
            "coverage": chunk.coverage,
            "pending_candidates": [
                *[
                    item
                    for item in unbound_data.get("candidates", {}).values()
                    if not item.get("owner_user_id") or item.get("owner_user_id") == identity.user_id
                ],
                *[
                    item
                    for item in low_confidence_data.get("candidates", {}).values()
                    if not item.get("owner_user_id") or item.get("owner_user_id") == identity.user_id
                ],
            ],
            "source_binding": {
                "source_workspace_id": workspace.workspace_id,
                "workspace_display_name": workspace.display_name,
                "source_id": chunk.source.source_id,
                "agent_name": chunk.source.agent_name,
                "source_binding_evidence": list(chunk.source.binding_evidence),
                "repo_fingerprint": repo_fingerprint,
                "does_not_imply_governed_scope": True,
            },
            "governed_scope_candidates": scope_candidates,
        }


class DesignMaterialBuilder:
    def build(self, workspace: WorkspaceRecord, chunk, collected: dict[str, Any]) -> DesignMaterialBundle:
        return DesignMaterialBundle(
            workspace_id=workspace.workspace_id,
            chunks=[chunk],
            existing_notes=collected["existing_notes"],
            artifact_hints=collected["artifact_hints"],
            coverage=collected["coverage"],
            pending_candidates=collected.get("pending_candidates", []),
            source_binding=collected.get("source_binding", {}),
            governed_scope_candidates=collected.get("governed_scope_candidates", []),
        )


class DesignActivityDetector:
    def __init__(self, llm: DesignThinkingLLM):
        self.llm = llm

    def detect(self, materials: DesignMaterialBundle) -> DesignDetection:
        return self.llm.analyze(materials)


class DesignRouteRule:
    def plan(
        self,
        detection: DesignDetection,
        materials: DesignMaterialBundle,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> list[DesignPlan]:
        if not detection.admissions:
            return [DesignPlan(stable_id("plan", f"negative:{materials.chunks[0].content_hash}"), "write_negative_cache")]
        plans: list[DesignPlan] = []
        notes_by_object = {item.object_key: item for item in detection.notes}
        for admission in detection.admissions:
            if admission.binding_status == "rejected":
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"rejected:{admission.canonical_name}:{materials.chunks[0].content_hash}"),
                        "reject_non_persistent_candidate",
                        candidate=admission,
                    )
                )
                continue
            if admission.binding_status == "unbound":
                plans.append(
                    DesignPlan(
                        stable_unbound_candidate_id(identity.user_id, admission.design_domain, admission.object_key),
                        "retain_unbound_design_candidate",
                        candidate=admission,
                    )
                )
                continue
            if admission.confidence < 0.55:
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"candidate:{admission.object_key}:{materials.chunks[0].content_hash}"),
                        "retain_low_confidence_candidate",
                        candidate=admission,
                    )
                )
                continue
            if admission.standalone_value != "high" or admission.object_level == "child_detail":
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"child:{admission.object_key}:{materials.chunks[0].content_hash}"),
                        "reject_non_persistent_candidate",
                        candidate=admission,
                    )
                )
                continue
            candidate = notes_by_object.get(admission.object_key)
            if candidate is None:
                raise DesignThinkingLLMError("admitted_design_object_missing_note")
            if candidate.confidence < 0.55:
                plans.append(
                    DesignPlan(
                        stable_id("plan", f"candidate:{candidate.object_key}:{materials.chunks[0].content_hash}"),
                        "retain_low_confidence_candidate",
                        candidate=admission,
                    )
                )
                continue
            resource_id = candidate.matched_resource_id or stable_design_resource_id(
                identity.user_id,
                candidate.governed_scope_type,
                candidate.governed_scope_id,
                candidate.design_domain,
                candidate.object_key,
            )
            plans.append(
                DesignPlan(
                    stable_id("plan", f"upsert:{resource_id}:{materials.chunks[0].content_hash}"),
                    "update_design_note" if candidate.matched_resource_id else "create_design_note",
                    candidate=candidate,
                    resource_id=resource_id,
                )
            )
        return plans


class DesignEvolutionAbility:
    def effects(
        self,
        plans: list[DesignPlan],
        detection: DesignDetection,
        materials: DesignMaterialBundle,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> list[DesignEffect]:
        effects: list[DesignEffect] = []
        for plan in plans:
            if plan.action == "write_negative_cache":
                effects.append(DesignEffect("WriteDesignNegativeCache", {"input_hash": materials.chunks[0].content_hash, "reason": detection.reason or "not_design_activity"}))
            elif plan.action == "reject_non_persistent_candidate" and isinstance(plan.candidate, DesignObjectCandidate):
                effects.append(
                    DesignEffect(
                        "WriteDesignNegativeCache",
                        {
                            "input_hash": materials.chunks[0].content_hash,
                            "reason": plan.candidate.rejection_reason or detection.reason or "non_persistent_design_object",
                            "object_key": plan.candidate.object_key,
                            "canonical_name": plan.candidate.canonical_name,
                            "admission_state": "rejected",
                        },
                    )
                )
            elif plan.action == "retain_unbound_design_candidate" and isinstance(plan.candidate, DesignObjectCandidate):
                effects.append(
                    DesignEffect(
                        "RetainUnboundDesignCandidate",
                        {
                            "candidate_id": plan.plan_id,
                            "owner_user_id": identity.user_id,
                            **to_plain(plan.candidate),
                            "input_hash": materials.chunks[0].content_hash,
                            "source_hashes": [chunk.content_hash for chunk in materials.chunks],
                            "source_window_hashes": [chunk.source.source_id for chunk in materials.chunks],
                            "source_workspace_ids": [materials.workspace_id],
                        },
                    )
                )
            elif plan.action == "retain_low_confidence_candidate" and isinstance(plan.candidate, DesignObjectCandidate):
                effects.append(
                    DesignEffect(
                        "RetainDesignCandidate",
                        {
                            "candidate_id": plan.plan_id,
                            "owner_user_id": identity.user_id,
                            **to_plain(plan.candidate),
                            "input_hash": materials.chunks[0].content_hash,
                            "source_workspace_ids": [materials.workspace_id],
                        },
                    )
                )
            elif isinstance(plan.candidate, DesignNoteCandidate):
                effects.append(
                    DesignEffect(
                        "UpsertDesignEvolutionNote",
                        {
                            "resource_id": plan.resource_id,
                            "candidate": to_plain(plan.candidate),
                            "source_hashes": [chunk.content_hash for chunk in materials.chunks],
                            "source_window_hashes": [chunk.source.source_id for chunk in materials.chunks],
                            "source_workspace_ids": [materials.workspace_id],
                            "coverage": materials.coverage,
                        },
                    )
                )
        return effects


class DesignEffectApplier:
    def __init__(self, state: LocalState, storage: DesignThinkingStorage):
        self.state = state
        self.storage = storage

    def apply(
        self,
        effects: list[DesignEffect],
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        resource_ids: list[str] = []
        publish_ids: list[str] = []
        artifact_refs: list[str] = []
        unbound_candidate_ids: list[str] = []
        counts: dict[str, int] = {}
        for effect in effects:
            counts[effect.effect_type] = counts.get(effect.effect_type, 0) + 1
            if effect.effect_type == "WriteDesignNegativeCache":
                self._negative_cache(effect.payload)
            elif effect.effect_type == "RetainDesignCandidate":
                self._retain_candidate(effect.payload)
            elif effect.effect_type == "RetainUnboundDesignCandidate":
                unbound_candidate_ids.append(self._retain_unbound_candidate(effect.payload))
            elif effect.effect_type == "UpsertDesignEvolutionNote":
                result = self._upsert_note(effect.payload, identity, workspace, policies)
                if result.get("changed"):
                    resource_ids.append(result["resource_id"])
                    artifact_refs.extend(result.get("artifact_refs", []))
                    if result.get("queue_publish"):
                        publish_ids.append(result["resource_id"])
        return {
            "resource_ids": sorted(set(resource_ids)),
            "publish_resource_ids": sorted(set(publish_ids)),
            "artifact_refs": sorted(set(artifact_refs)),
            "unbound_candidate_ids": sorted(set(unbound_candidate_ids)),
            "effect_counts": counts,
        }

    def _upsert_note(
        self,
        payload: dict[str, Any],
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        resource_id = str(payload["resource_id"])
        candidate = payload["candidate"]
        if (
            candidate.get("binding_status") != "bound"
            or candidate.get("design_domain") not in {"product", "technology", "art"}
            or not candidate.get("object_key")
            or candidate.get("governed_scope_type") not in {"project", "product"}
            or not candidate.get("governed_scope_id")
            or candidate.get("scope_relation") not in {"current_scope", "existing_scope"}
            or not candidate.get("binding_basis")
            or not candidate.get("binding_evidence_refs")
        ):
            raise ValueError("formal_design_note_requires_bound_persistent_object")
        content = render_design_content(candidate["subject"], candidate["summary"], candidate["evolution_text"])
        content_hash = sha256_text(content)
        latest = self.state.read_generated_revision(resource_id)
        existing = self.state.find_resource(resource_id)
        content_changed = latest is None or latest.content_hash != content_hash
        if content_changed:
            revision_number = (latest.revision + 1) if latest else 1
            revision = GeneratedContentRevision(
                resource_id=resource_id,
                revision=revision_number,
                parent_revision=latest.revision if latest else 0,
                base_content_hash=latest.content_hash if latest else "",
                content=content,
                content_hash=content_hash,
                governance_run_id=stable_id("governance", f"{resource_id}:{revision_number}:{content_hash}"),
                source_hashes=list(payload.get("source_hashes", [])),
                artifact_refs=list(candidate.get("artifact_refs", [])),
                coverage=dict(payload.get("coverage", {})),
            )
            self.state.persist_generated_revision(revision)
        else:
            assert latest is not None
            revision_number = latest.revision
            revision = latest
        governed_scope_type = str(candidate["governed_scope_type"])
        governed_scope_id = str(candidate["governed_scope_id"])
        principals = [f"user:{identity.user_id}"]
        shared = bool(policies.share_enabled and governed_scope_type == "project")
        if shared:
            principals.append(f"workspace:{governed_scope_id}")
        previous_persistence = str(existing.source.metadata.get("persistence_status", "")) if existing else ""
        persistence = (
            "pending_backup"
            if policies.upload_enabled and policies.team_broker_enabled and (content_changed or previous_persistence != "centrally_persisted")
            else "centrally_persisted"
            if policies.upload_enabled and policies.team_broker_enabled
            else "local_only"
        )
        tags = dedupe_strings([*candidate.get("tags", []), "design-evolution", *candidate.get("module_terms", [])], 20)
        intents = dedupe_strings(
            [*candidate.get("intents", []), "当前方案", "设计原因", "模块改动原因"],
            12,
        )
        artifact_list = dedupe_strings(
            [
                *(list(existing.source.metadata.get("artifact_refs", [])) if existing else []),
                *candidate.get("artifact_refs", []),
            ],
            50,
        )
        artifact_members = self._artifact_members_for_refs(artifact_list, workspace.workspace_id)
        source_window_hashes = dedupe_strings(
            [
                *(list(existing.source.metadata.get("source_window_hashes", [])) if existing else []),
                *list(payload.get("source_window_hashes", [])),
            ],
            100,
        )
        source_workspace_ids = dedupe_strings(
            [
                *(list(existing.source.metadata.get("source_workspace_ids", [])) if existing else []),
                *list(payload.get("source_workspace_ids", [])),
            ],
            50,
        )
        binding_evidence_hashes = dedupe_strings(
            [
                *(list(existing.source.metadata.get("binding_evidence_hashes", [])) if existing else []),
                *[sha256_text(value) for value in candidate.get("binding_evidence_refs", [])],
            ],
            50,
        )
        object_aliases = dedupe_strings(
            [
                *(list(existing.source.metadata.get("object_aliases", [])) if existing else []),
                *candidate.get("aliases", []),
            ],
            20,
        )
        coverage = dict(payload.get("coverage", {}))
        evidence_window_start = str(coverage.get("evidence_window_start", ""))
        evidence_window_end = str(coverage.get("evidence_window_end", ""))
        preserved_central_metadata = {
            key: value
            for key, value in (existing.source.metadata.items() if existing and not content_changed else [])
            if key.startswith("central_")
        }
        resource = ResourceManifest(
            resource_id=resource_id,
            resource_type="design_evolution",
            title=candidate["subject"],
            description=compact_text(candidate["summary"], 280),
            owner_user_id=identity.user_id,
            space="workspace" if shared else "personal",
            workspace_id=governed_scope_id if governed_scope_type == "project" else "",
            visibility="workspace" if shared else "private",
            source=ResourceSource(
                source_type="generated_route_asset",
                locator="",
                path_display="Design Evolution Note",
                repo_fingerprint="",
                relative_path="",
                last_known_hash=content_hash,
                metadata={
                    **preserved_central_metadata,
                    "route_scope": "design_thinking",
                    "design_domain": candidate["design_domain"],
                    "object_kind": candidate["object_kind"],
                    "design_object_key": candidate["object_key"],
                    "canonical_name": candidate["canonical_name"],
                    "object_aliases": object_aliases,
                    "governed_scope_type": governed_scope_type,
                    "governed_scope_id": governed_scope_id,
                    "scope_relation": candidate.get("scope_relation", ""),
                    "binding_basis": dedupe_strings(candidate.get("binding_basis", []), 8),
                    "binding_status": "bound",
                    "binding_evidence_hashes": binding_evidence_hashes,
                    "source_workspace_ids": source_workspace_ids,
                    "persistence_reason": compact_text(candidate.get("persistence_reason", ""), 600),
                    "design_value_summary": compact_text(candidate.get("design_value_summary", ""), 800),
                    "object_level": candidate.get("object_level", ""),
                    "standalone_value": candidate.get("standalone_value", ""),
                    "parent_object_key": candidate.get("parent_object_key", ""),
                    "submission_mode": "design_change_proposal",
                    "proposal_schema_version": "design_change_proposal.v1",
                    "proposal_id": stable_id(
                        "design_proposal",
                        f"{resource_id}:{revision_number}:{content_hash}:{':'.join(payload.get('source_hashes', []))}",
                    ),
                    "revision": revision_number,
                    "parent_revision": revision.parent_revision,
                    "base_content_hash": revision.base_content_hash,
                    "latest_content_ref": f"generated:{resource_id}:latest",
                    "persistence_status": persistence,
                    "source_window_hashes": source_window_hashes,
                    "artifact_refs": artifact_list,
                    "artifact_members": artifact_members,
                    "module_terms": dedupe_strings(candidate.get("module_terms", []), 30),
                    "evolution_excerpt": compact_text(candidate["evolution_text"], 480),
                    "evidence_window_start": evidence_window_start,
                    "evidence_window_end": evidence_window_end,
                    "last_evidence_at": evidence_window_end,
                    "history_since_at": str(coverage.get("history_since_at", "")),
                    "source_projection_version": str(coverage.get("projection_version", "")),
                    "raw_transcript_included": False,
                    "reasoning_included": False,
                },
            ),
            content_strategy=ContentStrategy(
                mode="snapshot_authorized",
                snapshot_policy="full_snapshot",
                max_bytes=max(262144, len(content.encode("utf-8")) + 1024),
                allowed_load_modes=["summary", "search", "line_range", "full_text"],
            ),
            access=AccessPolicy(
                discover=principals[:],
                read=principals[:],
                publish_state="shared" if shared else "private",
                permission_hint="owner and authorized workspace" if shared else "owner only",
            ),
            content_index=ContentIndex(
                summary=candidate["summary"],
                tags=tags,
                intents=intents,
                examples=[
                    f"当前 {candidate['subject']} 方案是怎么样的？",
                    f"当前 {candidate['subject']} 方案为什么这么设计？",
                ],
            ),
            quality=ResourceQuality(confidence=float(candidate.get("confidence", 0.0)), review_state="auto"),
            status="shared" if shared else "private",
            created_at=existing.created_at if existing else now_iso(),
            updated_at=now_iso(),
        )
        manifest_changed = (
            existing is None
            or existing.source.last_known_hash != content_hash
            or existing.title != resource.title
            or existing.access.discover != resource.access.discover
            or existing.access.read != resource.access.read
            or existing.source.metadata.get("source_window_hashes", []) != source_window_hashes
            or existing.source.metadata.get("source_workspace_ids", []) != source_workspace_ids
            or existing.source.metadata.get("binding_evidence_hashes", []) != binding_evidence_hashes
            or existing.source.metadata.get("design_domain", "") != candidate["design_domain"]
            or existing.source.metadata.get("object_kind", "") != candidate["object_kind"]
            or existing.source.metadata.get("design_object_key", "") != candidate["object_key"]
            or existing.source.metadata.get("canonical_name", "") != candidate["canonical_name"]
            or existing.source.metadata.get("object_aliases", []) != object_aliases
            or existing.source.metadata.get("governed_scope_type", "") != governed_scope_type
            or existing.source.metadata.get("governed_scope_id", "") != governed_scope_id
            or existing.source.metadata.get("artifact_refs", []) != artifact_list
            or existing.source.metadata.get("artifact_members", []) != artifact_members
            or existing.source.metadata.get("persistence_status", "") != persistence
            or existing.source.metadata.get("last_evidence_at", "") != evidence_window_end
            or existing.source.metadata.get("history_since_at", "") != str(coverage.get("history_since_at", ""))
        )
        self.state.upsert_resource(resource)
        should_publish = bool(policies.upload_enabled and policies.team_broker_enabled and (content_changed or manifest_changed))
        if should_publish:
            self.storage.queue_publish(resource_id, revision_number, content_hash)
            self.storage.queue_route_hint(resource)
        self.storage.update_local_index(resource)
        self._remove_candidates_for_object(candidate["object_key"], candidate.get("matched_candidate_id", ""))
        return {
            "changed": content_changed or manifest_changed,
            "resource_id": resource_id,
            "artifact_refs": artifact_list,
            "queue_publish": should_publish,
        }

    def _artifact_members_for_refs(self, refs: list[str], workspace_id: str) -> list[dict[str, Any]]:
        by_path: dict[str, dict[str, Any]] = {}
        data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "artifact-members.json",
            {"members": {}},
        )
        for member in data.get("members", {}).values():
            relative = str(member.get("relative_path", ""))
            if member.get("workspace_id") != workspace_id or member.get("status") != "active" or relative not in refs:
                continue
            by_path[relative] = {
                "relative_path": relative,
                "content_hash": member.get("content_hash", ""),
                "title": member.get("title", ""),
                "document_role": member.get("document_role", "unknown"),
                "module_terms": member.get("module_terms", []),
                "parent_object_key": member.get("parent_object_key", ""),
            }
        for resource in self.state.list_resources():
            relative = resource.source.relative_path
            if (
                resource.resource_type != "design_artifact"
                or resource.workspace_id != workspace_id
                or resource.status == "revoked"
                or relative not in refs
            ):
                continue
            by_path[relative] = {
                "relative_path": relative,
                "content_hash": resource.source.last_known_hash,
                "title": resource.title,
                "document_role": resource.source.metadata.get("document_role", "unknown"),
                "module_terms": resource.source.metadata.get("module_terms", []),
                "parent_object_key": resource.source.metadata.get("parent_object_key", ""),
            }
        return [by_path[key] for key in sorted(by_path)][:50]

    def _negative_cache(self, payload: dict[str, Any]) -> None:
        path = self.state.paths.cache / "design-thinking" / "negative-cache.json"
        data = self.state.store.read_json(path, {"items": {}})
        items = dict(data.get("items", {}))
        cache_key = (
            stable_id("negative", f"{payload['input_hash']}:{payload.get('object_key', '')}")
            if payload.get("object_key")
            else str(payload["input_hash"])
        )
        items[cache_key] = {
            "input_hash": payload["input_hash"],
            "reason": payload.get("reason", "not_design_activity"),
            "object_key": payload.get("object_key", ""),
            "canonical_name": payload.get("canonical_name", ""),
            "admission_state": payload.get("admission_state", "rejected"),
            "route_scope": "design_thinking",
            "updated_at": now_iso(),
            "raw_text_persisted": False,
        }
        self.state.store.write_json(path, {"updated_at": now_iso(), "items": items})

    def _retain_candidate(self, payload: dict[str, Any]) -> None:
        path = self.state.paths.runtime_design_thinking / "candidates.json"
        data = self.state.store.read_json(path, {"candidates": {}})
        candidates = dict(data.get("candidates", {}))
        candidates[str(payload["candidate_id"])] = {**payload, "updated_at": now_iso(), "raw_transcript_persisted": False}
        self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": candidates})

    def _retain_unbound_candidate(self, payload: dict[str, Any]) -> str:
        path = self.state.paths.runtime_design_thinking / "unbound-candidates.json"
        data = self.state.store.read_json(path, {"candidates": {}})
        candidates = dict(data.get("candidates", {}))
        candidate_id = str(payload["candidate_id"])
        existing = dict(candidates.get(candidate_id, {}))
        candidates[candidate_id] = {
            "candidate_id": candidate_id,
            "owner_user_id": payload.get("owner_user_id", ""),
            "binding_status": "unbound",
            "scope_relation": payload.get("scope_relation", "unspecified"),
            "binding_basis": [],
            "design_domain": payload.get("design_domain", ""),
            "object_kind": payload.get("object_kind", ""),
            "object_level": payload.get("object_level", ""),
            "standalone_value": payload.get("standalone_value", ""),
            "parent_object_key": payload.get("parent_object_key", ""),
            "object_key": payload.get("object_key", ""),
            "canonical_name": payload.get("canonical_name", ""),
            "aliases": dedupe_strings([*existing.get("aliases", []), *payload.get("aliases", [])], 12),
            "persistence_reason": payload.get("persistence_reason", ""),
            "design_value_summary": payload.get("design_value_summary", ""),
            "missing_binding_evidence": payload.get("missing_binding_evidence", ""),
            "matched_candidate_id": payload.get("matched_candidate_id", ""),
            "confidence": payload.get("confidence", 0.0),
            "binding_evidence_refs": [],
            "artifact_refs": dedupe_strings([*existing.get("artifact_refs", []), *payload.get("artifact_refs", [])], 50),
            "source_hashes": dedupe_strings([*existing.get("source_hashes", []), *payload.get("source_hashes", [])], 100),
            "source_window_hashes": dedupe_strings(
                [*existing.get("source_window_hashes", []), *payload.get("source_window_hashes", [])],
                100,
            ),
            "source_workspace_ids": dedupe_strings(
                [*existing.get("source_workspace_ids", []), *payload.get("source_workspace_ids", [])],
                50,
            ),
            "input_hash": payload.get("input_hash", ""),
            "first_seen_at": existing.get("first_seen_at") or now_iso(),
            "last_seen_at": now_iso(),
            "times_seen": int(existing.get("times_seen", 0) or 0) + 1,
            "raw_transcript_persisted": False,
            "central_publish_allowed": False,
        }
        self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": candidates})
        return candidate_id

    def _remove_candidates_for_object(self, object_key: str, matched_candidate_id: str = "") -> None:
        normalized = " ".join(str(object_key).casefold().split())
        for name in ("candidates.json", "unbound-candidates.json"):
            path = self.state.paths.runtime_design_thinking / name
            data = self.state.store.read_json(path, {"candidates": {}})
            before = dict(data.get("candidates", {}))
            candidates = {
                key: value
                for key, value in before.items()
                if key != matched_candidate_id
                and " ".join(str(value.get("object_key", "")).casefold().split()) != normalized
            }
            if len(candidates) != len(before):
                self.state.store.write_json(path, {"updated_at": now_iso(), "candidates": candidates})


def render_design_content(subject: str, summary: str, evolution_text: str) -> str:
    return f"# {subject.strip()}\n\n## 当前摘要\n\n{summary.strip()}\n\n## 演进过程\n\n{evolution_text.strip()}\n"


def split_design_content(content: str) -> tuple[str, str]:
    summary_match = re.search(r"##\s*当前摘要\s*\n+(.*?)(?=\n##\s*演进过程|\Z)", content, re.S)
    evolution_match = re.search(r"##\s*演进过程\s*\n+(.*)\Z", content, re.S)
    return (
        summary_match.group(1).strip() if summary_match else "",
        evolution_match.group(1).strip() if evolution_match else "",
    )


def stable_design_resource_id(
    owner_user_id: str,
    governed_scope_type: str,
    governed_scope_id: str,
    design_domain: str,
    object_key: str,
) -> str:
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", "-", object_key.casefold()).strip("-_")
    return stable_id(
        "res",
        f"design_evolution:{owner_user_id}:{governed_scope_type}:{governed_scope_id}:{design_domain}:{normalized}",
    )


def stable_unbound_candidate_id(owner_user_id: str, design_domain: str, object_key: str) -> str:
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", "-", object_key.casefold()).strip("-_")
    return stable_id("design_candidate", f"{owner_user_id}:{design_domain}:{normalized}")


def dedupe_strings(values: list[Any], limit: int) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = " ".join(str(value).strip().split())
        if not cleaned or cleaned.casefold() in seen:
            continue
        seen.add(cleaned.casefold())
        result.append(cleaned[:500])
        if len(result) >= limit:
            break
    return result


def compact_text(value: str, limit: int) -> str:
    normalized = " ".join(str(value).split())
    return normalized if len(normalized) <= limit else normalized[: limit - 1].rstrip() + "…"
