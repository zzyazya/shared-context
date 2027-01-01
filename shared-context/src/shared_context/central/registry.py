from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
import os
import re
import shutil
import sqlite3
import threading
import time
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    MaintenanceJob,
    ProjectMaintainer,
    ProjectRecord,
    ResourceQuality,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from .steward_llm import (
    CentralStewardLLMError,
    central_search_rerank_json,
    central_search_rerank_mode,
    central_steward_json,
)
from ..contracts.policy import (
    can_discover,
    can_read,
    discover_principals,
    governed_project_ids,
)
from ..contracts.hybrid_search import (
    expand_query_terms,
    hybrid_text_score,
)
from ..contracts.query import (
    SEARCH_DOCUMENT_MAX_TERMS,
    SEARCH_QUERY_MAX_TERMS,
    bounded_search_query_terms,
    sparse_search_document_terms,
    validate_search_query,
)
from ..contracts.risk import blocks_full_read_for_risks, central_risk_flags, requires_confirmation_for_risks, risk_score_penalty, string_list
from ..contracts.serde import maintenance_job_from_dict, manifest_from_dict
from ..contracts.selectors import exact_resource_selector
from ..contracts.storage import JsonStore, process_file_lock
from ..contracts.utils import (
    now_iso,
    safe_name,
    sha256_file,
    sha256_text,
    stable_id,
    to_plain,
)

CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE = 0.45
CENTRAL_STEWARD_SCHEMA_VERSION = "central_steward.v2"
CENTRAL_STEWARD_MAX_RELATED_RESOURCES = 12
CENTRAL_STEWARD_BATCH_SIZE = 8
CENTRAL_STEWARD_MAX_LIST_ITEMS = 12
CENTRAL_STEWARD_RETRY_BASE_SECONDS = 30
CENTRAL_STEWARD_RETRY_MAX_SECONDS = 3600
CENTRAL_STEWARD_RETRY_JOB_TYPE = "central_steward_retry_classification"
CENTRAL_STEWARD_RISK_REVIEW_JOB_TYPE = "central_steward_risk_review"
CENTRAL_STEWARD_MERGE_PROPOSAL_JOB_TYPE = "central_steward_merge_proposal"
CENTRAL_STEWARD_OFFICIAL_CANDIDATE_JOB_TYPE = "central_steward_official_resource_candidate"
CENTRAL_ASSET_IDENTITY_CONFLICT_JOB_TYPE = "central_asset_identity_conflict"
CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION = "central_asset_identity.v1"
CENTRAL_SEARCH_SCHEMA_VERSION = "central_search.v9"
CENTRAL_SEARCH_RERANK_CANDIDATE_LIMIT = 30
CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT = 240
CENTRAL_SEARCH_INDEX_KIND = CENTRAL_SEARCH_SCHEMA_VERSION
CENTRAL_SEARCH_ACL_INDEX_FILENAME = "acl_search.sqlite3"
CENTRAL_USER_INSPECT_SCHEMA_VERSION = "central_user_inspect.v1"
CENTRAL_USER_INSPECT_CANDIDATE_BUDGET = 240
CENTRAL_SEARCH_QUERY_HINTS_SCHEMA_VERSION = "central_search_query_hints.v1"
CENTRAL_SEARCH_QUERY_HINTS_MAX_BYTES = 16 * 1024 * 1024
CENTRAL_SEARCH_AUTHORITY_READ_LOCK_TIMEOUT_SECONDS = 0.25


def central_steward_batch_size() -> int:
    raw = os.environ.get("SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE", "").strip()
    if not raw:
        return CENTRAL_STEWARD_BATCH_SIZE
    try:
        return max(1, min(20, int(raw)))
    except ValueError:
        return CENTRAL_STEWARD_BATCH_SIZE


CENTRAL_STEWARD_DECISION_SCHEMA: dict[str, Any] = {
    "type": "object",
    "required": ["summary", "view_route", "reason", "confidence"],
    "properties": {
        "schema_version": {"type": "string"},
        "summary": {"type": "string", "minLength": 1},
        "tags": {"type": "array", "items": {"type": "string"}},
        "intents": {"type": "array", "items": {"type": "string"}},
        "examples": {"type": "array", "items": {"type": "string"}},
        "view_route": {"type": "string", "enum": ["projects", "users", "capabilities"]},
        "reason": {"type": "string", "minLength": 1},
        "recommend_reason": {"type": "string"},
        "applicability": {"type": "array", "items": {"type": "string"}},
        "anti_applicability": {"type": "array", "items": {"type": "string"}},
        "risk_flags": {"type": "array", "items": {"type": "string"}},
        "confidence": {"type": "number", "minimum": 0, "maximum": 1},
        "maintenance_actions": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["action_type", "reason"],
                "properties": {
                    "action_type": {"type": "string", "enum": ["review", "merge", "deprecate", "refresh", "promote", "split", "owner_confirm"]},
                    "reason": {"type": "string", "minLength": 1},
                    "priority": {"type": "string", "enum": ["low", "normal", "high"]},
                },
            },
        },
        "duplicate_hint": {
            "type": "object",
            "required": ["resource_ids", "reason"],
            "properties": {
                "resource_ids": {"type": "array", "items": {"type": "string"}, "minItems": 1},
                "confidence": {"type": "number", "minimum": 0, "maximum": 1},
                "reason": {"type": "string", "minLength": 1},
            },
        },
    },
}


class CentralRegistry:
    """Team Broker 的中央服文件视图。

    该类只保存 Manifest、项目/用户/能力视图、索引、时间线和
    必要摘要，不保存项目源文件或同事本机正文。
    """

    def __init__(self, store: JsonStore):
        self.store = store
        self.paths = store.paths
        self._project_service: Any | None = None
        self._search_docs_cache: dict[str, dict[str, Any]] = {}
        self._search_docs_cache_generation = ""
        self._search_docs_cache_root: Path | None = None
        self._search_query_context_cache_generation = ""
        self._search_query_context_cache_root: Path | None = None
        self._search_query_projects_cache: list[ProjectRecord] = []
        self._search_query_user_aliases_cache: dict[str, list[str]] = {}
        self._validated_search_generation_id = ""
        self._validated_search_generation_digest = ""
        self._validated_search_generation_root: Path | None = None
        # Requests must not inspect authoritative directories just to
        # distinguish a genuinely empty Generic plane from a missing derived
        # generation.  Startup/maintenance owns that authority scan and
        # publishes only this process-local control state to read paths.
        self._generic_authority_state = "unknown"
        self._generic_search_health: dict[str, Any] = {
            "status": "index_unavailable",
            "index_state": "maintenance_rebuild_required",
            "resource_count": 0,
            "generation_id": "",
            "catalog_version": "",
            "permission_version": "",
            "reason": "generic_search_maintenance_not_run",
        }
        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        self.paths.ensure()
        # Startup is a maintenance boundary.  It is the only place outside
        # the background worker that may scan Generic authority to establish
        # the empty/materialized control state.  The shared store lock also
        # serializes two Broker processes starting against a missing pointer.
        self.maintain_search_indexes()

    def upsert_user(self, identity: Identity) -> None:
        payload = {
            "user_id": identity.user_id,
            "display_name": identity.display_name,
            "team_id": identity.team_id,
            "last_device_id": identity.local_device_id,
            "updated_at": now_iso(),
        }
        path = self.paths.team_users / f"{safe_name(identity.user_id, 'user')}.json"
        existing = self.store.read_json(path, {})
        if existing and existing.get("created_at"):
            payload["created_at"] = existing["created_at"]
        else:
            payload["created_at"] = now_iso()
        self.store.write_json(path, payload)

    def bind_project_service(self, service: Any) -> None:
        if self._project_service is not None and self._project_service is not service:
            raise RuntimeError("central_project_service_already_bound")
        self._project_service = service

    def _replace_project_record(
        self,
        project: ProjectRecord,
        *,
        rebuild_indexes: bool = True,
    ) -> ProjectRecord:
        """Persistence primitive; callers must use CentralProjectScopeService."""

        project.updated_at = now_iso()
        self.store.write_json(
            project_path(self.paths.team_projects, project.project_id),
            project,
        )
        if rebuild_indexes:
            self.rebuild_indexes()
        return project

    def list_projects(self) -> list[ProjectRecord]:
        return [project_from_dict(self.store.read_json(path, {})) for path in iter_json_files(self.paths.team_projects)]

    def find_project(self, project_id: str) -> ProjectRecord | None:
        path = project_path(self.paths.team_projects, project_id)
        if not path.exists():
            return None
        return project_from_dict(self.store.read_json(path, {}))

    def find_project_for_workspace(
        self,
        workspace_id: str,
        *,
        active_only: bool = False,
    ) -> ProjectRecord | None:
        if not workspace_id:
            return None
        for project in sort_projects_for_matching(self.list_projects()):
            if active_only and project.status != "active":
                continue
            if workspace_id == project.project_id or workspace_id in project.workspace_ids:
                return project
        return None

    def find_project_for_resource(self, resource: ResourceManifest) -> ProjectRecord | None:
        return project_for_resource_from_projects(resource, self.list_projects())

    def upsert_resource(self, resource: ResourceManifest, actor: Identity) -> dict[str, Any]:
        with self.store.lock():
            self.upsert_user(actor)
            decision = self._prepare_resource_publish(resource, actor)
            saved = decision["resource"]
            if decision["requires_steward"]:
                self._mark_steward_pending(
                    saved,
                    action_type="llm_deferred_to_maintenance",
                    reason=(
                        "Central Steward LLM 治理由中央维护 worker 异步处理；发布接口只做工程去重、"
                        "manifest 写入和搜索索引更新，不阻塞用户启用项目。"
                    ),
                    before=resource_state(saved),
                    raw_decision=None,
                )
            self.store.write_json(resource_path(self.paths.team_resources, saved.resource_id), saved)
            self._sync_capability_record(saved)
            self._write_authorized_summary_snapshot(saved)
            self._write_asset_key_indexes(saved, decision)
            self.rebuild_indexes()
        return {
            "status": "ok",
            "resource": saved,
            "resource_id": saved.resource_id,
            "canonical_resource_id": saved.resource_id,
            "publish_action": decision["publish_action"],
            "requires_steward": decision["requires_steward"],
            "asset_identity": asset_identity(saved),
        }

    def revoke_resource(self, resource_id: str) -> ResourceManifest | None:
        with self.store.lock():
            resource = self.find_resource(resource_id)
            if resource is None:
                return None
            resource.status = "revoked"
            resource.access.publish_state = "revoked"
            resource.updated_at = now_iso()
            self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
            self._sync_capability_record(resource)
            self.rebuild_indexes()
        return resource

    def list_resources(self, include_revoked: bool = True) -> list[ResourceManifest]:
        resources = [manifest_from_dict(self.store.read_json(path, {})) for path in iter_json_files(self.paths.team_resources)]
        if include_revoked:
            return sorted(resources, key=lambda item: item.updated_at, reverse=True)
        return sorted([item for item in resources if item.status != "revoked"], key=lambda item: item.updated_at, reverse=True)

    def generic_storage_status(self) -> dict[str, Any]:
        """Return the maintained Generic search state in O(1).

        ``/health`` is a service probe, not a maintenance entrypoint.  It must
        not walk the Manifest/Project authority, validate every immutable
        generation file, or rebuild an index.  Startup and the maintenance
        worker publish this small snapshot only after they have established
        the current immutable generation (or established that authority is
        genuinely empty).
        """

        return {
            "plane": "generic",
            "authority": "manifest_and_projection_files",
            **dict(self._generic_search_health),
            "resource_count_is_generation_hint": True,
            "health_read_path": "maintained_immutable_generation_hint",
            "business_directories_are_lazy": True,
        }

    def _publish_generic_search_health(
        self,
        *,
        status: str,
        index_state: str,
        resource_count: int = 0,
        generation_id: str = "",
        catalog_version: str = "",
        permission_version: str = "",
        reason: str = "",
    ) -> None:
        snapshot = {
            "status": status,
            "index_state": index_state,
            "resource_count": max(0, int(resource_count)),
            "generation_id": str(generation_id),
            "catalog_version": str(catalog_version),
            "permission_version": str(permission_version),
        }
        if reason:
            snapshot["reason"] = str(reason)
        # Replace rather than mutate so concurrent health readers see either
        # the previous complete snapshot or the new complete snapshot.
        self._generic_search_health = snapshot

    def find_resource(self, resource_id: str) -> ResourceManifest | None:
        path = resource_path(self.paths.team_resources, resource_id)
        if not path.exists():
            return None
        return manifest_from_dict(self.store.read_json(path, {}))

    def _prepare_resource_publish(self, incoming: ResourceManifest, actor: Identity) -> dict[str, Any]:
        ensure_asset_identity(incoming, actor)
        incoming_identity = asset_identity(incoming)
        incoming_hash = incoming.source.last_known_hash

        existing = self.find_resource(incoming.resource_id)
        if existing is not None:
            ensure_asset_identity(existing, actor)
            if existing.source.last_known_hash == incoming_hash:
                touched = touch_existing_resource(existing, incoming, "resource_touch")
                requires_refresh = self._same_hash_requires_steward_refresh(touched)
                return publish_decision(
                    touched,
                    incoming,
                    "resource_refresh" if requires_refresh else "resource_touch",
                    requires_steward=requires_refresh,
                )
            incoming.created_at = existing.created_at
            incoming.source.metadata["central_previous_hash"] = existing.source.last_known_hash
            incoming.source.metadata["central_publish_action"] = "resource_update"
            return publish_decision(incoming, incoming, "resource_update", requires_steward=True)

        owner_index = self._read_asset_key_index("owner", incoming_identity["owner_asset_key"])
        owner_canonical = self.find_resource(str(owner_index.get("canonical_resource_id", ""))) if owner_index else None
        if owner_canonical is None:
            owner_canonical = self._find_existing_by_asset_identity(incoming_identity, owner_user_id=incoming.owner_user_id)
        if owner_canonical is not None:
            ensure_asset_identity(owner_canonical, actor)
            if owner_canonical.owner_user_id != incoming.owner_user_id:
                if owner_canonical.source.last_known_hash == incoming_hash:
                    mirrored = add_project_mirror(owner_canonical, incoming)
                    return publish_decision(mirrored, incoming, "project_mirror", requires_steward=False)
                conflicted = self._record_asset_identity_conflict(owner_canonical, incoming)
                return publish_decision(conflicted, incoming, "project_conflict_review", requires_steward=False)
            if owner_canonical.source.last_known_hash == incoming_hash:
                touched = touch_existing_resource(owner_canonical, incoming, "owner_asset_touch")
                requires_refresh = self._same_hash_requires_steward_refresh(touched)
                return publish_decision(
                    touched,
                    incoming,
                    "owner_asset_refresh" if requires_refresh else "owner_asset_touch",
                    requires_steward=requires_refresh,
                )
            incoming.resource_id = owner_canonical.resource_id
            incoming.created_at = owner_canonical.created_at
            incoming.source.metadata["canonical_resource_id"] = owner_canonical.resource_id
            incoming.source.metadata["central_previous_hash"] = owner_canonical.source.last_known_hash
            incoming.source.metadata["central_publish_action"] = "owner_asset_update"
            return publish_decision(incoming, incoming, "owner_asset_update", requires_steward=True)

        project_key = incoming_identity.get("project_asset_key", "")
        project_index = self._read_asset_key_index("project", project_key) if project_key else {}
        project_canonical = self.find_resource(str(project_index.get("canonical_resource_id", ""))) if project_index else None
        if project_canonical is None:
            project_canonical = self._find_existing_by_asset_identity(incoming_identity)
        if project_canonical is not None:
            ensure_asset_identity(project_canonical, actor)
            if project_canonical.source.last_known_hash == incoming_hash:
                mirrored = add_project_mirror(project_canonical, incoming)
                return publish_decision(mirrored, incoming, "project_mirror", requires_steward=False)
            conflicted = self._record_asset_identity_conflict(project_canonical, incoming)
            return publish_decision(conflicted, incoming, "project_conflict_review", requires_steward=False)

        incoming.source.metadata["central_publish_action"] = "create"
        return publish_decision(incoming, incoming, "create", requires_steward=True)

    def _find_existing_by_asset_identity(
        self,
        incoming_identity: dict[str, str],
        owner_user_id: str = "",
    ) -> ResourceManifest | None:
        incoming_owner_key = incoming_identity.get("owner_asset_key", "")
        incoming_project_key = incoming_identity.get("project_asset_key", "")
        for resource in self.list_resources(include_revoked=False):
            ensure_asset_identity(resource, Identity(user_id=resource.owner_user_id, local_device_id=resource.source.owner_endpoint_id or "central"))
            identity = asset_identity(resource)
            if owner_user_id and resource.owner_user_id != owner_user_id:
                continue
            if owner_user_id and incoming_owner_key and identity.get("owner_asset_key") == incoming_owner_key:
                return resource
            if not owner_user_id and incoming_project_key and identity.get("project_asset_key") == incoming_project_key:
                return resource
        return None

    def _same_hash_requires_steward_refresh(self, resource: ResourceManifest) -> bool:
        project = self.find_project_for_resource(resource)
        if (
            project
            and project.governance_state == "public"
            and resource.source.metadata.get(
                "matched_project_governance_state"
            )
            != "public"
        ):
            return True
        return False

    def _read_asset_key_index(self, namespace: str, key: str) -> dict[str, Any]:
        if not key:
            return {}
        path = self.paths.team_index_by_asset_key / namespace / f"{safe_name(key, namespace)}.json"
        return self.store.read_json(path, {}) if path.exists() else {}

    def _write_asset_key_indexes(self, resource: ResourceManifest, decision: dict[str, Any]) -> None:
        incoming = decision.get("incoming_resource") or resource
        ensure_asset_identity(resource, Identity(user_id=resource.owner_user_id, local_device_id=resource.source.owner_endpoint_id or "central"))
        ensure_asset_identity(incoming, Identity(user_id=incoming.owner_user_id, local_device_id=incoming.source.owner_endpoint_id or "central"))
        canonical_identity = asset_identity(resource)
        incoming_identity = asset_identity(incoming)
        action = str(decision.get("publish_action") or "")
        now = now_iso()

        self._write_one_asset_key_index(
            "resource",
            resource.resource_id,
            {
                "schema_version": CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION,
                "resource_id": resource.resource_id,
                "canonical_resource_id": resource.resource_id,
                "owner_asset_key": canonical_identity.get("owner_asset_key", ""),
                "project_asset_key": canonical_identity.get("project_asset_key", ""),
                "content_hash": resource.source.last_known_hash,
                "publish_action": action,
                "updated_at": now,
            },
        )
        owner_keys = {canonical_identity.get("owner_asset_key", "")}
        if action != "project_conflict_review":
            owner_keys.add(incoming_identity.get("owner_asset_key", ""))
        for owner_key in sorted(key for key in owner_keys if key):
            self._write_one_asset_key_index(
                "owner",
                owner_key,
                {
                    "schema_version": CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION,
                    "owner_asset_key": owner_key,
                    "canonical_resource_id": resource.resource_id,
                    "owner_user_id": incoming.owner_user_id if owner_key == incoming_identity.get("owner_asset_key") else resource.owner_user_id,
                    "content_hash": resource.source.last_known_hash,
                    "last_seen_endpoint": incoming.source.owner_endpoint_id if owner_key == incoming_identity.get("owner_asset_key") else resource.source.owner_endpoint_id,
                    "publish_action": action,
                    "updated_at": now,
                },
            )
        project_key = canonical_identity.get("project_asset_key") or incoming_identity.get("project_asset_key")
        if project_key:
            mirrors = resource.source.metadata.get("asset_mirrors", [])
            conflicts = resource.source.metadata.get("asset_conflicts", [])
            self._write_one_asset_key_index(
                "project",
                project_key,
                {
                    "schema_version": CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION,
                    "project_asset_key": project_key,
                    "canonical_resource_id": resource.resource_id,
                    "content_hash": resource.source.last_known_hash,
                    "repo_fingerprint": resource.source.repo_fingerprint,
                    "relative_path": resource.source.relative_path,
                    "resource_type": resource.resource_type,
                    "owners": sorted(
                        {
                            resource.owner_user_id,
                            *[
                                str(item.get("owner_user_id", ""))
                                for item in mirrors
                                if isinstance(item, dict) and item.get("owner_user_id")
                            ],
                        }
                    ),
                    "mirrors": mirrors,
                    "conflicts": conflicts,
                    "publish_action": action,
                    "updated_at": now,
                },
            )

    def _write_one_asset_key_index(self, namespace: str, key: str, payload: dict[str, Any]) -> None:
        if not key:
            return
        path = self.paths.team_index_by_asset_key / namespace / f"{safe_name(key, namespace)}.json"
        existing = self.store.read_json(path, {}) if path.exists() else {}
        created_at = existing.get("created_at") or now_iso()
        self.store.write_json(path, {**existing, **payload, "created_at": created_at})

    def _record_asset_identity_conflict(self, canonical: ResourceManifest, incoming: ResourceManifest) -> ResourceManifest:
        ensure_asset_identity(canonical, Identity(user_id=canonical.owner_user_id, local_device_id=canonical.source.owner_endpoint_id or "central"))
        ensure_asset_identity(incoming, Identity(user_id=incoming.owner_user_id, local_device_id=incoming.source.owner_endpoint_id or "central"))
        canonical_identity = asset_identity(canonical)
        incoming_identity = asset_identity(incoming)
        conflict = {
            "conflict_id": stable_id(
                "conflict",
                f"{incoming_identity.get('project_asset_key', '')}:{canonical.resource_id}:{incoming.resource_id}:{incoming.source.last_known_hash}",
            ),
            "project_asset_key": incoming_identity.get("project_asset_key", ""),
            "incoming_resource_id": incoming.resource_id,
            "canonical_resource_id": canonical.resource_id,
            "incoming_owner_user_id": incoming.owner_user_id,
            "canonical_owner_user_id": canonical.owner_user_id,
            "incoming_hash": incoming.source.last_known_hash,
            "canonical_hash": canonical.source.last_known_hash,
            "relative_path": incoming.source.relative_path,
            "repo_fingerprint": incoming.source.repo_fingerprint,
            "reason": "same_project_asset_key_but_different_hash",
            "created_at": now_iso(),
        }
        conflicts = [
            item
            for item in list(canonical.source.metadata.get("asset_conflicts", []))
            if isinstance(item, dict) and item.get("conflict_id") != conflict["conflict_id"]
        ]
        conflicts.append(conflict)
        canonical.source.metadata["asset_conflicts"] = conflicts
        canonical.source.metadata["central_publish_action"] = "project_conflict_review"
        canonical.updated_at = now_iso()
        job = MaintenanceJob(
            job_id=stable_id("job", json.dumps(conflict, ensure_ascii=False, sort_keys=True)),
            job_type=CENTRAL_ASSET_IDENTITY_CONFLICT_JOB_TYPE,
            reason="同一 project_asset_key 收到不同 content_hash，工程层阻止自动覆盖并等待确认。",
            payload={
                **conflict,
                "recommended_next_action": "compare_versions_then_keep_update_or_split",
                "source": "central_engineering_idempotency",
            },
            created_by="central_engineering",
        )
        self._write_maintenance_job(job)
        self._write_one_asset_key_index("conflicts", conflict["conflict_id"], conflict)
        return canonical

    def list_steward_actions(self) -> list[dict[str, Any]]:
        return sorted(
            [self.store.read_json(path, {}) for path in iter_json_files(self.paths.team_steward_actions)],
            key=lambda item: str(item.get("created_at", "")),
            reverse=True,
        )

    def enqueue_maintenance_job(self, job: MaintenanceJob) -> MaintenanceJob:
        job.updated_at = now_iso()
        self.store.write_json(self.paths.team_maintenance_jobs / f"{safe_name(job.job_id, 'job')}.json", job)
        self.rebuild_indexes()
        return job

    def list_maintenance_jobs(self) -> list[MaintenanceJob]:
        return sorted(
            [maintenance_job_from_dict(self.store.read_json(path, {})) for path in iter_json_files(self.paths.team_maintenance_jobs)],
            key=lambda item: item.updated_at,
            reverse=True,
        )

    def run_maintenance_jobs(self, limit: int = 20) -> dict[str, Any]:
        max_items = max(0, min(100, int(limit)))
        processed: list[dict[str, Any]] = []
        claim_epoch = int(time.time())
        with self.store.lock():
            self._dedupe_retry_maintenance_jobs()
            jobs = [
                job
                for job in self.list_maintenance_jobs()
                if job.status in {"queued", "retryable"}
                and job.retry_after_epoch <= claim_epoch
            ]
            jobs.sort(key=maintenance_job_sort_key)
            jobs = jobs[:max_items]
            for job in jobs:
                job.status = "running"
                if job.job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE:
                    job.attempt_count += 1
                job.retry_after_epoch = 0
                job.payload = {**job.payload, "maintenance_started_at": now_iso()}
                job.updated_at = now_iso()
                self._write_maintenance_job(job)
        index = 0
        while index < len(jobs):
            job = jobs[index]
            batch_jobs = [job]
            if job.job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE:
                while (
                    index + len(batch_jobs) < len(jobs)
                    and len(batch_jobs) < central_steward_batch_size()
                    and jobs[index + len(batch_jobs)].job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE
                ):
                    batch_jobs.append(jobs[index + len(batch_jobs)])
            try:
                if job.job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE:
                    processed.extend(self._process_steward_retry_job_batch(batch_jobs))
                    index += len(batch_jobs)
                    continue
                result = self._process_maintenance_job(job)
            except Exception as exc:
                with self.store.lock():
                    for failed_job in batch_jobs:
                        current_job = (
                            self._read_maintenance_job(
                                failed_job.job_id
                            )
                            or failed_job
                        )
                        current_job.status = "retryable"
                        self._schedule_maintenance_retry(
                            current_job,
                            error=f"{type(exc).__name__}:{exc}",
                        )
                        current_job.payload = {
                            **current_job.payload,
                            "maintenance_error": (
                                f"{type(exc).__name__}:{exc}"
                            ),
                            "executed_at": now_iso(),
                            "retryable": True,
                        }
                        current_job.updated_at = now_iso()
                        self._write_maintenance_job(current_job)
                        processed.append(
                            {
                                "job_id": current_job.job_id,
                                "job_type": current_job.job_type,
                                "resource_id": str(
                                    current_job.payload.get(
                                        "resource_id"
                                    )
                                    or ""
                                ),
                                "status": current_job.status,
                                "reason": "maintenance_exception",
                            }
                        )
                index += len(batch_jobs)
                continue
            processed.append(result)
            index += 1
        search_index = self.maintain_search_indexes()
        remaining_jobs = [
            job
            for job in self.list_maintenance_jobs()
            if job.status in {"queued", "retryable"}
        ]
        processed_retryable = sum(
            1 for item in processed if item.get("status") == "retryable"
        )
        remaining_retryable = sum(
            1 for job in remaining_jobs if job.status == "retryable"
        )
        retry_after_deferred = sum(
            1
            for job in remaining_jobs
            if job.status == "retryable"
            and job.retry_after_epoch > int(time.time())
        )
        next_retry_after_epoch = min(
            (
                job.retry_after_epoch
                for job in remaining_jobs
                if job.status == "retryable"
                and job.retry_after_epoch > 0
            ),
            default=0,
        )
        return {
            "status": (
                "partial"
                if processed_retryable
                or remaining_retryable
                or search_index.get("status") == "error"
                else "ok"
            ),
            "processed": processed,
            "limit": max_items,
            "processed_retryable": processed_retryable,
            "remaining_queued": len(remaining_jobs),
            "remaining_retryable": remaining_retryable,
            "retry_after_deferred": retry_after_deferred,
            "next_retry_after_epoch": next_retry_after_epoch,
            "search_index": search_index,
        }

    def maintain_search_indexes(self) -> dict[str, Any]:
        """Repair Generic derived search state only from maintenance.

        Search and inspect requests are latency-sensitive read paths.  They
        must never traverse the authoritative Generic catalog or publish a
        replacement generation.  The maintenance worker owns that recovery
        work and skips it entirely while the active immutable generation is
        current.
        """

        with self.store.lock():
            return self._maintain_search_indexes_locked()

    def _maintain_search_indexes_locked(self) -> dict[str, Any]:

        try:
            resources = self.list_resources(include_revoked=False)
            projects = self.list_projects()
            user_aliases = self._user_aliases()
        except Exception as exc:
            self._generic_authority_state = "unknown"
            self._publish_generic_search_health(
                status="index_unavailable",
                index_state="maintenance_rebuild_required",
                reason=(
                    "generic_authority_unavailable:"
                    f"{type(exc).__name__}:{exc}"
                ),
            )
            return {
                "status": "error",
                "rebuilt": False,
                "reason": (
                    "generic_authority_unavailable:"
                    f"{type(exc).__name__}:{exc}"
                ),
            }
        if not resources and not projects:
            self._generic_authority_state = "empty"
            # First invalidate the O(1) authoritative pointer.  Old immutable
            # roots may still be held by slow Windows readers and are retired
            # later by age-based best-effort maintenance.
            with process_file_lock(
                self.paths.team_root / ".generic-search-build.lock",
                timeout=30.0,
            ):
                self._retire_search_pointer_under_generation_lock()
            catalog_version = self.catalog_version([], [], {})
            permission_version = self.permission_version([], [])
            self._publish_generic_search_health(
                status="empty",
                index_state="empty_unmaterialized",
                catalog_version=catalog_version,
                permission_version=permission_version,
            )
            return {
                "status": "empty_unmaterialized",
                "rebuilt": False,
                "catalog_version": catalog_version,
                "permission_version": permission_version,
            }
        self._generic_authority_state = "materialized"
        expected_catalog = self.catalog_version(
            resources,
            projects,
            user_aliases,
        )
        expected_permission = self.permission_version(resources, projects)
        try:
            current = self.store.read_json(self.paths.team_search_current, {})
            generation_id = str(current.get("generation_id", ""))
            root = self._active_search_root()
            version = self.store.read_json(root / "version.json", {})
            if (
                str(version.get("catalog_version", "")) == expected_catalog
                and str(version.get("permission_version", ""))
                == expected_permission
                and str(version.get("generation_id", "")) == generation_id
                and (root / "user_inspect.sqlite3").is_file()
                and (root / "query_hints.json").is_file()
            ):
                self._prune_search_generations(keep=3)
                self._publish_generic_search_health(
                    status="current",
                    index_state="current",
                    resource_count=int(version.get("resource_count", 0)),
                    generation_id=generation_id,
                    catalog_version=expected_catalog,
                    permission_version=expected_permission,
                )
                return {
                    "status": "current",
                    "rebuilt": False,
                    "catalog_version": expected_catalog,
                    "permission_version": expected_permission,
                    "generation_id": generation_id,
                }
            reason = "authority_version_changed"
        except Exception as exc:
            # Missing/corrupt derived state is recoverable here; this is the
            # only path allowed to traverse authority and republish it.
            reason = f"derived_index_unavailable:{type(exc).__name__}:{exc}"
        try:
            self.rebuild_indexes(rebuild_overview=False)
            active = self._active_search_root()
            version = self.store.read_json(active / "version.json", {})
            self._publish_generic_search_health(
                status="current",
                index_state="current",
                resource_count=int(version.get("resource_count", 0)),
                generation_id=str(version.get("generation_id", "")),
                catalog_version=str(version.get("catalog_version", "")),
                permission_version=str(
                    version.get("permission_version", "")
                ),
            )
            return {
                "status": "rebuilt",
                "rebuilt": True,
                "reason": reason,
                "catalog_version": str(version.get("catalog_version", "")),
                "permission_version": str(
                    version.get("permission_version", "")
                ),
                "generation_id": str(version.get("generation_id", "")),
            }
        except Exception as exc:
            self._generic_authority_state = "materialized"
            self._publish_generic_search_health(
                status="index_unavailable",
                index_state="maintenance_rebuild_required",
                reason=(
                    "generic_search_rebuild_failed:"
                    f"{type(exc).__name__}:{exc}"
                ),
            )
            return {
                "status": "error",
                "rebuilt": False,
                "reason": f"generic_search_rebuild_failed:{type(exc).__name__}:{exc}",
            }

    def _dedupe_retry_maintenance_jobs(self) -> None:
        jobs_by_resource: dict[str, list[MaintenanceJob]] = {}
        for job in self.list_maintenance_jobs():
            if job.job_type != CENTRAL_STEWARD_RETRY_JOB_TYPE or job.status not in {"queued", "retryable", "running"}:
                continue
            resource_id = str(job.payload.get("resource_id") or "")
            if resource_id:
                jobs_by_resource.setdefault(resource_id, []).append(job)
        for resource_id, jobs in jobs_by_resource.items():
            if len(jobs) <= 1:
                continue
            resource = self.find_resource(resource_id)
            active_jobs = sorted(jobs, key=lambda item: (item.created_at, item.job_id))
            keep = active_jobs[0]
            if resource and resource.source.metadata.get("central_steward_status") == "classified":
                keep = None
            for job in active_jobs:
                if keep is not None and job.job_id == keep.job_id:
                    continue
                job.status = "completed"
                job.payload = {
                    **job.payload,
                    "result": "duplicate_retry_superseded" if keep else "retry_resource_already_classified",
                    "superseded_by_job_id": keep.job_id if keep else "",
                    "executed_at": now_iso(),
                }
                job.updated_at = now_iso()
                self._write_maintenance_job(job)

    def _schedule_maintenance_retry(
        self,
        job: MaintenanceJob,
        *,
        error: str,
        now_epoch: int | None = None,
    ) -> int:
        """Persist a bounded retry window before the worker can reclaim it."""

        delay = central_steward_retry_backoff_seconds(job.attempt_count)
        retry_after = int(time.time()) if now_epoch is None else int(now_epoch)
        retry_after += delay
        job.status = "retryable"
        job.retry_after_epoch = retry_after
        job.payload = {
            **job.payload,
            "retryable": True,
            "retry_attempt_count": int(job.attempt_count),
            "retry_backoff_seconds": delay,
            "retry_after_epoch": retry_after,
            "last_retry_error": error,
        }
        return delay

    def _process_steward_retry_job_batch(self, jobs: list[MaintenanceJob]) -> list[dict[str, Any]]:
        processed: list[dict[str, Any]] = []
        pending_items: list[
            tuple[
                MaintenanceJob,
                ResourceManifest,
                dict[str, Any],
                ProjectRecord | None,
                str,
            ]
        ] = []
        with self.store.lock():
            for job in jobs:
                current_job = self._read_maintenance_job(job.job_id) or job
                resource_id = str(
                    current_job.payload.get("resource_id") or ""
                )
                resource = (
                    self.find_resource(resource_id)
                    if resource_id
                    else None
                )
                result = {
                    "job_id": current_job.job_id,
                    "job_type": current_job.job_type,
                    "resource_id": resource_id,
                    "batch": True,
                }
                if resource is None:
                    current_job.status = "failed"
                    current_job.payload = {
                        **current_job.payload,
                        "result": "resource_not_found",
                        "executed_at": now_iso(),
                    }
                    current_job.updated_at = now_iso()
                    self._write_maintenance_job(current_job)
                    processed.append(
                        {
                            **result,
                            "status": current_job.status,
                            "reason": "resource_not_found",
                        }
                    )
                    continue
                if (
                    resource.status == "revoked"
                    or resource.access.publish_state == "revoked"
                ):
                    current_job.status = "completed"
                    current_job.payload = {
                        **current_job.payload,
                        "result": "resource_inactive_before_steward",
                        "executed_at": now_iso(),
                    }
                    current_job.updated_at = now_iso()
                    self._write_maintenance_job(current_job)
                    processed.append(
                        {
                            **result,
                            "status": current_job.status,
                            "reason": "resource_inactive_before_steward",
                        }
                    )
                    continue
                before_status = resource.source.metadata.get(
                    "central_steward_status",
                    "",
                )
                if before_status != "pending":
                    after_status = before_status
                    current_job.status = (
                        "completed"
                        if after_status == "classified"
                        else "retryable"
                    )
                    if current_job.status == "retryable":
                        self._schedule_maintenance_retry(
                            current_job,
                            error=f"steward_status_not_pending:{after_status}",
                        )
                    else:
                        current_job.retry_after_epoch = 0
                    current_job.payload = {
                        **current_job.payload,
                        "before_status": before_status,
                        "after_status": after_status,
                        "executed_at": now_iso(),
                        "batch_result": "skipped_non_pending",
                    }
                    current_job.updated_at = now_iso()
                    self._write_maintenance_job(current_job)
                    processed.append(
                        {
                            **result,
                            "status": current_job.status,
                            "before_status": before_status,
                            "after_status": after_status,
                        }
                    )
                    continue
                project = self.find_project_for_resource(resource)
                pending_items.append(
                    (
                        current_job,
                        resource,
                        resource_state(resource),
                        project,
                        steward_work_token(resource, project),
                    )
                )

        decisions_by_id: dict[str, dict[str, Any]] = {}
        batch_errors: list[str] = []
        unavailable_reason = ""
        if pending_items:
            try:
                if len(pending_items) == 1:
                    _, resource, _, project, _ = pending_items[0]
                    decisions_by_id[resource.resource_id] = (
                        central_steward_json(
                            "classify_resource",
                            self._steward_payload(resource, project),
                        )
                    )
                else:
                    raw_batch = central_steward_json(
                        "classify_resources_batch",
                        self._steward_batch_payload(pending_items),
                    )
                    expected_ids = {
                        resource.resource_id
                        for _, resource, _, _, _ in pending_items
                    }
                    decisions_by_id, batch_errors = (
                        batch_decisions_by_resource_id(
                            raw_batch,
                            expected_ids,
                        )
                    )
            except CentralStewardLLMError as exc:
                if len(pending_items) > 1:
                    midpoint = max(1, len(pending_items) // 2)
                    first_jobs = [item[0] for item in pending_items[:midpoint]]
                    second_jobs = [item[0] for item in pending_items[midpoint:]]
                    return [
                        *processed,
                        *self._process_steward_retry_job_batch(first_jobs),
                        *self._process_steward_retry_job_batch(second_jobs),
                    ]
                unavailable_reason = f"Central Steward LLM 批量治理不可用：{exc}"

        for job, resource, before, project, expected_token in pending_items:
            with self.store.lock():
                current = self.find_resource(resource.resource_id)
                current_project = (
                    self.find_project_for_resource(current)
                    if current is not None
                    else None
                )
                current_job = self._read_maintenance_job(job.job_id) or job
                current_pending = bool(
                    current is not None
                    and current.status != "revoked"
                    and current.access.publish_state != "revoked"
                    and current.source.metadata.get("central_steward_status")
                    == "pending"
                )
                if (
                    not current_pending
                    or current is None
                    or steward_work_token(current, current_project)
                    != expected_token
                ):
                    after_status = (
                        str(
                            current.source.metadata.get(
                                "central_steward_status",
                                "",
                            )
                        )
                        if current is not None
                        else "missing"
                    )
                    current_job.status = (
                        "retryable" if current_pending else "completed"
                    )
                    if current_job.status == "retryable":
                        self._schedule_maintenance_retry(
                            current_job,
                            error="resource_changed_during_steward",
                        )
                    else:
                        current_job.retry_after_epoch = 0
                    current_job.payload = {
                        **current_job.payload,
                        "before_status": before.get(
                            "central_steward_status",
                            "",
                        ),
                        "after_status": after_status,
                        "executed_at": now_iso(),
                        "batch_result": (
                            "resource_changed_during_steward"
                            if current_pending
                            else "resource_inactive_during_steward"
                        ),
                        "retryable": current_pending,
                    }
                    current_job.updated_at = now_iso()
                    self._write_maintenance_job(current_job)
                    processed.append(
                        {
                            "job_id": current_job.job_id,
                            "job_type": current_job.job_type,
                            "resource_id": resource.resource_id,
                            "status": current_job.status,
                            "before_status": before.get(
                                "central_steward_status",
                                "",
                            ),
                            "after_status": after_status,
                            "reason": current_job.payload["batch_result"],
                            "batch": True,
                            "batch_size": len(pending_items),
                        }
                    )
                    continue

                resource = current
                project = current_project
                before = resource_state(resource)
                before_status = before.get("central_steward_status", "")
                if unavailable_reason:
                    self._mark_steward_pending(
                        resource,
                        action_type="llm_required_but_unavailable",
                        reason=unavailable_reason,
                        before=before,
                        raw_decision=None,
                    )
                else:
                    raw_decision = decisions_by_id.get(resource.resource_id)
                    if raw_decision is None:
                        self._mark_steward_pending(
                            resource,
                            action_type="llm_invalid_response",
                            reason="Central Steward LLM 批量响应缺少该资源 decision，资源已保留在 resources 并等待重试。",
                            before=before,
                            raw_decision={},
                            errors=[
                                *batch_errors,
                                f"missing_decision:{resource.resource_id}",
                            ],
                        )
                    else:
                        self._apply_raw_resource_steward_decision(
                            resource,
                            raw_decision,
                            before,
                            project,
                            already_locked=True,
                        )
                self.store.write_json(
                    resource_path(
                        self.paths.team_resources,
                        resource.resource_id,
                    ),
                    resource,
                )
                self._sync_capability_record(resource)
                self._write_authorized_summary_snapshot(resource)
                after_status = resource.source.metadata.get(
                    "central_steward_status",
                    "",
                )
                current_job = self._read_maintenance_job(job.job_id) or job
                current_job.status = (
                    "completed"
                    if after_status == "classified"
                    else "retryable"
                )
                if current_job.status == "retryable":
                    self._schedule_maintenance_retry(
                        current_job,
                        error=(
                            unavailable_reason
                            or "central_steward_decision_not_applied"
                        ),
                    )
                else:
                    current_job.retry_after_epoch = 0
                current_job.payload = {
                    **current_job.payload,
                    "before_status": before_status,
                    "after_status": after_status,
                    "executed_at": now_iso(),
                    "batch_size": len(pending_items),
                    "batch_errors": batch_errors,
                }
                current_job.updated_at = now_iso()
                self._write_maintenance_job(current_job)
                processed.append(
                    {
                        "job_id": current_job.job_id,
                        "job_type": current_job.job_type,
                        "resource_id": resource.resource_id,
                        "status": current_job.status,
                        "before_status": before_status,
                        "after_status": after_status,
                        "batch": True,
                        "batch_size": len(pending_items),
                    }
                )
        return processed

    def _process_maintenance_job(self, job: MaintenanceJob) -> dict[str, Any]:
        resource_id = str(job.payload.get("resource_id") or "")
        result: dict[str, Any] = {
            "job_id": job.job_id,
            "job_type": job.job_type,
            "resource_id": resource_id,
        }
        resource = self.find_resource(resource_id) if resource_id else None
        if resource is None:
            job.status = "failed"
            job.payload = {**job.payload, "result": "resource_not_found", "executed_at": now_iso()}
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {**result, "status": job.status, "reason": "resource_not_found"}

        if job.job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE:
            processed = self._process_steward_retry_job_batch([job])
            return processed[0]

        if job.job_type == CENTRAL_STEWARD_MERGE_PROPOSAL_JOB_TYPE:
            self._write_steward_action(
                "merge_proposal",
                target_id=resource.resource_id,
                reason=job.reason,
                payload={**job.payload, "job_id": job.job_id, "applied": False},
                created_by=job.created_by or "central_steward",
            )
            job.status = "proposed"
            job.payload = {**job.payload, "executed_at": now_iso(), "result": "merge_proposal_recorded"}
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {**result, "status": job.status, "proposal": "merge_proposal_recorded"}

        if job.job_type == CENTRAL_STEWARD_OFFICIAL_CANDIDATE_JOB_TYPE:
            self._write_steward_action(
                "official_resource_candidate",
                target_id=resource.resource_id,
                reason=job.reason,
                payload={**job.payload, "job_id": job.job_id, "applied": False},
                created_by=job.created_by or "central_steward",
            )
            job.status = "proposed"
            job.payload = {**job.payload, "executed_at": now_iso(), "result": "official_candidate_recorded"}
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {**result, "status": job.status, "proposal": "official_candidate_recorded"}

        action_type = job.payload.get("action_type") or job.job_type.removeprefix("central_steward_action_")
        action_status = "completed" if action_type in {"review", "refresh"} else "proposed"
        self._write_steward_action(
            "maintenance_job_result",
            target_id=resource.resource_id,
            reason=job.reason,
            payload={
                **job.payload,
                "job_id": job.job_id,
                "job_type": job.job_type,
                "result_status": action_status,
                "applied": action_status == "completed",
            },
            created_by=job.created_by or "central_steward",
        )
        if action_type == "refresh":
            with self.store.lock():
                current = self.find_resource(resource.resource_id)
                if (
                    current is not None
                    and current.status != "revoked"
                    and current.access.publish_state != "revoked"
                ):
                    current.source.metadata[
                        "central_refresh_requested_at"
                    ] = now_iso()
                    current.updated_at = now_iso()
                    self.store.write_json(
                        resource_path(
                            self.paths.team_resources,
                            current.resource_id,
                        ),
                        current,
                    )
        job.status = action_status
        job.payload = {**job.payload, "executed_at": now_iso(), "result": f"{action_type}_{action_status}"}
        job.updated_at = now_iso()
        self._write_maintenance_job(job)
        return {**result, "status": job.status, "action_type": action_type}

    def rebuild_indexes(self, *, rebuild_overview: bool = True) -> None:
        with process_file_lock(
            self.paths.team_root / ".generic-search-build.lock",
            timeout=30.0,
        ):
            self._rebuild_indexes_under_generation_lock(
                rebuild_overview=rebuild_overview
            )

    def _rebuild_indexes_under_generation_lock(
        self,
        *,
        rebuild_overview: bool = True,
    ) -> None:
        resources = self.list_resources(include_revoked=False)
        projects = self.list_projects()
        user_aliases = self._user_aliases()
        if not resources and not projects:
            self._generic_authority_state = "empty"
            self._retire_search_pointer_under_generation_lock()
            self._publish_generic_search_health(
                status="empty",
                index_state="empty_unmaterialized",
                catalog_version=self.catalog_version([], [], {}),
                permission_version=self.permission_version([], []),
            )
            return
        official_resource_to_project_id = {
            resource_id: project.project_id
            for project in projects
            for resource_id in project.official_resource_ids
            if resource_id
        }
        docs: list[dict[str, Any]] = []
        by_user: dict[str, list[dict[str, Any]]] = {}

        for resource in resources:
            doc = search_doc(resource, projects, official_resource_to_project_id)
            docs.append(doc)
            by_user.setdefault(resource.owner_user_id, []).append(doc)

        catalog_version = self.catalog_version(
            resources,
            projects,
            user_aliases,
        )
        permission_version = self.permission_version(resources, projects)
        generation_id = f"{catalog_version}-{permission_version}"
        safe_generation = safe_name(generation_id, "generation")
        generations = self.paths.team_search_generations
        staging_root = generations / (
            f".building-{safe_generation}-{os.getpid()}-{time.time_ns()}"
        )
        staging_root.mkdir(parents=True, exist_ok=False)

        write_search_docs(self.store, staging_root / "docs", docs)
        (staging_root / CENTRAL_SEARCH_ACL_INDEX_FILENAME).write_bytes(
            acl_search_sqlite_bytes(
                generation_id=generation_id,
                docs=docs,
            )
        )
        (staging_root / "user_inspect.sqlite3").write_bytes(
            user_inspect_sqlite_bytes(
                generation_id=generation_id,
                by_user=by_user,
                projects=projects,
            )
        )
        self.store.write_json(
            staging_root / "query_hints.json",
            search_query_hints_payload(
                generation_id=generation_id,
                projects=projects,
                user_aliases=user_aliases,
            ),
        )
        self.store.write_json(
            staging_root / "version.json",
            {
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "generated_at": now_iso(),
                "resource_count": len(docs),
                "catalog_version": catalog_version,
                "permission_version": permission_version,
                "generation_id": generation_id,
                "shards": ["shard_00.jsonl"] if docs else [],
                "index_groups": [
                    "acl_search",
                    "user_inspect",
                    "query_hints",
                ],
            },
        )
        generation_digest = self._validate_search_generation(
            staging_root,
            expected_generation_id=generation_id,
            expected_resource_ids={item.resource_id for item in resources},
        )
        # Publish each immutable build under a content-addressed directory.
        # A repair never removes the directory referenced by current.json;
        # Windows readers can therefore finish against the old generation
        # while the atomic pointer switches to the replacement.
        final_name = safe_name(
            f"{safe_generation}-"
            f"{generation_digest.removeprefix('sha256:')[:16]}",
            "generation",
        )
        final_root = generations / final_name
        if final_root.exists():
            try:
                existing_digest = self._validate_search_generation(
                    final_root,
                    expected_generation_id=generation_id,
                    expected_resource_ids={item.resource_id for item in resources},
                )
            except RuntimeError:
                final_name = safe_name(
                    f"{final_name}-repair-{time.time_ns()}",
                    "generation",
                )
                final_root = generations / final_name
                publish_immutable_directory(staging_root, final_root)
            else:
                if existing_digest != generation_digest:
                    final_name = safe_name(
                        f"{final_name}-repair-{time.time_ns()}",
                        "generation",
                    )
                    final_root = generations / final_name
                    publish_immutable_directory(staging_root, final_root)
                else:
                    shutil.rmtree(staging_root)
                    generation_digest = existing_digest
        else:
            publish_immutable_directory(staging_root, final_root)
        self.store.write_json(
            self.paths.team_search_current,
            {
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "generation_id": generation_id,
                "generation_dir": final_name,
                "generation_digest": generation_digest,
                "activated_at": now_iso(),
                "build_complete": True,
            },
        )
        self._search_docs_cache = {str(item["resource_id"]): item for item in docs}
        self._search_docs_cache_generation = generation_id
        self._search_docs_cache_root = final_root
        self._search_query_context_cache_generation = generation_id
        self._search_query_context_cache_root = final_root
        self._search_query_projects_cache = list(projects)
        self._search_query_user_aliases_cache = {
            key: list(values) for key, values in user_aliases.items()
        }
        self._validated_search_generation_id = generation_id
        self._validated_search_generation_digest = generation_digest
        self._validated_search_generation_root = final_root
        self._generic_authority_state = (
            "materialized" if resources or projects else "empty"
        )
        self._publish_generic_search_health(
            status="current",
            index_state="current",
            resource_count=len(docs),
            generation_id=generation_id,
            catalog_version=catalog_version,
            permission_version=permission_version,
        )
        self._prune_search_generations(keep=3)
        if rebuild_overview:
            self.rebuild_overview(resources)

    def _validate_search_generation(
        self,
        root: Path,
        *,
        expected_generation_id: str,
        expected_resource_ids: set[str] | None = None,
    ) -> str:
        version_path = root / "version.json"
        version = self.store.read_json(version_path, {})
        if (
            version.get("schema_version") != CENTRAL_SEARCH_SCHEMA_VERSION
            or version.get("generation_id") != expected_generation_id
        ):
            raise RuntimeError("central_search_generation_version_invalid")
        docs = read_search_docs(root / "docs")
        doc_ids = {str(item.get("resource_id", "")) for item in docs}
        if (
            len(docs) != int(version.get("resource_count", -1))
            or "" in doc_ids
            or len(doc_ids) != len(docs)
        ):
            raise RuntimeError("central_search_generation_documents_invalid")
        if expected_resource_ids is not None and doc_ids != expected_resource_ids:
            raise RuntimeError("central_search_generation_resource_set_invalid")
        validate_acl_search_index(
            root / CENTRAL_SEARCH_ACL_INDEX_FILENAME,
            expected_generation_id=expected_generation_id,
            expected_resource_ids=doc_ids,
        )
        read_search_query_hints(
            root / "query_hints.json",
            expected_generation_id=expected_generation_id,
        )
        validate_user_inspect_index(
            root / "user_inspect.sqlite3",
            expected_generation_id=expected_generation_id,
        )
        file_digests = [
            {
                "path": path.relative_to(root).as_posix(),
                "sha256": sha256_file(path),
            }
            for path in sorted(
                (item for item in root.rglob("*") if item.is_file()),
                key=lambda item: item.relative_to(root).as_posix(),
            )
        ]
        if not file_digests:
            raise RuntimeError("central_search_generation_files_missing")
        return sha256_text(
            json.dumps(
                file_digests,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        )

    def _prune_search_generations(self, keep: int = 3) -> None:
        current = self.store.read_json(self.paths.team_search_current, {})
        active = str(current.get("generation_dir", ""))
        if not self.paths.team_search_generations.is_dir():
            return
        try:
            candidates = sorted(
                [
                    item
                    for item in self.paths.team_search_generations.iterdir()
                    if item.is_dir()
                    and not item.name.startswith(".building-")
                ],
                key=lambda item: item.stat().st_mtime_ns,
                reverse=True,
            )
        except OSError:
            return
        inactive = [path for path in candidates if path.name != active]
        retained_inactive = max(
            0,
            int(keep) - (1 if active else 0),
        )
        for path in inactive[retained_inactive:]:
            try:
                shutil.rmtree(path)
            except OSError:
                # A slow Windows reader may still have an immutable SQLite or
                # shard handle open.  Pruning is maintenance hygiene only and
                # must never turn a successful pointer publication into an
                # apparent write failure.
                continue

    def _retire_search_pointer_under_generation_lock(self) -> None:
        """Invalidate Generic search without deleting roots under readers."""

        try:
            self.paths.team_search_current.unlink()
        except FileNotFoundError:
            pass
        self._clear_search_generation_caches()
        self._prune_search_generations(keep=0)

    def _clear_search_generation_caches(self) -> None:
        self._search_docs_cache = {}
        self._search_docs_cache_generation = ""
        self._search_docs_cache_root = None
        self._search_query_context_cache_generation = ""
        self._search_query_context_cache_root = None
        self._search_query_projects_cache = []
        self._search_query_user_aliases_cache = {}
        self._validated_search_generation_id = ""
        self._validated_search_generation_digest = ""
        self._validated_search_generation_root = None

    def _active_search_root(self) -> Path:
        current = self.store.read_json(self.paths.team_search_current, {})
        generation_dir = str(current.get("generation_dir", ""))
        generation_id = str(current.get("generation_id", ""))
        if (
            current.get("schema_version") != CENTRAL_SEARCH_SCHEMA_VERSION
            or current.get("build_complete") is not True
            or not generation_dir
            or safe_name(generation_dir, "generation") != generation_dir
            or not generation_id
        ):
            raise RuntimeError("central_search_current_pointer_invalid")
        candidate = self.paths.team_search_generations / generation_dir
        if not candidate.is_dir():
            raise RuntimeError("central_search_generation_missing")
        expected_digest = str(current.get("generation_digest", ""))
        if (
            self._validated_search_generation_id == generation_id
            and self._validated_search_generation_digest == expected_digest
            and self._validated_search_generation_root == candidate
        ):
            return candidate
        digest = self._validate_search_generation(
            candidate,
            expected_generation_id=generation_id,
        )
        if digest != expected_digest:
            raise RuntimeError("central_search_generation_digest_mismatch")
        self._validated_search_generation_id = generation_id
        self._validated_search_generation_digest = digest
        self._validated_search_generation_root = candidate
        return candidate

    def _search_docs_snapshot(
        self,
        root: Path | None = None,
    ) -> dict[str, dict[str, Any]]:
        root = root or self._active_search_root()
        version = self.store.read_json(root / "version.json", {})
        generation_id = str(version.get("generation_id") or version.get("catalog_version") or root)
        if (
            self._search_docs_cache_generation != generation_id
            or self._search_docs_cache_root != root
        ):
            self._search_docs_cache = {
                str(item["resource_id"]): item
                for item in read_search_docs(root / "docs")
                if item.get("resource_id")
            }
            self._search_docs_cache_generation = generation_id
            self._search_docs_cache_root = root
        return self._search_docs_cache

    def _search_query_context(
        self,
        root: Path,
    ) -> tuple[list[ProjectRecord], dict[str, list[str]]]:
        version = self.store.read_json(root / "version.json", {})
        generation_id = str(version.get("generation_id", ""))
        if (
            self._search_query_context_cache_generation != generation_id
            or self._search_query_context_cache_root != root
        ):
            projects, user_aliases = read_search_query_hints(
                root / "query_hints.json",
                expected_generation_id=generation_id,
            )
            self._search_query_context_cache_generation = generation_id
            self._search_query_context_cache_root = root
            self._search_query_projects_cache = projects
            self._search_query_user_aliases_cache = user_aliases
        return (
            self._search_query_projects_cache,
            self._search_query_user_aliases_cache,
        )

    def catalog_version(
        self,
        resources: list[ResourceManifest] | None = None,
        projects: list[ProjectRecord] | None = None,
        user_aliases: dict[str, list[str]] | None = None,
    ) -> str:
        resources = resources if resources is not None else self.list_resources(include_revoked=False)
        projects = projects if projects is not None else self.list_projects()
        user_aliases = (
            user_aliases
            if user_aliases is not None
            else self._user_aliases()
        )
        resource_input = [
            {
                "resource_id": item.resource_id,
                "updated_at": item.updated_at,
                "status": item.status,
                "summary_hash": sha256_text(item.content_index.summary),
            }
            for item in sorted(resources, key=lambda value: value.resource_id)
        ]
        project_input = [
            {
                "project_id": item.project_id,
                "display_name": item.display_name,
                "aliases": sorted(item.aliases),
                "workspace_ids": sorted(item.workspace_ids),
                "repo_fingerprints": sorted(item.repo_fingerprints),
                "governance_state": item.governance_state,
                "status": item.status,
                "created_by": item.created_by,
                "maintainer_user_ids": sorted(
                    value.user_id for value in item.maintainers
                ),
                "official_resource_ids": sorted(
                    item.official_resource_ids
                ),
            }
            for item in sorted(projects, key=lambda value: value.project_id)
        ]
        user_input = [
            {
                "user_id": user_id,
                "aliases": sorted(
                    {
                        str(alias).strip()
                        for alias in aliases
                        if str(alias).strip()
                    }
                ),
            }
            for user_id, aliases in sorted(user_aliases.items())
            if user_id
        ]
        digest = sha256_text(
            str(
                {
                    "resources": resource_input,
                    "projects": project_input,
                    "users": user_input,
                }
            )
        )
        return "sha256:" + digest.removeprefix("sha256:")[:16]

    def permission_version(
        self,
        resources: list[ResourceManifest] | None = None,
        projects: list[ProjectRecord] | None = None,
    ) -> str:
        resources = resources if resources is not None else self.list_resources(include_revoked=False)
        projects = projects if projects is not None else self.list_projects()
        resource_input = [
            {
                "resource_id": item.resource_id,
                "discover": sorted(item.access.discover),
                "read": sorted(item.access.read),
                "publish_state": item.access.publish_state,
            }
            for item in sorted(resources, key=lambda value: value.resource_id)
        ]
        project_input = [
            {
                "project_id": item.project_id,
                "status": item.status,
                "access_principals": sorted(item.access_principals),
            }
            for item in sorted(projects, key=lambda value: value.project_id)
        ]
        digest = sha256_text(
            str({"resources": resource_input, "projects": project_input})
        )
        return "sha256:" + digest.removeprefix("sha256:")[:16]

    def search_resources(
        self,
        identity: Identity,
        workspace: WorkspaceRecord | None = None,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        rerank: str = "auto",
    ) -> dict[str, Any]:
        validate_search_query(query)
        query_plan = build_search_query_plan(
            query,
            workspace,
            [],
            {},
        )
        if self._generic_authority_state == "empty":
            return self._empty_search_result(query_plan)
        if (
            self._generic_authority_state != "materialized"
            or not self.paths.team_search_current.is_file()
        ):
            return self._search_index_unavailable_result(
                query_plan,
                reason="generic_search_generation_missing",
            )
        try:
            root = self._active_search_root()
            projects, user_aliases = self._search_query_context(root)
            authorized_project_ids = governed_project_ids(workspace)
            if authorized_project_ids is not None:
                projects = [
                    item
                    for item in projects
                    if item.project_id in authorized_project_ids
                ]
            query_plan = build_search_query_plan(
                query,
                workspace,
                projects,
                user_aliases,
            )
            candidate_ids, recall_hit_counts, index_truncated = (
                self._candidate_ids_for_query(
                    identity,
                    query_plan,
                    workspace,
                    scope,
                    root=root,
                )
            )
            docs = self._search_docs_snapshot(root)
        except Exception as exc:
            return self._search_index_unavailable_result(
                query_plan,
                reason=(
                    "generic_search_generation_unavailable:"
                    f"{type(exc).__name__}:{exc}"
                ),
            )
        doc_scores: list[tuple[float, dict[str, Any]]] = []
        for resource_id in candidate_ids:
            doc = docs.get(resource_id)
            if doc is None or not compact_doc_discoverable(doc, identity, workspace):
                continue
            lexical_matched = (not query.strip()) or search_doc_matches_query(doc, query_plan)
            sem_score = 0.0
            if query.strip():
                doc_text = " ".join(
                    [
                        str(doc.get("title", "")),
                        str(doc.get("summary_short", "")),
                        " ".join(string_list(doc.get("tags"))),
                        " ".join(string_list(doc.get("intents"))),
                        " ".join(string_list(doc.get("entities"))),
                        str(doc.get("evolution_excerpt", "")),
                    ]
                )
                sem_score = hybrid_text_score(query, doc_text)
            if query.strip() and not lexical_matched and sem_score < 0.30:
                continue
            score = score_search_doc(doc, query_plan, workspace)
            if query.strip():
                score = round(score + (2.5 * sem_score if not lexical_matched else 1.2 * sem_score), 4)
            if score <= 0 and query.strip():
                continue
            doc_scores.append((score, doc))
        doc_scores.sort(key=lambda item: (item[0], str(item[1].get("updated_at", ""))), reverse=True)
        try:
            scored = self._hydrate_current_search_candidates(
                root=root,
                identity=identity,
                workspace=workspace,
                scope=scope,
                doc_scores=doc_scores,
            )
        except RuntimeError as exc:
            return self._search_index_unavailable_result(
                query_plan,
                reason=str(exc),
            )
        scored.sort(key=lambda item: (item[0], item[2].updated_at), reverse=True)
        rerank_status: dict[str, Any] = {"status": "not_used", "reason": "not_needed"}
        if should_use_search_rerank(scored, rerank):
            reranked, rerank_status = rerank_search_results(query, query_plan, scored[:CENTRAL_SEARCH_RERANK_CANDIDATE_LIMIT])
            if reranked:
                order = {resource_id: index for index, resource_id in enumerate(reranked)}
                scored.sort(key=lambda item: (-(order.get(item[2].resource_id, len(order) + 1)), item[0], item[2].updated_at), reverse=True)
        try:
            scored = self._hydrate_current_search_candidates(
                root=root,
                identity=identity,
                workspace=workspace,
                scope=scope,
                doc_scores=[
                    (score, doc) for score, doc, _resource in scored
                ],
            )
        except RuntimeError as exc:
            return self._search_index_unavailable_result(
                query_plan,
                reason=str(exc),
            )
        candidate_scanned = len(scored)
        hit_counts = current_acl_index_hit_counts(
            [doc for _score, doc, _resource in scored],
            query_plan=query_plan,
            workspace=workspace,
            scope=scope,
            requested_labels=set(recall_hit_counts),
        )
        candidates = [
            central_candidate_payload(resource, doc, score, identity, workspace, query_plan)
            for score, doc, resource in scored[: max(0, limit)]
        ]
        version = self.store.read_json(root / "version.json", {})
        return {
            "status": "ok",
            "search_engine": "central_index",
            "resource_source": "central_search_index",
            "query_plan": query_plan,
            "resources": candidates,
            "does_not_return_raw_text": True,
            "catalog_version": str(version.get("catalog_version", "")),
            "permission_version": str(version.get("permission_version", "")),
            "candidate_pool_size": len(scored),
            "compact_candidate_pool_size": len(doc_scores),
            "manifest_hydrated_count": candidate_scanned,
            "candidate_first_hydration": True,
            "index_hit_counts": hit_counts,
            "candidate_scan_budget": CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
            "candidate_scanned": candidate_scanned,
            "truncated": bool(
                index_truncated
                or len(doc_scores) > CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
            ),
            "index_kind": CENTRAL_SEARCH_INDEX_KIND,
            "rerank": rerank_status,
        }

    def _empty_search_result(
        self,
        query_plan: dict[str, Any],
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "search_engine": "central_index",
            "resource_source": "central_search_index",
            "query_plan": query_plan,
            "resources": [],
            "does_not_return_raw_text": True,
            "catalog_version": self.catalog_version([], [], {}),
            "permission_version": self.permission_version([], []),
            "candidate_pool_size": 0,
            "compact_candidate_pool_size": 0,
            "manifest_hydrated_count": 0,
            "candidate_first_hydration": True,
            "index_hit_counts": {},
            "candidate_scan_budget": CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
            "candidate_scanned": 0,
            "truncated": False,
            "index_kind": CENTRAL_SEARCH_INDEX_KIND,
            "index_state": "empty_unmaterialized",
            "rerank": {
                "status": "not_used",
                "reason": "empty_catalog",
            },
        }

    def _search_index_unavailable_result(
        self,
        query_plan: dict[str, Any],
        *,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "status": "index_unavailable",
            "reason": reason,
            "retryable": True,
            "search_engine": "central_index",
            "resource_source": "central_search_index",
            "query_plan": query_plan,
            "resources": [],
            "does_not_return_raw_text": True,
            "catalog_version": "",
            "permission_version": "",
            "candidate_pool_size": 0,
            "compact_candidate_pool_size": 0,
            "manifest_hydrated_count": 0,
            "candidate_first_hydration": True,
            "index_hit_counts": {},
            "candidate_scan_budget": CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
            "candidate_scanned": 0,
            "truncated": False,
            "index_kind": CENTRAL_SEARCH_INDEX_KIND,
            "index_state": "maintenance_rebuild_required",
            "rerank": {
                "status": "not_used",
                "reason": "search_index_unavailable",
            },
        }

    def search_meta(self, identity: Identity, workspace: WorkspaceRecord | None = None) -> dict[str, Any]:
        if self._generic_authority_state == "empty":
            return {
                "status": "ok",
                "search_engine": "central_index",
                "resource_source": "central_search_index",
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "generated_at": "",
                "resource_count": 0,
                "catalog_version": self.catalog_version([], [], {}),
                "permission_version": self.permission_version([], []),
                "does_not_include_raw_text": True,
                "uses_loaded_compact_index": False,
                "index_state": "empty_unmaterialized",
            }
        if (
            self._generic_authority_state != "materialized"
            or not self.paths.team_search_current.is_file()
        ):
            return {
                "status": "index_unavailable",
                "reason": "generic_search_generation_missing",
                "retryable": True,
                "search_engine": "central_index",
                "resource_source": "central_search_index",
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "resource_count": 0,
                "catalog_version": "",
                "permission_version": "",
                "does_not_include_raw_text": True,
                "uses_loaded_compact_index": False,
                "index_state": "maintenance_rebuild_required",
            }
        try:
            with self.store.lock(
                timeout=CENTRAL_SEARCH_AUTHORITY_READ_LOCK_TIMEOUT_SECONDS
            ):
                root = self._active_search_root()
                version = self.store.read_json(root / "version.json", {})
                visible_count = count_acl_search_resources(
                    root / CENTRAL_SEARCH_ACL_INDEX_FILENAME,
                    expected_generation_id=str(
                        version.get("generation_id", "")
                    ),
                    partitions=sorted(
                        discover_principals(identity, workspace)
                    ),
                )
        except Exception as exc:
            return {
                "status": "index_unavailable",
                "reason": (
                    "generic_search_generation_unavailable:"
                    f"{type(exc).__name__}:{exc}"
                ),
                "retryable": True,
                "search_engine": "central_index",
                "resource_source": "central_search_index",
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "resource_count": 0,
                "catalog_version": "",
                "permission_version": "",
                "does_not_include_raw_text": True,
                "uses_loaded_compact_index": False,
                "index_state": "maintenance_rebuild_required",
            }
        return {
            "status": "ok",
            "search_engine": "central_index",
            "resource_source": "central_search_index",
            "schema_version": version.get("schema_version", CENTRAL_SEARCH_SCHEMA_VERSION),
            "generated_at": version.get("generated_at", ""),
            "resource_count": visible_count,
            "catalog_version": str(version.get("catalog_version", "")),
            "permission_version": str(version.get("permission_version", "")),
            "does_not_include_raw_text": True,
            "uses_loaded_compact_index": True,
        }

    def inspect_user_context(
        self,
        target_user_id: str,
        requester: Identity,
        workspace: WorkspaceRecord | None = None,
        limit: int = 20,
    ) -> dict[str, Any]:
        limit = min(50, max(1, int(limit or 20)))
        target_user_id = str(target_user_id).strip().casefold()
        profile = self.store.read_json(
            self.paths.team_users
            / f"{safe_name(target_user_id, 'user')}.json",
            {},
        )
        recall = self._load_user_inspect_recall(
            target_user_id,
            requester,
            workspace,
        )
        authorized_project_ids = governed_project_ids(workspace)
        resource_candidates = list(recall.get("resource_candidates", []))
        project_candidates = list(recall.get("project_candidates", []))
        visible_resources: list[ResourceManifest] = []
        visible_resource_project_ids: dict[str, list[str]] = {}
        resource_candidates_scanned = 0
        visible_resource_truncated = False
        for candidate in resource_candidates:
            resource_candidates_scanned += 1
            resource_id = str(candidate.get("resource_id", ""))
            resource = self.find_resource(resource_id)
            if (
                resource is None
                or resource.status == "revoked"
                or resource.owner_user_id != target_user_id
                or not can_discover(requester, resource, workspace)
            ):
                continue
            if len(visible_resources) >= limit:
                visible_resource_truncated = True
                continue
            visible_resources.append(resource)
            project_ids = [
                str(project_id)
                for project_id in candidate.get("project_ids", [])
                if str(project_id)
                and (
                    authorized_project_ids is None
                    or str(project_id) in authorized_project_ids
                )
            ]
            visible_resource_project_ids[resource.resource_id] = project_ids

        project_summaries: dict[str, dict[str, Any]] = {}

        def ensure_project(
            project: ProjectRecord,
            relation: str,
        ) -> dict[str, Any]:
            project_id = project.project_id
            summary = project_summaries.get(project_id)
            if summary is None:
                summary = {
                    "project_id": project_id,
                    "display_name": project.display_name,
                    "governance_state": project.governance_state,
                    "workspace_ids": list(project.workspace_ids),
                    "relations": [],
                    "visible_resource_count": 0,
                    "visible_capability_count": 0,
                    "resource_type_counts": {},
                    "sample_resources": [],
                    "updated_at": project.updated_at,
                }
                project_summaries[project_id] = summary
            if relation and relation not in summary["relations"]:
                summary["relations"].append(relation)
            return summary

        project_candidates_scanned = 0
        for candidate in project_candidates:
            project_candidates_scanned += 1
            project_id = str(candidate.get("project_id", ""))
            if (
                not project_id
                or (
                    authorized_project_ids is not None
                    and project_id not in authorized_project_ids
                )
            ):
                continue
            project = self.find_project(project_id)
            if project is None or project.status != "active":
                continue
            actual_relations: list[str] = []
            if project.created_by == target_user_id:
                actual_relations.append("project_creator")
            if target_user_id in {
                item.user_id for item in project.maintainers
            }:
                actual_relations.append("project_maintainer")
            if not actual_relations:
                continue
            if (
                authorized_project_ids is None
                and not project_access_allows(requester, project)
            ):
                continue
            for relation in actual_relations:
                ensure_project(project, relation)

        for resource in visible_resources:
            for project_id in visible_resource_project_ids.get(
                resource.resource_id, []
            ):
                project = self.find_project(project_id)
                if project is None or project.status != "active":
                    continue
                if (
                    authorized_project_ids is None
                    and not project_access_allows(requester, project)
                ):
                    # Resource and project permissions remain independent.
                    continue
                summary = ensure_project(project, "resource_owner")
                summary["visible_resource_count"] += 1
                if resource.source.metadata.get("central_view_route") == "capabilities":
                    summary["visible_capability_count"] += 1
                resource_type_counts = dict(summary["resource_type_counts"])
                resource_type_counts[resource.resource_type] = resource_type_counts.get(resource.resource_type, 0) + 1
                summary["resource_type_counts"] = resource_type_counts
                if len(summary["sample_resources"]) < 5:
                    summary["sample_resources"].append(
                        {
                            **compact_user_resource_entry(resource),
                            "exact_selector": exact_resource_selector(
                                resource
                            ),
                        }
                    )
                if resource.updated_at > str(summary.get("updated_at", "")):
                    summary["updated_at"] = resource.updated_at

        self_inspection = requester.user_id == target_user_id
        endpoints = self.store.read_json(self.paths.owner_endpoints, {"endpoints": {}}).get("endpoints", {})
        owner_endpoints = [
            {
                "endpoint_id": str(endpoint.get("endpoint_id", "")),
                "status": str(endpoint.get("status", "")),
                "url_registered": bool(str(endpoint.get("url", "")).strip()),
                "updated_at": str(endpoint.get("updated_at", "")),
            }
            for endpoint in endpoints.values()
            if self_inspection
            and endpoint.get("owner_user_id") == target_user_id
        ]
        visible_capabilities = [
            item
            for item in visible_resources
            if item.source.metadata.get("central_view_route") == "capabilities"
        ]
        profile_visible = bool(
            self_inspection
            or visible_resources
            or project_summaries
        )
        index_unavailable = (
            recall.get("index_state")
            == "maintenance_rebuild_required"
        )
        status = (
            "partial"
            if profile_visible and index_unavailable
            else "ok"
            if profile_visible
            else "index_unavailable"
            if index_unavailable
            else "not_found"
        )
        return {
            "status": status,
            "target_user": {
                "user_id": target_user_id,
                "exists": profile_visible,
                "display_name": str(profile.get("display_name", ""))
                if profile_visible
                else "",
                "team_id": str(profile.get("team_id", ""))
                if profile_visible
                else "",
                "updated_at": str(profile.get("updated_at", ""))
                if profile_visible
                else "",
            },
            "owner_endpoints": owner_endpoints,
            "projects": sorted(
                project_summaries.values(),
                key=lambda item: (int(item.get("visible_resource_count", 0)), str(item.get("updated_at", ""))),
                reverse=True,
            )[:limit],
            "resources": [
                {
                    **generic_user_inspect_resource_entry(item),
                    "exact_selector": exact_resource_selector(item),
                }
                for item in visible_resources[:limit]
            ],
            "capabilities": [
                {
                    **compact_user_resource_entry(item),
                    "exact_selector": exact_resource_selector(item),
                }
                for item in visible_capabilities[:limit]
            ],
            "counts": {
                "visible_projects": len(project_summaries),
                "visible_resources": len(visible_resources),
                "visible_capabilities": len(visible_capabilities),
                # Hidden cardinalities are intentionally not computed.  The
                # explicit zeros distinguish "not disclosed" from an omitted
                # field that older callers might misinterpret as unknown.
                "not_visible_project_count": 0,
                "not_visible_resource_count": 0,
            },
            "candidate_scan_budget": CENTRAL_USER_INSPECT_CANDIDATE_BUDGET,
            "candidate_scanned": resource_candidates_scanned,
            "project_candidate_scan_budget": (
                CENTRAL_USER_INSPECT_CANDIDATE_BUDGET
            ),
            "project_candidate_scanned": project_candidates_scanned,
            "truncated": bool(
                recall.get("resource_candidates_truncated", False)
                or recall.get("project_candidates_truncated", False)
                or visible_resource_truncated
                or len(project_summaries) > limit
            ),
            "catalog_version": str(recall.get("catalog_version", "")),
            "permission_version": str(
                recall.get("permission_version", "")
            ),
            "index_kind": CENTRAL_USER_INSPECT_SCHEMA_VERSION,
            "index_state": str(recall.get("index_state", "")),
            "permission_note": "资源与项目只从有界候选中定点读取，并在当前 ACL 下复核；不返回不可见资源的数量、标题、摘要或路径。",
            "does_not_return_raw_text": True,
        }

    def _load_user_inspect_recall(
        self,
        target_user_id: str,
        requester: Identity,
        workspace: WorkspaceRecord | None,
    ) -> dict[str, Any]:
        """Read one ACL-partitioned v5 slice without scanning a catalog."""

        empty = {
            "schema_version": CENTRAL_USER_INSPECT_SCHEMA_VERSION,
            "index_state": "maintenance_rebuild_required",
            "generation_id": "",
            "catalog_version": "",
            "permission_version": "",
            "target_user_id": target_user_id,
            "candidate_scan_budget": (
                CENTRAL_USER_INSPECT_CANDIDATE_BUDGET
            ),
            "resource_candidates": [],
            "resource_candidates_truncated": False,
            "project_candidates": [],
            "project_candidates_truncated": False,
        }
        if self._generic_authority_state == "empty":
            return {
                **empty,
                "index_state": "empty_unmaterialized",
            }
        if (
            self._generic_authority_state != "materialized"
            or not self.paths.team_search_current.is_file()
        ):
            return empty
        partitions = sorted(discover_principals(requester, workspace))
        encoded_partitions = json.dumps(
            partitions,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        connection: sqlite3.Connection | None = None
        try:
            # This is the same digest-closed immutable root used by Generic
            # search.  Inspect must not trust a plausible SQLite file merely
            # because current.json points at it.
            root = self._active_search_root()
            version = self.store.read_json(root / "version.json", {})
            generation_id = str(version.get("generation_id", ""))
            index_path = root / "user_inspect.sqlite3"
            uri = index_path.resolve().as_uri() + "?mode=ro&immutable=1"
            connection = sqlite3.connect(uri, uri=True)
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA query_only = ON")
            meta = {
                str(row["key"]): str(row["value"])
                for row in connection.execute(
                    "SELECT key, value FROM inspect_meta"
                )
            }
            if set(meta) != {
                "schema_version",
                "generation_id",
                "candidate_budget",
            } or (
                meta.get("schema_version")
                != CENTRAL_USER_INSPECT_SCHEMA_VERSION
                or meta.get("generation_id") != generation_id
                or int(meta.get("candidate_budget", "0") or 0)
                != CENTRAL_USER_INSPECT_CANDIDATE_BUDGET
            ):
                raise RuntimeError(
                    "central_user_inspect_index_metadata_invalid"
                )
            resource_rows = connection.execute(
                "SELECT resource_id, MAX(updated_at) AS updated_at, "
                "MAX(project_ids_json) AS project_ids_json "
                "FROM resource_candidates "
                "WHERE target_user_id=? AND partition_key IN "
                "(SELECT value FROM json_each(?)) "
                "GROUP BY resource_id "
                "ORDER BY updated_at DESC, resource_id DESC LIMIT ?",
                (
                    target_user_id,
                    encoded_partitions,
                    CENTRAL_USER_INSPECT_CANDIDATE_BUDGET + 1,
                ),
            ).fetchall()
            project_rows = connection.execute(
                "SELECT project_id, MAX(updated_at) AS updated_at, "
                "MAX(relations_json) AS relations_json "
                "FROM project_candidates "
                "WHERE target_user_id=? AND partition_key IN "
                "(SELECT value FROM json_each(?)) "
                "GROUP BY project_id "
                "ORDER BY updated_at DESC, project_id DESC LIMIT ?",
                (
                    target_user_id,
                    encoded_partitions,
                    CENTRAL_USER_INSPECT_CANDIDATE_BUDGET + 1,
                ),
            ).fetchall()
            resource_candidates: list[dict[str, Any]] = []
            for row in resource_rows[:CENTRAL_USER_INSPECT_CANDIDATE_BUDGET]:
                resource_id = str(row["resource_id"])
                project_ids = json.loads(str(row["project_ids_json"]))
                if (
                    not resource_id
                    or len(resource_id) > 256
                    or not isinstance(project_ids, list)
                    or len(project_ids) > 64
                    or any(
                        not isinstance(value, str)
                        or not value
                        or len(value) > 256
                        for value in project_ids
                    )
                ):
                    raise RuntimeError(
                        "central_user_inspect_resource_candidate_invalid"
                    )
                resource_candidates.append(
                    {
                        "resource_id": resource_id,
                        "project_ids": project_ids,
                        "updated_at": str(row["updated_at"]),
                    }
                )
            project_candidates: list[dict[str, Any]] = []
            for row in project_rows[:CENTRAL_USER_INSPECT_CANDIDATE_BUDGET]:
                project_id = str(row["project_id"])
                relations = json.loads(str(row["relations_json"]))
                if (
                    not project_id
                    or len(project_id) > 256
                    or not isinstance(relations, list)
                    or not set(relations).issubset(
                        {"project_creator", "project_maintainer"}
                    )
                ):
                    raise RuntimeError(
                        "central_user_inspect_project_candidate_invalid"
                    )
                project_candidates.append(
                    {
                        "project_id": project_id,
                        "relations": relations,
                        "updated_at": str(row["updated_at"]),
                    }
                )
            return {
                "schema_version": CENTRAL_USER_INSPECT_SCHEMA_VERSION,
                "index_state": "current",
                "generation_id": generation_id,
                "catalog_version": str(version.get("catalog_version", "")),
                "permission_version": str(
                    version.get("permission_version", "")
                ),
                "target_user_id": target_user_id,
                "candidate_scan_budget": (
                    CENTRAL_USER_INSPECT_CANDIDATE_BUDGET
                ),
                "resource_candidates": resource_candidates,
                "resource_candidates_truncated": len(resource_rows)
                > CENTRAL_USER_INSPECT_CANDIDATE_BUDGET,
                "project_candidates": project_candidates,
                "project_candidates_truncated": len(project_rows)
                > CENTRAL_USER_INSPECT_CANDIDATE_BUDGET,
            }
        except (
            OSError,
            json.JSONDecodeError,
            sqlite3.DatabaseError,
            KeyError,
            TypeError,
            ValueError,
            RuntimeError,
        ):
            return empty
        finally:
            if connection is not None:
                connection.close()

    def _candidate_ids_for_query(
        self,
        identity: Identity,
        query_plan: dict[str, Any],
        workspace: WorkspaceRecord | None,
        scope: str,
        *,
        root: Path | None = None,
    ) -> tuple[list[str], dict[str, int], bool]:
        root = root or self._active_search_root()
        signals: list[tuple[str, str, str]] = []
        for question_type in query_plan["question_types"]:
            signals.append(("question_type", question_type, "question_type"))
        for project_id in query_plan["project_hints"]:
            signals.append(("project", project_id, "project"))
        for user_id in query_plan["user_hints"]:
            signals.append(("user", user_id, "user"))
        for resource_type in query_plan["type_hints"]:
            signals.append(("type", resource_type, "type"))
        for term in query_plan["terms"]:
            signals.extend(
                [
                    ("tag", term, "tag"),
                    ("intent", term, "intent"),
                    ("entity", term, "entity"),
                    ("term", term, "term"),
                ]
            )
        if str(query_plan.get("query", "")).strip():
            seen_terms = set(query_plan["terms"])
            for extra_term in expand_query_terms(str(query_plan.get("query", "")), max_extra_terms=8):
                if extra_term not in seen_terms:
                    seen_terms.add(extra_term)
                    signals.append(("term", extra_term, "term"))
        required_project_ids: list[str] = []
        if scope in {"project", "workspace"} and workspace is None:
            return [], {}, False
        if scope in {"project", "workspace"} and workspace:
            authorized_project_ids = governed_project_ids(workspace)
            if authorized_project_ids is not None:
                required_project_ids = sorted(authorized_project_ids)
                if not required_project_ids:
                    return [], {}, False
            else:
                required_project_ids = [workspace.workspace_id]
            if not str(query_plan.get("query", "")).strip():
                signals.extend(
                    ("project", project_id, "scope_project")
                    for project_id in required_project_ids
                    if project_id
                )
        version = self.store.read_json(root / "version.json", {})
        generation_id = str(version.get("generation_id", ""))
        candidate_ids, hit_counts, truncated = read_acl_search_candidates(
            root / CENTRAL_SEARCH_ACL_INDEX_FILENAME,
            expected_generation_id=generation_id,
            partitions=sorted(discover_principals(identity, workspace)),
            signals=signals,
            required_project_ids=required_project_ids,
            candidate_budget=CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
        )
        if candidate_ids or str(query_plan.get("query", "")).strip():
            return candidate_ids, hit_counts, truncated
        default_signals = [
            ("type", resource_type, "project_defaults")
            for resource_type in [
                "project_rule",
                "cursor_rule",
                "workflow",
                "cursor_skill",
                "codex_skill",
            ]
        ]
        return read_acl_search_candidates(
            root / CENTRAL_SEARCH_ACL_INDEX_FILENAME,
            expected_generation_id=generation_id,
            partitions=sorted(discover_principals(identity, workspace)),
            signals=default_signals,
            required_project_ids=required_project_ids,
            candidate_budget=CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
        )

    def _hydrate_current_search_candidates(
        self,
        *,
        root: Path,
        identity: Identity,
        workspace: WorkspaceRecord | None,
        scope: str,
        doc_scores: list[tuple[float, dict[str, Any]]],
    ) -> list[tuple[float, dict[str, Any], ResourceManifest]]:
        """Fence bounded index candidates to one current authority snapshot.

        Generic authority mutations hold ``JsonStore.lock`` until the new
        immutable generation pointer is published.  Search only holds that
        lock for bounded Manifest hydration, never while an LLM reranker runs.
        A concurrent mutation therefore yields a retryable unavailable result
        instead of mixing an old posting set with new ACL facts.
        """

        try:
            with self.store.lock(
                timeout=CENTRAL_SEARCH_AUTHORITY_READ_LOCK_TIMEOUT_SECONDS
            ):
                if self._active_search_root() != root:
                    raise RuntimeError(
                        "central_search_authority_generation_changed"
                    )
                hydrated: list[
                    tuple[float, dict[str, Any], ResourceManifest]
                ] = []
                for score, doc in doc_scores[
                    :CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
                ]:
                    resource = self.find_resource(
                        str(doc.get("resource_id", ""))
                    )
                    if resource is None or not search_doc_authority_is_current(
                        doc,
                        resource,
                    ):
                        raise RuntimeError(
                            "central_search_generation_authority_stale"
                        )
                    if not can_discover(identity, resource, workspace):
                        continue
                    if not resource_matches_search_scope(
                        resource,
                        doc,
                        scope,
                        workspace,
                    ):
                        continue
                    hydrated.append((score, doc, resource))
                return hydrated
        except TimeoutError as exc:
            raise RuntimeError(
                "central_search_authority_update_in_progress"
            ) from exc

    def _user_aliases(self) -> dict[str, list[str]]:
        aliases: dict[str, list[str]] = {}
        for path in iter_json_files(self.paths.team_users):
            payload = self.store.read_json(path, {})
            user_id = str(payload.get("user_id", ""))
            if not user_id:
                continue
            values = [user_id, str(payload.get("display_name", ""))]
            aliases[user_id] = [item for item in values if item]
        return aliases

    def rebuild_overview(self, resources: list[ResourceManifest] | None = None) -> None:
        resources = resources if resources is not None else self.list_resources(include_revoked=False)
        projects = self.list_projects()
        steward_actions = self.list_steward_actions()
        maintenance_jobs = [self.store.read_json(path, {}) for path in iter_json_files(self.paths.team_maintenance_jobs)]
        users = [item for item in (self.store.read_json(path, {}) for path in iter_json_files(self.paths.team_users)) if item.get("user_id")]
        capabilities = [self.store.read_json(path, {}) for path in iter_json_files(self.paths.team_capabilities)]
        generated_at = now_iso()
        self.store.write_json(
            self.paths.team_overview_root / "index.json",
            {
                "generated_at": generated_at,
                "catalog_version": self.catalog_version(resources, projects),
                "permission_version": self.permission_version(resources, projects),
                "counts": {
                    "resources": len(resources),
                    "projects": len(projects),
                    "users": len(users),
                    "capabilities": len(capabilities),
                    "steward_actions": len(steward_actions),
                    "maintenance_jobs": len(maintenance_jobs),
                },
                "views": [
                    "resources",
                    "projects",
                    "users",
                    "capabilities",
                    "timeline",
                    "indexes",
                ],
            },
        )
        self.store.write_json(self.paths.team_overview_root / "resources.json", {"generated_at": generated_at, "resources": [catalog_entry(item) for item in resources]})
        self.store.write_json(self.paths.team_overview_root / "projects.json", {"generated_at": generated_at, "projects": [project_entry(item) for item in projects]})
        self.store.write_json(self.paths.team_overview_root / "users.json", {"generated_at": generated_at, "users": users})
        self.store.write_json(self.paths.team_overview_root / "capabilities.json", {"generated_at": generated_at, "capabilities": capabilities})

    def _sync_capability_record(self, resource: ResourceManifest) -> None:
        path = self.paths.team_capabilities / f"{safe_name(resource.resource_id, 'capability')}.json"
        if resource.source.metadata.get("central_view_route") != "capabilities" or resource.status == "revoked":
            if path.exists():
                path.unlink()
            return
        self.store.write_json(
            path,
            {
                "capability_id": resource.resource_id,
                "resource_id": resource.resource_id,
                "title": resource.title,
                "resource_type": resource.resource_type,
                "owner_user_id": resource.owner_user_id,
                "tags": resource.content_index.tags,
                "intents": resource.content_index.intents,
                "status": resource.status,
                "created_at": resource.created_at,
                "updated_at": resource.updated_at,
            },
        )

    def _apply_raw_resource_steward_decision(
        self,
        resource: ResourceManifest,
        raw_decision: dict[str, Any],
        before: dict[str, Any],
        project: ProjectRecord | None,
        *,
        already_locked: bool = False,
    ) -> None:
        decision, errors = validate_steward_decision(raw_decision)
        if errors:
            self._mark_steward_pending(
                resource,
                action_type="llm_invalid_response",
                reason="Central Steward LLM 返回结构不符合 schema，资源已保留在 resources 并等待重试。",
                before=before,
                raw_decision=raw_decision,
                errors=errors,
            )
            return

        if decision["confidence"] < CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE:
            self._mark_steward_pending(
                resource,
                action_type="llm_low_confidence",
                reason=(
                    "Central Steward LLM 置信度低于自动应用阈值，资源已保留在 resources 并等待重试。"
                ),
                before=before,
                raw_decision=raw_decision,
                errors=[f"confidence_below_apply_threshold:{decision['confidence']}"],
            )
            return

        existing_ids = {
            item.resource_id
            for item in self.list_resources(include_revoked=False)
            if item.resource_id != resource.resource_id
        }
        decision["duplicate_hint"] = filter_duplicate_hint(decision["duplicate_hint"], existing_ids)

        preferred_route = engineering_view_route_preference(resource, decision["view_route"])
        if preferred_route != decision["view_route"]:
            decision["reason"] = (
                f"{decision['reason']}；工程层依据 resource_type、route_hint、title/tags/intents "
                f"将中央视图纠偏为 {preferred_route}。"
            )
            decision["view_route"] = preferred_route

        if decision["view_route"] == "projects" and project is None:
            project = self._ensure_project_for_resource(
                resource,
                already_locked=already_locked,
            )

        guard = route_guard(decision["view_route"], project)
        if guard:
            decision["view_route"] = guard["view_route"]
            decision["risk_flags"] = merge_unique(decision["risk_flags"], [guard["risk_flag"]])
            decision["reason"] = f"{decision['reason']}；{guard['reason']}"

        original_confidence = float(resource.quality.confidence)
        existing_source_index = resource.source.metadata.get(
            "central_source_content_index"
        )
        if (
            resource.source.metadata.get("central_steward_status")
            != "classified"
            or not isinstance(existing_source_index, dict)
        ):
            # Steward output is a governed projection, not a replacement for
            # producer evidence.  Preserve the bounded source index so later
            # semantic normalization cannot erase the terms that originally
            # made this resource discoverable.
            resource.source.metadata["central_source_content_index"] = {
                "summary": compact_search_text(
                    resource.content_index.summary,
                    1000,
                ),
                "tags": normalized_search_values(
                    resource.content_index.tags
                ),
                "intents": normalized_search_values(
                    resource.content_index.intents
                ),
                "examples": [
                    compact_search_text(item, 240)
                    for item in resource.content_index.examples[:3]
                    if item
                ],
            }
        resource.content_index.summary = decision["summary"]
        resource.content_index.tags = decision["tags"]
        resource.content_index.intents = decision["intents"]
        if decision["examples"]:
            resource.content_index.examples = decision["examples"]
        resource.quality.confidence = decision["confidence"]
        resource.quality.review_state = "central_steward_llm_applied"
        resource.source.metadata["central_steward_status"] = "classified"
        resource.source.metadata["central_steward_source"] = "central_steward_llm"
        resource.source.metadata["central_steward_schema_version"] = decision["schema_version"]
        resource.source.metadata["central_view_route"] = decision["view_route"]
        resource.source.metadata["central_view_reason"] = decision["reason"]
        if decision["recommend_reason"]:
            resource.source.metadata["central_recommend_reason"] = decision["recommend_reason"]
        if decision["applicability"]:
            resource.source.metadata["central_applicability"] = decision["applicability"]
        if decision["anti_applicability"]:
            resource.source.metadata["central_anti_applicability"] = decision["anti_applicability"]
        if decision["risk_flags"]:
            resource.source.metadata["central_risk_flags"] = decision["risk_flags"]
        if project:
            resource.source.metadata["matched_project_id"] = project.project_id
            resource.source.metadata[
                "matched_project_governance_state"
            ] = project.governance_state
            if project.governance_state == "public":
                resource.source.metadata["matched_public_project_id"] = project.project_id
        if decision["view_route"] == "projects":
            resource.space = "project"  # type: ignore[assignment]
            resource.visibility = "project"
        elif decision["view_route"] == "capabilities":
            resource.space = "team"  # type: ignore[assignment]
            resource.visibility = "team"
        resource.updated_at = now_iso()

        after = resource_state(resource)
        queued_jobs = self._enqueue_steward_decision_jobs(resource, decision, project)
        self._write_steward_action(
            "llm_classification",
            target_id=resource.resource_id,
            reason=decision["reason"],
            payload={
                "resource_id": resource.resource_id,
                "project_id": project.project_id if project else "",
                "project_governance_state": (
                    project.governance_state if project else ""
                ),
                "view_route": decision["view_route"],
                "before": before,
                "after": after,
                "risk_flags": decision["risk_flags"],
                "maintenance_actions": decision["maintenance_actions"],
                "duplicate_hint": decision["duplicate_hint"],
                "recommend_reason": decision["recommend_reason"],
                "applicability": decision["applicability"],
                "anti_applicability": decision["anti_applicability"],
                "maintenance_job_ids": [item.job_id for item in queued_jobs],
                "source": "central_steward_llm",
                "schema_version": decision["schema_version"],
                "applied": True,
            },
        )
        self._write_steward_action(
            "rerank",
            target_id=resource.resource_id,
            reason="Central Steward LLM 输出推荐置信度，工程层校验范围后应用。",
            payload={
                "resource_id": resource.resource_id,
                "view_route": decision["view_route"],
                "before_confidence": original_confidence,
                "after_confidence": resource.quality.confidence,
                "source": "central_steward_llm",
                "recommend_reason": decision["recommend_reason"],
                "applied": True,
            },
        )
        if guard:
            self._write_steward_action(
                "route_guard",
                target_id=resource.resource_id,
                reason=guard["reason"],
                payload={**guard, "resource_id": resource.resource_id, "source": "engineering_boundary", "applied": True},
                created_by="central_steward_system",
            )
        if decision["view_route"] == "capabilities":
            self._write_steward_action(
                "capability_promotion",
                target_id=resource.resource_id,
                reason="Central Steward LLM 将该资源分类到团队能力视图。",
                payload={
                    "resource_id": resource.resource_id,
                    "capability_tags": resource.content_index.tags,
                    "source": "central_steward_llm",
                    "applied": True,
                },
            )
        if decision["risk_flags"]:
            self._write_steward_action(
                "risk_hint",
                target_id=resource.resource_id,
                reason="Central Steward LLM 输出风险提示，工程层记录为治理线索。",
                payload={
                    "resource_id": resource.resource_id,
                    "risk_flags": decision["risk_flags"],
                    "applicability": decision["applicability"],
                    "anti_applicability": decision["anti_applicability"],
                    "maintenance_job_ids": [item.job_id for item in queued_jobs if item.job_type == CENTRAL_STEWARD_RISK_REVIEW_JOB_TYPE],
                    "source": "central_steward_llm",
                    "applied": True,
                },
            )
        if decision["duplicate_hint"]:
            self._write_steward_action(
                "duplicate_hint",
                target_id=resource.resource_id,
                reason=decision["duplicate_hint"].get("reason", "Central Steward LLM 输出重复资源提示。"),
                payload={
                    **decision["duplicate_hint"],
                    "maintenance_job_ids": [item.job_id for item in queued_jobs if item.job_type == CENTRAL_STEWARD_MERGE_PROPOSAL_JOB_TYPE],
                    "source": "central_steward_llm",
                    "applied": True,
                },
            )
        if decision["maintenance_actions"]:
            self._write_steward_action(
                "maintenance_action",
                target_id=resource.resource_id,
                reason="Central Steward LLM 输出维护动作，工程层记录为后续自动整理输入。",
                payload={
                    "resource_id": resource.resource_id,
                    "actions": decision["maintenance_actions"],
                    "maintenance_job_ids": [
                        item.job_id
                        for item in queued_jobs
                        if item.job_type.startswith("central_steward_action_")
                    ],
                    "source": "central_steward_llm",
                    "applied": True,
                },
            )

    def _enqueue_steward_decision_jobs(
        self,
        resource: ResourceManifest,
        decision: dict[str, Any],
        project: ProjectRecord | None,
    ) -> list[MaintenanceJob]:
        jobs: list[MaintenanceJob] = []
        if decision["risk_flags"]:
            jobs.append(
                self._enqueue_steward_maintenance_job(
                    CENTRAL_STEWARD_RISK_REVIEW_JOB_TYPE,
                    resource.resource_id,
                    "Central Steward LLM 输出风险提示，排入中央服维护队列用于后续治理。",
                    {
                        "risk_flags": decision["risk_flags"],
                        "view_route": decision["view_route"],
                        "applicability": decision["applicability"],
                        "anti_applicability": decision["anti_applicability"],
                        "recommended_next_action": "inspect_before_loading_or_promoting",
                    },
                    priority=priority_for_risk_flags(decision["risk_flags"]),
                )
            )
        if decision["duplicate_hint"]:
            jobs.append(
                self._enqueue_steward_maintenance_job(
                    CENTRAL_STEWARD_MERGE_PROPOSAL_JOB_TYPE,
                    resource.resource_id,
                    decision["duplicate_hint"].get("reason", "Central Steward LLM 发现疑似重复资源。"),
                    merge_proposal_payload(resource, decision["duplicate_hint"]),
                    priority=priority_for_confidence(decision["duplicate_hint"].get("confidence", 0.5)),
                )
            )
        if should_suggest_official_resource(resource, project, decision):
            jobs.append(
                self._enqueue_steward_maintenance_job(
                    CENTRAL_STEWARD_OFFICIAL_CANDIDATE_JOB_TYPE,
                    resource.resource_id,
                    "Central Steward LLM 判断该资源可作为公共项目官方资源候选，等待项目负责人确认。",
                    {
                        "project_id": project.project_id if project else "",
                        "project_governance_state": (
                            project.governance_state if project else ""
                        ),
                        "project_maintainers": [item.user_id for item in project.maintainers] if project else [],
                        "recommended_next_action": "add_project_official_resource_after_maintainer_confirmation",
                        "requires_project_maintainer_confirmation": True,
                    },
                    priority="normal",
                )
            )
        for action in decision["maintenance_actions"]:
            jobs.append(
                self._enqueue_steward_maintenance_job(
                    f"central_steward_action_{action['action_type']}",
                    resource.resource_id,
                    action["reason"],
                    {
                        "action_type": action["action_type"],
                        "view_route": decision["view_route"],
                        "related_resource_ids": decision["duplicate_hint"].get("resource_ids", []),
                        "risk_flags": decision["risk_flags"],
                    },
                    priority=action["priority"],
                )
            )
        return jobs

    def _enqueue_steward_maintenance_job(
        self,
        job_type: str,
        resource_id: str,
        reason: str,
        payload: dict[str, Any],
        priority: str = "normal",
        created_by: str = "central_steward",
    ) -> MaintenanceJob:
        job_payload = {
            "resource_id": resource_id,
            "priority": priority if priority in {"low", "normal", "high"} else "normal",
            "source": "central_steward_llm",
            **payload,
        }
        fingerprint = json.dumps(
            {"job_type": job_type, "resource_id": resource_id}
            if job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE
            else {
                "job_type": job_type,
                "resource_id": resource_id,
                "reason": reason,
                "payload": job_payload,
            },
            ensure_ascii=False,
            sort_keys=True,
        )
        job_id = stable_id("job", fingerprint)
        path = self.paths.team_maintenance_jobs / f"{safe_name(job_id, 'job')}.json"
        existing = maintenance_job_from_dict(self.store.read_json(path, {})) if path.exists() else None
        preserve_active_attempt = bool(
            existing
            and existing.status in {"queued", "running", "retryable"}
        )
        job = MaintenanceJob(
            job_id=job_id,
            job_type=job_type,
            status=(existing.status if preserve_active_attempt else "queued"),
            reason=reason,
            payload=job_payload,
            created_by=created_by,
            created_at=existing.created_at if existing else now_iso(),
            attempt_count=(
                existing.attempt_count if preserve_active_attempt else 0
            ),
            retry_after_epoch=(
                existing.retry_after_epoch if preserve_active_attempt else 0
            ),
        )
        job.updated_at = now_iso()
        self.store.write_json(path, job)
        return job

    def _steward_payload(self, resource: ResourceManifest, project: ProjectRecord | None) -> dict[str, Any]:
        existing_resources = [steward_related_entry(item) for item in self._related_resources_for_steward(resource, project)]
        projects = [project_entry(item) for item in self.list_projects()]
        return {
            "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
            "resource": self._steward_resource_payload(resource),
            "matched_project": project_entry(project) if project else None,
            "known_projects": projects,
            "existing_resources": existing_resources,
            "existing_resource_selection": {
                "strategy": "project_user_type_tag_intent_overlap_then_quality",
                "limit": CENTRAL_STEWARD_MAX_RELATED_RESOURCES,
                "purpose": "供 Central Steward 做重复提示、能力归并和视图路由判断；不要引用列表外资源作为 duplicate_hint。",
            },
            "resource_type_guidelines": resource_type_guidelines(),
            "view_route_guidelines": view_route_guidelines(),
            "governance_objectives": {
                "classify": "把资源稳定分到 projects/users/capabilities 三类中央视图。",
                "normalize": "优先复用客户端预处理的 summary、tags、intents、examples 和 project_context_role，只做治理级归一，降低同义词膨胀。",
                "recommend": "说明什么任务场景应推荐该资源，以及哪些场景不应推荐。",
                "deduplicate": "当资源与 existing_resources 中资源高度相似时输出 duplicate_hint。",
                "maintain": "输出可执行的后续维护动作，例如 refresh、merge、split、deprecate、promote、owner_confirm。",
                "protect": "识别敏感、过期、权限边界不清、项目身份不足、冲突或重复等治理风险。",
            },
            "risk_flag_guidelines": risk_flag_guidelines(),
            "maintenance_action_guidelines": maintenance_action_guidelines(),
            "engineering_boundaries": {
                "allowed_view_routes": ["projects", "users", "capabilities"],
                "projects_route_means_project_dimension_not_public_only": True,
                "public_project_requires_maintainer_confirmation": True,
                "raw_source_text_is_not_available": True,
                "client_preprocessed_manifest_fields_should_be_reused": True,
                "central_steward_should_not_re_summarize_raw_files": True,
                "human_review_is_not_required": True,
                "low_confidence_apply_threshold": CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE,
                "risk_flags_are_governance_hints_not_permission_changes": True,
                "risk_flags_affect_recommendation_and_create_maintenance_jobs": True,
                "duplicate_hints_must_reference_existing_resources": True,
                "duplicate_hints_create_merge_proposal_jobs_not_auto_merge": True,
                "maintenance_actions_create_queue_jobs": True,
            },
        }

    def _steward_batch_payload(
        self,
        pending_items: list[
            tuple[
                MaintenanceJob,
                ResourceManifest,
                dict[str, Any],
                ProjectRecord | None,
                str,
            ]
        ],
    ) -> dict[str, Any]:
        resources = [resource for _, resource, _, _, _ in pending_items]
        projects = [project_entry(item) for item in self.list_projects()]
        related_resources = [
            steward_related_entry(item)
            for item in self._related_resources_for_steward_batch(
                [
                    (resource, project)
                    for _, resource, _, project, _ in pending_items
                ]
            )
        ]
        return {
            "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
            "resources": [
                {
                    **self._steward_resource_payload(resource),
                    "matched_project": project_entry(project) if project else None,
                    "engineering_route_preference": engineering_view_route_preference(resource, "users"),
                }
                for _, resource, _, project, _ in pending_items
            ],
            "known_projects": projects,
            "related_resources": related_resources,
            "batch_size": len(resources),
            "batch_rules": {
                "output_decisions_for_every_resource_id": True,
                "one_failed_or_uncertain_resource_must_not_block_the_batch": True,
                "do_not_repeat_related_resources_inside_each_decision": True,
                "reuse_client_preprocessed_manifest_fields": True,
            },
            "resource_type_guidelines": resource_type_guidelines(),
            "view_route_guidelines": view_route_guidelines(),
            "governance_objectives": {
                "classify": "把每个资源稳定分到 projects/users/capabilities 三类中央视图。",
                "normalize": "优先复用客户端预处理的 summary、tags、intents、examples 和 project_context_role，只做治理级归一。",
                "recommend": "说明什么任务场景应推荐该资源，以及哪些场景不应推荐。",
                "deduplicate": "当资源与 related_resources 中资源高度相似时输出 duplicate_hint。",
                "maintain": "输出可执行的后续维护动作，例如 refresh、merge、split、deprecate、promote、owner_confirm。",
                "protect": "识别敏感、过期、权限边界不清、项目身份不足、冲突或重复等治理风险。",
            },
            "risk_flag_guidelines": risk_flag_guidelines(),
            "maintenance_action_guidelines": maintenance_action_guidelines(),
            "engineering_boundaries": {
                "allowed_view_routes": ["projects", "users", "capabilities"],
                "raw_source_text_is_not_available": True,
                "client_preprocessed_manifest_fields_should_be_reused": True,
                "central_steward_should_not_re_summarize_raw_files": True,
                "related_resources_are_ultra_compact_candidates_only": True,
                "batch_decisions_are_validated_independently": True,
                "low_confidence_apply_threshold": CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE,
                "risk_flags_are_governance_hints_not_permission_changes": True,
                "duplicate_hints_must_reference_related_resources": True,
                "duplicate_hints_create_merge_proposal_jobs_not_auto_merge": True,
            },
        }

    def _steward_resource_payload(self, resource: ResourceManifest) -> dict[str, Any]:
        return {
            "resource_id": resource.resource_id,
            "resource_type": resource.resource_type,
            "title": resource.title,
            "description": resource.description,
            "owner_user_id": resource.owner_user_id,
            "space": resource.space,
            "visibility": resource.visibility,
            "workspace_id": resource.workspace_id,
            "source": {
                "source_type": resource.source.source_type,
                "relative_path": resource.source.relative_path,
                "path_display": resource.source.path_display,
                "repo_fingerprint": resource.source.repo_fingerprint,
                "metadata": resource.source.metadata,
            },
            "content_index": {
                "summary": resource.content_index.summary,
                "tags": resource.content_index.tags,
                "intents": resource.content_index.intents,
                "examples": resource.content_index.examples[:3],
            },
            "quality": to_plain(resource.quality),
            "access": {
                "discover": resource.access.discover,
                "read": resource.access.read,
                "publish_state": resource.access.publish_state,
            },
        }

    def _related_resources_for_steward(
        self,
        resource: ResourceManifest,
        project: ProjectRecord | None,
    ) -> list[ResourceManifest]:
        candidates = [
            item
            for item in self.list_resources(include_revoked=False)
            if item.resource_id != resource.resource_id
        ]
        scored = [(related_resource_score(resource, item, project), item) for item in candidates]
        scored.sort(key=lambda pair: (pair[0], pair[1].updated_at), reverse=True)
        return [item for score, item in scored if score > 0][:CENTRAL_STEWARD_MAX_RELATED_RESOURCES]

    def _related_resources_for_steward_batch(
        self,
        resources_with_projects: list[tuple[ResourceManifest, ProjectRecord | None]],
    ) -> list[ResourceManifest]:
        resource_ids = {resource.resource_id for resource, _ in resources_with_projects}
        candidates = [
            item
            for item in self.list_resources(include_revoked=False)
            if item.resource_id not in resource_ids
        ]
        scored: list[tuple[float, ResourceManifest]] = []
        for candidate in candidates:
            score = max(
                (related_resource_score(resource, candidate, project) for resource, project in resources_with_projects),
                default=0.0,
            )
            if score > 0:
                scored.append((score, candidate))
        scored.sort(key=lambda pair: (pair[0], pair[1].updated_at), reverse=True)
        return [item for score, item in scored][:CENTRAL_STEWARD_MAX_RELATED_RESOURCES]

    def _ensure_project_for_resource(
        self,
        resource: ResourceManifest,
        *,
        already_locked: bool = False,
    ) -> ProjectRecord | None:
        if self._project_service is None:
            raise RuntimeError("central_project_service_required")
        return self._project_service.ensure_for_resource(
            resource,
            _already_locked=already_locked,
        )

    def _mark_steward_pending(
        self,
        resource: ResourceManifest,
        action_type: str,
        reason: str,
        before: dict[str, Any],
        raw_decision: dict[str, Any] | None,
        errors: list[str] | None = None,
    ) -> None:
        fallback_route = engineering_pending_view_route(resource)
        if (
            fallback_route == "projects"
            and self.find_project_for_resource(resource) is None
        ):
            fallback_route = "users"
        resource.source.metadata["central_steward_status"] = "pending"
        resource.source.metadata["central_steward_source"] = "central_steward_llm_required"
        resource.source.metadata["central_view_route"] = fallback_route
        resource.source.metadata["central_view_reason"] = (
            f"{reason}；中央服先按工程规则写入 {fallback_route} 临时视图，等待 Central Steward LLM 后续治理。"
        )
        resource.source.metadata["central_view_route_source"] = "engineering_pending_fallback"
        resource.quality.review_state = "central_steward_pending"
        resource.updated_at = now_iso()
        retry_job = self._enqueue_steward_maintenance_job(
            CENTRAL_STEWARD_RETRY_JOB_TYPE,
            resource.resource_id,
            reason,
            {
                "failure_type": action_type,
                "errors": errors or [],
                "retryable": True,
                "raw_decision_available": bool(raw_decision),
            },
            priority="normal" if action_type == "llm_required_but_unavailable" else "high",
            created_by="central_steward_system",
        )
        self._write_steward_action(
            action_type,
            target_id=resource.resource_id,
            reason=reason,
            payload={
                "resource_id": resource.resource_id,
                "before": before,
                "after": resource_state(resource),
                "raw_decision": raw_decision or {},
                "errors": errors or [],
                "maintenance_job_id": retry_job.job_id,
                "source": "central_steward_llm_required",
                "applied": False,
                "retryable": True,
            },
            created_by="central_steward_system",
        )

    def _write_steward_action(
        self,
        action_type: str,
        target_id: str,
        reason: str,
        payload: dict[str, Any],
        created_by: str = "central_steward_llm",
    ) -> None:
        action_id = stable_id("action", f"{action_type}:{target_id}:{now_iso()}")
        self.store.write_json(
            self.paths.team_steward_actions / f"{safe_name(action_id, 'action')}.json",
            {
                "action_id": action_id,
                "action_type": action_type,
                "target_id": target_id,
                "reason": reason,
                "payload": payload,
                "created_by": created_by,
                "created_at": now_iso(),
            },
        )

    def _write_maintenance_job(self, job: MaintenanceJob) -> None:
        self.store.write_json(self.paths.team_maintenance_jobs / f"{safe_name(job.job_id, 'job')}.json", job)

    def _read_maintenance_job(
        self,
        job_id: str,
    ) -> MaintenanceJob | None:
        path = self.paths.team_maintenance_jobs / (
            f"{safe_name(job_id, 'job')}.json"
        )
        if not path.is_file():
            return None
        return maintenance_job_from_dict(self.store.read_json(path, {}))

    def _write_authorized_summary_snapshot(self, resource: ResourceManifest) -> None:
        if resource.content_strategy.snapshot_policy not in {"summary_only", "approved_excerpt", "full_snapshot"}:
            return
        if not resource.content_index.summary:
            return
        self.store.write_json(
            self.paths.team_authorized_summaries / f"{safe_name(resource.resource_id, 'summary')}.json",
            {
                "resource_id": resource.resource_id,
                "snapshot_type": "authorized_summary",
                "summary": resource.content_index.summary,
                "source_hash": resource.source.last_known_hash,
                "owner_user_id": resource.owner_user_id,
                "created_at": now_iso(),
            },
        )

def iter_json_files(directory: Path) -> list[Path]:
    if not directory.exists():
        return []
    return sorted(path for path in directory.glob("*.json") if path.is_file())


def clear_json_files(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for path in directory.glob("*.json"):
        if path.is_file():
            path.unlink()


def clear_index_files(directory: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    for pattern in ("*.json", "*.jsonl"):
        for path in directory.glob(pattern):
            if path.is_file():
                path.unlink()


def remove_index_tree(directory: Path) -> None:
    if directory.exists():
        shutil.rmtree(directory)


def resource_path(directory: Path, resource_id: str) -> Path:
    return directory / f"{safe_name(resource_id, 'resource')}.json"


def normalized_artifact_members(values: Any) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    source = values if isinstance(values, list) else []
    for item in source:
        if not isinstance(item, dict):
            continue
        relative = str(item.get("relative_path", "")).strip().replace("\\", "/")
        if not relative or relative.startswith("/") or re.match(r"^[A-Za-z]:", relative) or ".." in Path(relative).parts:
            continue
        result.append(
            {
                "relative_path": relative,
                "content_hash": str(item.get("content_hash", ""))[:160],
                "title": " ".join(str(item.get("title", Path(relative).stem)).split())[:300],
                "document_role": str(item.get("document_role", "unknown"))[:80],
                "module_terms": [str(value)[:120] for value in string_list(item.get("module_terms"))[:30]],
            }
        )
    return merge_artifact_members([], result)


def merge_artifact_members(existing: Any, incoming: Any) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for item in [*(existing if isinstance(existing, list) else []), *(incoming if isinstance(incoming, list) else [])]:
        if not isinstance(item, dict) or not item.get("relative_path"):
            continue
        relative = str(item["relative_path"]).replace("\\", "/")
        current = dict(merged.get(relative, {}))
        merged[relative] = {
            **current,
            **item,
            "relative_path": relative,
            "module_terms": merge_unique(current.get("module_terms", []), item.get("module_terms", []))[:30],
        }
    return [merged[key] for key in sorted(merged)][:100]


def project_path(directory: Path, project_id: str) -> Path:
    return directory / f"{safe_name(project_id, 'project')}.json"


def publish_immutable_directory(staging: Path, target: Path) -> None:
    """Publish an absent immutable directory with bounded Windows retries."""

    for attempt in range(80):
        try:
            os.replace(staging, target)
            return
        except PermissionError:
            if target.exists():
                raise FileExistsError(
                    f"central_search_generation_target_exists:{target.name}"
                )
            if attempt >= 79:
                raise
            time.sleep(min(0.05, 0.001 * (attempt + 1)))


def write_search_docs(store: JsonStore, directory: Path, docs: list[dict[str, Any]]) -> None:
    if not docs:
        return
    shard = directory / "shard_00.jsonl"
    for doc in sorted(docs, key=lambda item: item["resource_id"]):
        store.append_jsonl(shard, doc)


def read_search_docs(directory: Path) -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []
    for path in sorted(directory.glob("*.jsonl")):
        if not path.is_file():
            continue
        for line in path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            try:
                item = json.loads(line)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and item.get("resource_id"):
                docs.append(item)
    return docs


def search_query_hints_payload(
    *,
    generation_id: str,
    projects: list[ProjectRecord],
    user_aliases: dict[str, list[str]],
) -> dict[str, Any]:
    def unique_strings(values: list[str]) -> list[str]:
        return list(
            dict.fromkeys(
                str(item).strip()
                for item in values
                if str(item).strip()
            )
        )

    return {
        "schema_version": CENTRAL_SEARCH_QUERY_HINTS_SCHEMA_VERSION,
        "generation_id": generation_id,
        "projects": [
            {
                "project_id": project.project_id,
                "display_name": project.display_name,
                "aliases": unique_strings(project.aliases),
                "workspace_ids": unique_strings(project.workspace_ids),
                "repo_fingerprints": unique_strings(
                    project.repo_fingerprints
                ),
            }
            for project in sorted(projects, key=lambda item: item.project_id)
            if project.project_id
        ],
        "user_aliases": [
            {
                "user_id": user_id,
                "aliases": unique_strings(aliases),
            }
            for user_id, aliases in sorted(user_aliases.items())
            if user_id
        ],
    }


def read_search_query_hints(
    path: Path,
    *,
    expected_generation_id: str,
) -> tuple[list[ProjectRecord], dict[str, list[str]]]:
    if not path.is_file():
        raise RuntimeError("central_search_query_hints_missing")
    if path.stat().st_size > CENTRAL_SEARCH_QUERY_HINTS_MAX_BYTES:
        raise RuntimeError("central_search_query_hints_oversized")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError("central_search_query_hints_invalid") from exc
    if not isinstance(payload, dict) or set(payload) != {
        "schema_version",
        "generation_id",
        "projects",
        "user_aliases",
    }:
        raise RuntimeError("central_search_query_hints_schema_invalid")
    if (
        payload.get("schema_version")
        != CENTRAL_SEARCH_QUERY_HINTS_SCHEMA_VERSION
        or payload.get("generation_id") != expected_generation_id
        or not isinstance(payload.get("projects"), list)
        or not isinstance(payload.get("user_aliases"), list)
    ):
        raise RuntimeError("central_search_query_hints_metadata_invalid")

    def closed_strings(value: Any, *, limit: int = 128) -> list[str]:
        if (
            not isinstance(value, list)
            or len(value) > limit
            or any(
                not isinstance(item, str)
                or not item.strip()
                or len(item) > 512
                for item in value
            )
        ):
            raise RuntimeError("central_search_query_hints_strings_invalid")
        normalized = [item.strip() for item in value]
        if len(set(normalized)) != len(normalized):
            raise RuntimeError("central_search_query_hints_strings_duplicate")
        return normalized

    projects: list[ProjectRecord] = []
    seen_project_ids: set[str] = set()
    for raw in payload["projects"]:
        if not isinstance(raw, dict) or set(raw) != {
            "project_id",
            "display_name",
            "aliases",
            "workspace_ids",
            "repo_fingerprints",
        }:
            raise RuntimeError("central_search_query_project_invalid")
        project_id = str(raw.get("project_id", "")).strip()
        display_name = str(raw.get("display_name", "")).strip()
        if (
            not project_id
            or len(project_id) > 256
            or len(display_name) > 512
            or project_id in seen_project_ids
        ):
            raise RuntimeError("central_search_query_project_identity_invalid")
        seen_project_ids.add(project_id)
        projects.append(
            ProjectRecord(
                project_id=project_id,
                display_name=display_name,
                aliases=closed_strings(raw["aliases"]),
                workspace_ids=closed_strings(raw["workspace_ids"]),
                repo_fingerprints=closed_strings(raw["repo_fingerprints"]),
            )
        )

    user_aliases: dict[str, list[str]] = {}
    for raw in payload["user_aliases"]:
        if not isinstance(raw, dict) or set(raw) != {"user_id", "aliases"}:
            raise RuntimeError("central_search_query_user_invalid")
        user_id = str(raw.get("user_id", "")).strip()
        if not user_id or len(user_id) > 256 or user_id in user_aliases:
            raise RuntimeError("central_search_query_user_identity_invalid")
        user_aliases[user_id] = closed_strings(raw["aliases"], limit=16)
    return projects, user_aliases


def acl_search_sqlite_bytes(
    *,
    generation_id: str,
    docs: list[dict[str, Any]],
) -> bytes:
    """Build the Generic search plane as ACL-partitioned postings.

    A request can only enter partitions derived from its authenticated
    principal.  Consequently hidden resources never consume the fixed
    candidate budget and cannot influence hit counters.
    """

    resource_rows: list[tuple[str, float, str]] = []
    partition_rows: list[tuple[str, str]] = []
    posting_rows: list[tuple[str, str, str]] = []
    for doc in docs:
        resource_id = str(doc.get("resource_id", "")).strip()
        owner_user_id = str(doc.get("owner_user_id", "")).strip()
        if not resource_id or not owner_user_id:
            raise RuntimeError("central_acl_search_document_identity_invalid")
        partitions = {
            str(value).strip()
            for value in doc.get("discover_principals", [])
            if str(value).strip()
        }
        partitions.add(f"user:{owner_user_id}")
        signals = acl_search_doc_signals(doc)
        if not partitions or not signals:
            raise RuntimeError("central_acl_search_document_unindexable")
        quality = float(doc.get("quality", 0.0) or 0.0)
        updated_at = str(doc.get("updated_at", ""))
        resource_rows.append((resource_id, quality, updated_at))
        for partition_key in sorted(partitions):
            partition_rows.append((partition_key, resource_id))
        for signal_kind, signal_key in signals:
            posting_rows.append((signal_kind, signal_key, resource_id))

    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            PRAGMA temp_store = MEMORY;
            CREATE TABLE search_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE search_resources (
                resource_id TEXT PRIMARY KEY,
                quality REAL NOT NULL,
                updated_at TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE search_resource_partitions (
                partition_key TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                PRIMARY KEY (partition_key, resource_id)
            ) WITHOUT ROWID;
            CREATE INDEX resource_partition_lookup
                ON search_resource_partitions(resource_id, partition_key);
            CREATE TABLE search_postings (
                signal_kind TEXT NOT NULL,
                signal_key TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                PRIMARY KEY (signal_kind, signal_key, resource_id)
            ) WITHOUT ROWID;
            CREATE INDEX posting_lookup_ranked
                ON search_postings(signal_kind, signal_key, resource_id);
            CREATE INDEX posting_resource_scope
                ON search_postings(resource_id, signal_kind, signal_key);
            """
        )
        connection.executemany(
            "INSERT INTO search_meta(key, value) VALUES(?, ?)",
            [
                ("schema_version", CENTRAL_SEARCH_SCHEMA_VERSION),
                ("generation_id", generation_id),
                (
                    "candidate_budget",
                    str(CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT),
                ),
                ("resource_count", str(len(docs))),
            ],
        )
        connection.executemany(
            "INSERT INTO search_resources("
            "resource_id, quality, updated_at) VALUES(?, ?, ?)",
            resource_rows,
        )
        connection.executemany(
            "INSERT INTO search_resource_partitions("
            "partition_key, resource_id) VALUES(?, ?)",
            partition_rows,
        )
        connection.executemany(
            "INSERT INTO search_postings("
            "signal_kind, signal_key, resource_id) VALUES(?, ?, ?)",
            posting_rows,
        )
        connection.commit()
        return bytes(connection.serialize())
    finally:
        connection.close()


def acl_search_doc_signals(
    doc: dict[str, Any],
) -> list[tuple[str, str]]:
    grouped = {
        "project": doc.get("project_ids", []),
        "user": [doc.get("owner_user_id", "")],
        "type": [doc.get("resource_type", "")],
        "tag": doc.get("tags", []),
        "intent": doc.get("intents", []),
        "question_type": doc.get("question_types", []),
        "entity": doc.get("entities", []),
        "term": doc.get("terms", []),
    }
    signals = {
        (str(kind), str(value).strip().casefold())
        for kind, values in grouped.items()
        for value in values
        if str(value).strip()
    }
    return sorted(signals)


def validate_acl_search_index(
    path: Path,
    *,
    expected_generation_id: str,
    expected_resource_ids: set[str],
) -> None:
    if not path.is_file():
        raise RuntimeError("central_acl_search_index_missing")
    connection: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        quick_check = connection.execute("PRAGMA quick_check").fetchone()
        if quick_check is None or str(quick_check[0]) != "ok":
            raise RuntimeError("central_acl_search_index_integrity_invalid")
        meta = {
            str(row["key"]): str(row["value"])
            for row in connection.execute("SELECT key, value FROM search_meta")
        }
        if set(meta) != {
            "schema_version",
            "generation_id",
            "candidate_budget",
            "resource_count",
        } or (
            meta.get("schema_version") != CENTRAL_SEARCH_SCHEMA_VERSION
            or meta.get("generation_id") != expected_generation_id
            or int(meta.get("candidate_budget", "0") or 0)
            != CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
            or int(meta.get("resource_count", "-1") or -1)
            != len(expected_resource_ids)
        ):
            raise RuntimeError("central_acl_search_index_metadata_invalid")
        indexed_resource_ids = {
            str(row["resource_id"])
            for row in connection.execute(
                "SELECT resource_id FROM search_resources"
            )
        }
        if indexed_resource_ids != expected_resource_ids:
            raise RuntimeError("central_acl_search_index_resource_set_invalid")
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise RuntimeError("central_acl_search_index_invalid") from exc
    finally:
        if connection is not None:
            connection.close()


def read_acl_search_candidates(
    path: Path,
    *,
    expected_generation_id: str,
    partitions: list[str],
    signals: list[tuple[str, str, str]],
    required_project_ids: list[str],
    candidate_budget: int,
) -> tuple[list[str], dict[str, int], bool]:
    if not path.is_file():
        raise RuntimeError("central_acl_search_index_missing")
    normalized_partitions = sorted(
        {
            str(value).strip()
            for value in partitions
            if str(value).strip()
        }
    )
    normalized_signals = sorted(
        {
            (
                str(kind).strip(),
                str(key).strip().casefold(),
                str(label).strip(),
            )
            for kind, key, label in signals
            if str(kind).strip()
            and str(key).strip()
            and str(label).strip()
        }
    )
    normalized_project_ids = sorted(
        {
            str(value).strip().casefold()
            for value in required_project_ids
            if str(value).strip()
        }
    )
    budget = max(0, min(CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT, int(candidate_budget)))
    if not normalized_partitions or not normalized_signals or budget <= 0:
        return [], {}, False
    encoded_partitions = json.dumps(
        normalized_partitions,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    encoded_signals = json.dumps(
        [
            {"kind": kind, "key": key, "label": label}
            for kind, key, label in normalized_signals
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    encoded_project_ids = json.dumps(
        normalized_project_ids,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    connection: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        meta = {
            str(row["key"]): str(row["value"])
            for row in connection.execute("SELECT key, value FROM search_meta")
        }
        if (
            set(meta)
            != {
                "schema_version",
                "generation_id",
                "candidate_budget",
                "resource_count",
            }
            or meta.get("schema_version") != CENTRAL_SEARCH_SCHEMA_VERSION
            or meta.get("generation_id") != expected_generation_id
            or int(meta.get("candidate_budget", "0") or 0)
            != CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT
        ):
            raise RuntimeError("central_acl_search_index_metadata_invalid")
        candidate_rows = connection.execute(
            "WITH authorized(partition_key) AS ("
            "  SELECT CAST(value AS TEXT) FROM json_each(?)"
            "), authorized_resources(resource_id) AS ("
            "  SELECT DISTINCT partition.resource_id "
            "  FROM search_resource_partitions partition "
            "  JOIN authorized a "
            "    ON a.partition_key=partition.partition_key"
            "), requested(signal_kind, signal_key, hit_label) AS ("
            "  SELECT CAST(json_extract(value, '$.kind') AS TEXT), "
            "         CAST(json_extract(value, '$.key') AS TEXT), "
            "         CAST(json_extract(value, '$.label') AS TEXT) "
            "  FROM json_each(?)"
            "), matched AS ("
            "  SELECT p.resource_id AS resource_id, "
            "         resource.quality AS quality, "
            "         resource.updated_at AS updated_at "
            "  FROM search_postings p "
            "  JOIN authorized_resources visible "
            "    ON visible.resource_id=p.resource_id "
            "  JOIN search_resources resource "
            "    ON resource.resource_id=p.resource_id "
            "  JOIN requested r "
            "    ON r.signal_kind=p.signal_kind "
            "   AND r.signal_key=p.signal_key "
            "  WHERE (?=0 OR EXISTS ("
            "    SELECT 1 FROM search_postings scoped "
            "    JOIN json_each(?) required_project "
            "      ON CAST(required_project.value AS TEXT)=scoped.signal_key "
            "    WHERE scoped.resource_id=p.resource_id "
            "      AND scoped.signal_kind='project'"
            "  )) "
            "  GROUP BY p.resource_id "
            "  ORDER BY quality DESC, updated_at DESC, resource_id DESC "
            "  LIMIT ?"
            ") SELECT resource_id FROM matched",
            (
                encoded_partitions,
                encoded_signals,
                1 if normalized_project_ids else 0,
                encoded_project_ids,
                budget + 1,
            ),
        ).fetchall()
        candidate_ids = [
            str(row["resource_id"])
            for row in candidate_rows[:budget]
            if str(row["resource_id"])
        ]
        if not candidate_ids:
            return [], {}, False
        encoded_candidates = json.dumps(
            candidate_ids,
            ensure_ascii=False,
            separators=(",", ":"),
        )
        count_rows = connection.execute(
            "WITH authorized(partition_key) AS ("
            "  SELECT CAST(value AS TEXT) FROM json_each(?)"
            "), authorized_resources(resource_id) AS ("
            "  SELECT DISTINCT partition.resource_id "
            "  FROM search_resource_partitions partition "
            "  JOIN authorized a "
            "    ON a.partition_key=partition.partition_key"
            "), requested(signal_kind, signal_key, hit_label) AS ("
            "  SELECT CAST(json_extract(value, '$.kind') AS TEXT), "
            "         CAST(json_extract(value, '$.key') AS TEXT), "
            "         CAST(json_extract(value, '$.label') AS TEXT) "
            "  FROM json_each(?)"
            "), selected(resource_id) AS ("
            "  SELECT CAST(value AS TEXT) FROM json_each(?)"
            ") SELECT r.hit_label AS hit_label, "
            "         COUNT(DISTINCT p.resource_id) AS hit_count "
            "FROM search_postings p "
            "JOIN authorized_resources visible "
            "  ON visible.resource_id=p.resource_id "
            "JOIN requested r "
            "  ON r.signal_kind=p.signal_kind "
            " AND r.signal_key=p.signal_key "
            "JOIN selected s ON s.resource_id=p.resource_id "
            "GROUP BY r.hit_label",
            (encoded_partitions, encoded_signals, encoded_candidates),
        ).fetchall()
        hit_counts = {
            str(row["hit_label"]): int(row["hit_count"])
            for row in count_rows
            if str(row["hit_label"])
        }
        return candidate_ids, hit_counts, len(candidate_rows) > budget
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise RuntimeError("central_acl_search_index_invalid") from exc
    finally:
        if connection is not None:
            connection.close()


def count_acl_search_resources(
    path: Path,
    *,
    expected_generation_id: str,
    partitions: list[str],
) -> int:
    normalized_partitions = sorted(
        {
            str(value).strip()
            for value in partitions
            if str(value).strip()
        }
    )
    if not path.is_file() or not normalized_partitions:
        return 0
    encoded_partitions = json.dumps(
        normalized_partitions,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    connection: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        meta = {
            str(row["key"]): str(row["value"])
            for row in connection.execute("SELECT key, value FROM search_meta")
        }
        if (
            meta.get("schema_version") != CENTRAL_SEARCH_SCHEMA_VERSION
            or meta.get("generation_id") != expected_generation_id
        ):
            raise RuntimeError("central_acl_search_index_metadata_invalid")
        row = connection.execute(
            "SELECT COUNT(DISTINCT partition.resource_id) AS visible_count "
            "FROM search_resource_partitions partition "
            "WHERE partition.partition_key IN ("
            "  SELECT CAST(value AS TEXT) FROM json_each(?)"
            ")",
            (encoded_partitions,),
        ).fetchone()
        return max(0, int(row["visible_count"] if row else 0))
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise RuntimeError("central_acl_search_index_invalid") from exc
    finally:
        if connection is not None:
            connection.close()


def user_inspect_sqlite_bytes(
    *,
    generation_id: str,
    by_user: dict[str, list[dict[str, Any]]],
    projects: list[ProjectRecord],
) -> bytes:
    """Build permission-partitioned, target-specific Generic recall."""

    known_project_ids = {
        project.project_id for project in projects if project.project_id
    }
    resource_rows: list[tuple[str, str, str, str, str]] = []
    for raw_user_id, docs in by_user.items():
        user_id = str(raw_user_id).strip().casefold()
        if not user_id:
            continue
        for doc in sorted_unique_docs(docs):
            resource_id = str(doc.get("resource_id", ""))
            if not resource_id:
                continue
            project_ids = [
                str(project_id)
                for project_id in doc.get("project_ids", [])
                if str(project_id) in known_project_ids
            ]
            encoded_project_ids = json.dumps(
                project_ids,
                ensure_ascii=False,
                separators=(",", ":"),
            )
            partitions = {
                str(value).strip()
                for value in doc.get("discover_principals", [])
                if str(value).strip()
            }
            partitions.add(f"user:{user_id}")
            for partition in sorted(partitions):
                resource_rows.append(
                    (
                        user_id,
                        partition,
                        str(doc.get("updated_at", "")),
                        resource_id,
                        encoded_project_ids,
                    )
                )

    project_relations: dict[str, dict[str, set[str]]] = {}
    for project in projects:
        if project.created_by:
            project_relations.setdefault(
                project.created_by.casefold(), {}
            ).setdefault(project.project_id, set()).add(
                "project_creator"
            )
        for maintainer in project.maintainers:
            if maintainer.user_id:
                project_relations.setdefault(
                    maintainer.user_id.casefold(), {}
                ).setdefault(project.project_id, set()).add(
                    "project_maintainer"
                )
    project_by_id = {
        project.project_id: project
        for project in projects
        if project.project_id
    }
    project_rows: list[tuple[str, str, str, str, str]] = []
    for user_id, relations_by_project in project_relations.items():
        for project_id, relations in relations_by_project.items():
            project = project_by_id[project_id]
            partitions = {
                f"project:{project_id}",
                f"user:{user_id}",
                *project.access_principals,
            }
            encoded_relations = json.dumps(
                sorted(relations),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            for partition in sorted(partitions):
                project_rows.append(
                    (
                        user_id,
                        partition,
                        str(project.updated_at),
                        project_id,
                        encoded_relations,
                    )
                )

    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            PRAGMA temp_store = MEMORY;
            CREATE TABLE inspect_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE resource_candidates (
                target_user_id TEXT NOT NULL,
                partition_key TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                project_ids_json TEXT NOT NULL,
                PRIMARY KEY (
                    target_user_id, partition_key, resource_id
                )
            ) WITHOUT ROWID;
            CREATE INDEX resource_target_partition_updated
                ON resource_candidates(
                    target_user_id, partition_key,
                    updated_at DESC, resource_id DESC
                );
            CREATE TABLE project_candidates (
                target_user_id TEXT NOT NULL,
                partition_key TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                project_id TEXT NOT NULL,
                relations_json TEXT NOT NULL,
                PRIMARY KEY (
                    target_user_id, partition_key, project_id
                )
            ) WITHOUT ROWID;
            CREATE INDEX project_target_partition_updated
                ON project_candidates(
                    target_user_id, partition_key,
                    updated_at DESC, project_id DESC
                );
            """
        )
        connection.executemany(
            "INSERT INTO inspect_meta(key, value) VALUES(?, ?)",
            [
                ("schema_version", CENTRAL_USER_INSPECT_SCHEMA_VERSION),
                ("generation_id", generation_id),
                (
                    "candidate_budget",
                    str(CENTRAL_USER_INSPECT_CANDIDATE_BUDGET),
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO resource_candidates("
            "target_user_id, partition_key, updated_at, resource_id, "
            "project_ids_json) VALUES(?, ?, ?, ?, ?)",
            resource_rows,
        )
        connection.executemany(
            "INSERT INTO project_candidates("
            "target_user_id, partition_key, updated_at, project_id, "
            "relations_json) VALUES(?, ?, ?, ?, ?)",
            project_rows,
        )
        connection.commit()
        return bytes(connection.serialize())
    finally:
        connection.close()


def validate_user_inspect_index(
    path: Path,
    *,
    expected_generation_id: str,
) -> None:
    if not path.is_file():
        raise RuntimeError("central_user_inspect_index_missing")
    connection: sqlite3.Connection | None = None
    try:
        uri = path.resolve().as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA query_only = ON")
        quick_check = connection.execute("PRAGMA quick_check").fetchone()
        if quick_check is None or str(quick_check[0]) != "ok":
            raise RuntimeError("central_user_inspect_index_integrity_invalid")
        meta = {
            str(row["key"]): str(row["value"])
            for row in connection.execute(
                "SELECT key, value FROM inspect_meta"
            )
        }
        if set(meta) != {
            "schema_version",
            "generation_id",
            "candidate_budget",
        } or (
            meta.get("schema_version")
            != CENTRAL_USER_INSPECT_SCHEMA_VERSION
            or meta.get("generation_id") != expected_generation_id
            or int(meta.get("candidate_budget", "0") or 0)
            != CENTRAL_USER_INSPECT_CANDIDATE_BUDGET
        ):
            raise RuntimeError("central_user_inspect_index_metadata_invalid")
    except (sqlite3.DatabaseError, TypeError, ValueError) as exc:
        raise RuntimeError("central_user_inspect_index_invalid") from exc
    finally:
        if connection is not None:
            connection.close()


def sorted_unique_docs(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for doc in docs:
        unique[str(doc.get("resource_id", ""))] = doc
    return sorted(unique.values(), key=lambda item: (float(item.get("quality", 0)), str(item.get("updated_at", ""))), reverse=True)


def catalog_entry(resource: ResourceManifest) -> dict[str, Any]:
    return {
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "owner_user_id": resource.owner_user_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "workspace_id": resource.workspace_id,
        "status": resource.status,
        "summary": resource.content_index.summary,
        "tags": resource.content_index.tags,
        "intents": resource.content_index.intents,
        "examples": resource.content_index.examples,
        "quality": resource.quality.confidence,
        "central_view_route": resource.source.metadata.get("central_view_route", ""),
        "central_steward_status": resource.source.metadata.get("central_steward_status", ""),
        "central_recommend_reason": resource.source.metadata.get("central_recommend_reason", ""),
        "central_applicability": resource.source.metadata.get("central_applicability", []),
        "central_anti_applicability": resource.source.metadata.get("central_anti_applicability", []),
        "central_risk_flags": resource.source.metadata.get("central_risk_flags", []),
        "updated_at": resource.updated_at,
    }


def compact_user_resource_entry(resource: ResourceManifest) -> dict[str, Any]:
    return {
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "summary": compact_search_text(resource.content_index.summary, 180),
        "tags": resource.content_index.tags[:8],
        "intents": resource.content_index.intents[:6],
        "central_view_route": resource.source.metadata.get("central_view_route", ""),
        "updated_at": resource.updated_at,
    }


def generic_user_inspect_resource_entry(
    resource: ResourceManifest,
) -> dict[str, Any]:
    """User-inspect disclosure without an implicit project identifier.

    A Generic resource can be team-visible while its source project remains
    private.  Project identity is disclosed separately only after the current
    governed scope has authorized that project.
    """

    return {
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "owner_user_id": resource.owner_user_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "status": resource.status,
        "summary": resource.content_index.summary,
        "tags": list(resource.content_index.tags),
        "intents": list(resource.content_index.intents),
        "examples": list(resource.content_index.examples),
        "quality": resource.quality.confidence,
        "central_view_route": resource.source.metadata.get(
            "central_view_route", ""
        ),
        "central_steward_status": resource.source.metadata.get(
            "central_steward_status", ""
        ),
        "central_recommend_reason": resource.source.metadata.get(
            "central_recommend_reason", ""
        ),
        "central_applicability": resource.source.metadata.get(
            "central_applicability", []
        ),
        "central_anti_applicability": resource.source.metadata.get(
            "central_anti_applicability", []
        ),
        "central_risk_flags": resource.source.metadata.get(
            "central_risk_flags", []
        ),
        "updated_at": resource.updated_at,
    }


def steward_related_entry(resource: ResourceManifest) -> dict[str, Any]:
    return {
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "view_route": str(resource.source.metadata.get("central_view_route", "")),
        "summary_short": compact_search_text(resource.content_index.summary, 180),
        "tags": normalized_search_values(resource.content_index.tags)[:8],
        "intents": normalized_search_values(resource.content_index.intents)[:6],
        "quality": round(float(resource.quality.confidence), 4),
        "risk_flags": central_risk_flags(resource)[:6],
    }


def search_doc(resource: ResourceManifest, projects: list[ProjectRecord], official_resource_to_project_id: dict[str, str]) -> dict[str, Any]:
    project_ids = project_ids_for_resource(resource, projects, official_resource_to_project_id)
    summary = compact_search_text(resource.content_index.summary, 360)
    raw_source_index = resource.source.metadata.get(
        "central_source_content_index"
    )
    source_index = (
        dict(raw_source_index)
        if isinstance(raw_source_index, dict)
        else {}
    )
    source_summary = compact_search_text(
        str(source_index.get("summary", "")),
        360,
    )
    tags = normalized_search_values(
        [
            *resource.content_index.tags,
            *string_list(source_index.get("tags")),
        ]
    )
    intents = normalized_search_values(
        [
            *resource.content_index.intents,
            *string_list(source_index.get("intents")),
        ]
    )
    examples = [
        compact_search_text(item, 120)
        for item in [
            *resource.content_index.examples[:3],
            *string_list(source_index.get("examples"))[:3],
        ]
        if item
    ][:6]
    evolution_excerpt = compact_search_text(str(resource.source.metadata.get("evolution_excerpt", "")), 480)
    module_terms = normalized_search_values(string_list(resource.source.metadata.get("module_terms")))
    design_domain = str(resource.source.metadata.get("design_domain", ""))
    object_kind = str(resource.source.metadata.get("object_kind", ""))
    design_object_key = str(resource.source.metadata.get("design_object_key", ""))
    canonical_name = compact_search_text(str(resource.source.metadata.get("canonical_name", "")), 240)
    object_aliases = normalized_search_values(string_list(resource.source.metadata.get("object_aliases")))
    covered_object_keys = normalized_search_values(string_list(resource.source.metadata.get("covered_object_keys")))
    proposal_object_keys = normalized_search_values(string_list(resource.source.metadata.get("proposal_object_keys")))
    governed_scope_type = str(resource.source.metadata.get("governed_scope_type", ""))
    governed_scope_id = str(resource.source.metadata.get("governed_scope_id", ""))
    document_role = str(resource.source.metadata.get("document_role", ""))
    lifecycle_state = str(resource.source.metadata.get("lifecycle_state", ""))
    artifact_members = normalized_artifact_members(resource.source.metadata.get("artifact_members", []))
    artifact_member_text = " ".join(
        value
        for item in artifact_members
        for value in [item.get("relative_path", ""), item.get("title", ""), " ".join(item.get("module_terms", []))]
        if value
    )
    recall_fields = [
        [resource.title, canonical_name, object_aliases],
        [
            resource.resource_type,
            resource.source.relative_path,
            resource.source.metadata.get("project_context_role", ""),
            design_domain,
            object_kind,
            design_object_key,
            document_role,
            lifecycle_state,
        ],
        tags,
        intents,
        [module_terms, covered_object_keys, proposal_object_keys],
    ]
    searchable_for_keywords = json.dumps(
        [
            *recall_fields,
            [summary, source_summary],
            [examples, evolution_excerpt, artifact_member_text],
            resource.description,
        ],
        ensure_ascii=False,
        default=str,
    ).casefold()
    important_terms = [
        keyword
        for keyword in SEARCH_KEYWORDS
        if keyword in searchable_for_keywords
    ]
    terms = list(
        dict.fromkeys(
            [
                *important_terms,
                *sparse_search_document_terms(
                    recall_fields,
                    max_terms=SEARCH_DOCUMENT_MAX_TERMS,
                ),
            ]
        )
    )[:SEARCH_DOCUMENT_MAX_TERMS]
    term_set = set(terms)
    entities = sorted(search_entities(resource, term_set))[:32]
    question_types = sorted(question_types_for_resource(resource, term_set))
    return {
        "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "view_route": str(resource.source.metadata.get("central_view_route", "")),
        "owner_user_id": resource.owner_user_id,
        "project_ids": project_ids,
        "workspace_id": resource.workspace_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "status": resource.status,
        "discover_principals": resource.access.discover,
        "read_principals": resource.access.read,
        "summary_short": summary,
        "source_summary_short": source_summary,
        "subject": resource.title,
        "evolution_excerpt": evolution_excerpt,
        "module_terms": module_terms,
        "design_domain": design_domain,
        "object_kind": object_kind,
        "design_object_key": design_object_key,
        "canonical_name": canonical_name,
        "object_aliases": object_aliases,
        "covered_object_keys": covered_object_keys,
        "proposal_object_keys": proposal_object_keys,
        "governed_scope_type": governed_scope_type,
        "governed_scope_id": governed_scope_id,
        "document_role": document_role,
        "lifecycle_state": lifecycle_state,
        "artifact_members": artifact_members,
        "source_hash": resource.source.last_known_hash,
        "relative_path_display": resource.source.relative_path,
        "agent_observed_at": str(resource.source.metadata.get("agent_observed_at", "")),
        "binding_status": str(resource.source.metadata.get("binding_status", "")),
        "source_workspace_ids": string_list(resource.source.metadata.get("source_workspace_ids")),
        "revision": int(resource.source.metadata.get("revision", 0) or 0),
        "tags": tags,
        "intents": intents,
        "examples": examples,
        "entities": entities,
        "question_types": question_types,
        "terms": terms,
        "quality": round(float(resource.quality.confidence), 4),
        "risk_flags": central_risk_flags(resource),
        "central_recommend_reason": str(resource.source.metadata.get("central_recommend_reason", "")),
        "applicability": string_list(resource.source.metadata.get("central_applicability")),
        "anti_applicability": string_list(resource.source.metadata.get("central_anti_applicability")),
        "source_display": resource.source.path_display or resource.source.source_type,
        "updated_at": resource.updated_at,
    }


def project_ids_for_resource(resource: ResourceManifest, projects: list[ProjectRecord], official_resource_to_project_id: dict[str, str]) -> list[str]:
    project_ids: list[str] = []
    project = project_for_resource_from_projects(resource, projects)
    if project:
        project_ids.append(project.project_id)
    if resource.workspace_id:
        project_ids.append(resource.workspace_id)
    official_project = official_resource_to_project_id.get(resource.resource_id, "")
    if official_project:
        project_ids.append(official_project)
    return merge_unique([], [item for item in project_ids if item])


def normalized_search_values(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        cleaned = " ".join(str(value).strip().split())
        if not cleaned:
            continue
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
    return result[:12]


def compact_search_text(value: str, limit: int) -> str:
    normalized = re.sub(r"\s+", " ", str(value or "")).strip()
    if len(normalized) <= limit:
        return normalized
    return normalized[: max(0, limit - 1)].rstrip() + "…"


def search_terms(value: str) -> set[str]:
    normalized = str(value or "").lower()
    terms = {item for item in re.findall(r"[a-z0-9_.+#-]{2,}", normalized) if is_search_term(item)}
    for phrase in re.findall(r"[\u4e00-\u9fff]{2,}", normalized):
        for keyword in SEARCH_KEYWORDS:
            if keyword in phrase:
                terms.add(keyword)
        if is_chinese_search_phrase(phrase):
            terms.add(phrase)
        terms.update(chinese_search_subterms(phrase))
    return {item for item in terms if item not in QUERY_STOP_TERMS}


def chinese_search_subterms(phrase: str) -> set[str]:
    cleaned = str(phrase or "")
    separators = sorted(
        {
            *QUERY_STOP_TERMS,
            "为什么",
            "是什么",
            "怎么样",
            "如何",
            "实际",
            "相关",
            "其中",
            "里面",
            "模块",
            "方案",
            "设计",
            "原因",
            "需要",
        },
        key=len,
        reverse=True,
    )
    for token in separators:
        cleaned = cleaned.replace(token, " ")
    chunks = [
        stripped
        for item in re.split(r"[\s的了和与及或是要中里上下]+", cleaned)
        if 2 <= len(stripped := item.strip()) <= 16
    ]
    result: set[str] = set()
    for chunk in chunks[:12]:
        result.add(chunk)
        if len(chunk) <= 12:
            for width in (2, 3, 4):
                if len(chunk) < width:
                    continue
                result.update(chunk[index:index + width] for index in range(0, len(chunk) - width + 1))
    return {item for item in result if is_search_term(item)}


def search_entities(resource: ResourceManifest, terms: set[str]) -> set[str]:
    entities: set[str] = set()
    entity_values = [
        resource.title,
        " ".join(resource.content_index.tags),
        " ".join(resource.content_index.intents),
        " ".join(resource.content_index.examples[:3]),
        resource.source.relative_path,
        resource.source.path_display,
        resource.source.metadata.get("project_context_role", ""),
        resource.source.metadata.get("matched_project_id", ""),
        resource.source.metadata.get("matched_public_project_id", ""),
        resource.source.metadata.get("canonical_name", ""),
        " ".join(string_list(resource.source.metadata.get("object_aliases"))),
        " ".join(string_list(resource.source.metadata.get("module_terms"))),
        resource.source.metadata.get("design_object_key", ""),
        " ".join(string_list(resource.source.metadata.get("covered_object_keys"))),
        " ".join(string_list(resource.source.metadata.get("proposal_object_keys"))),
        " ".join(
            " ".join(
                [
                    str(item.get("relative_path", "")),
                    str(item.get("title", "")),
                    " ".join(string_list(item.get("module_terms"))),
                ]
            )
            for item in resource.source.metadata.get("artifact_members", [])
            if isinstance(item, dict)
        ),
    ]
    for value in entity_values:
        entities.update(search_terms(str(value)))
    for value in [
        resource.source.metadata.get("project_context_role", ""),
        resource.source.metadata.get("matched_project_id", ""),
        resource.source.metadata.get("matched_public_project_id", ""),
    ]:
        for term in search_terms(str(value)):
            entities.add(term)
    entities.update(item for item in terms if item in SEARCH_ENTITY_HINT_TERMS)
    return {item for item in entities if is_entity_term(item)}


def is_search_term(term: str) -> bool:
    if len(term) < 2:
        return False
    if term.isdigit():
        return False
    if term in QUERY_STOP_TERMS or term in ENGLISH_SEARCH_STOP_TERMS:
        return False
    return True


def is_entity_term(term: str) -> bool:
    if not is_search_term(term):
        return False
    if term in ENTITY_STOP_TERMS:
        return False
    return len(term) <= 48


def is_chinese_search_phrase(phrase: str) -> bool:
    if len(phrase) > 12:
        return False
    if phrase.startswith(("的", "了", "和", "与", "及", "或")):
        return False
    if phrase in QUERY_STOP_TERMS:
        return False
    if any(stop in phrase for stop in QUERY_STOP_TERMS) and not any(keyword in phrase for keyword in SEARCH_KEYWORDS):
        return False
    return True


def question_types_for_resource(resource: ResourceManifest, terms: set[str]) -> set[str]:
    result: set[str] = set()
    route = str(resource.source.metadata.get("central_view_route", ""))
    resource_type = resource.resource_type
    if resource_type == "design_evolution":
        result.update({"current_solution", "design_rationale", "module_change_reason"})
    if resource_type == "design_artifact":
        result.add("current_solution")
    if resource_type in {"project_rule", "cursor_rule"} or terms & {"规则", "规范", "代码风格", "工作约束"}:
        result.add("project_norms")
    if resource_type in {"workflow", "codex_skill", "cursor_skill", "project_skill"} or route == "capabilities":
        result.add("capability_search")
    if "demo" in terms or terms & {"演示", "示例", "样例", "原型"}:
        result.add("demo_workflow")
    if route == "users" or resource_type in {"artifact", "context_note", "methodology"}:
        result.add("user_perspective")
    if terms & {"设计", "原因", "取舍", "为什么", "方案", "决策"}:
        result.add("design_rationale")
    return result or {"general_context"}


SEARCH_ALIASES: dict[str, dict[str, set[str]]] = {
    "workflow": {"phrases": {"workflow", "workflows", "工作流", "流程", "步骤", "sop", "清单", "checklist"}, "types": {"workflow", "project_workflow"}},
    "skill": {"phrases": {"skill", "skills", "技能", "能力", "方法论", "方法", "工具"}, "types": {"codex_skill", "cursor_skill", "project_skill"}},
    "rule": {"phrases": {"rule", "rules", "规则", "规范", "约束", "要求", "代码风格", "工作约束"}, "types": {"project_rule", "cursor_rule"}},
    "demo": {"phrases": {"demo", "演示", "样例", "示例", "原型"}, "types": set()},
    "plan": {"phrases": {"plan", "方案", "计划", "规划", "设计", "决策", "为什么"}, "types": {"design_evolution", "design_artifact"}},
}

SEARCH_KEYWORDS = {
    "规则",
    "规范",
    "代码风格",
    "工作约束",
    "工作流",
    "流程",
    "能力",
    "技能",
    "方法",
    "方法论",
    "demo",
    "演示",
    "示例",
    "原型",
    "设计",
    "原因",
    "取舍",
    "方案",
    "决策",
}

ENGLISH_SEARCH_STOP_TERMS = {
    "about",
    "above",
    "after",
    "again",
    "against",
    "all",
    "also",
    "and",
    "any",
    "are",
    "around",
    "before",
    "between",
    "bind",
    "both",
    "but",
    "can",
    "cannot",
    "could",
    "did",
    "does",
    "doing",
    "done",
    "each",
    "from",
    "had",
    "has",
    "have",
    "how",
    "into",
    "its",
    "more",
    "most",
    "need",
    "not",
    "off",
    "once",
    "only",
    "other",
    "our",
    "out",
    "over",
    "same",
    "should",
    "than",
    "that",
    "the",
    "their",
    "them",
    "then",
    "there",
    "these",
    "this",
    "those",
    "through",
    "under",
    "until",
    "use",
    "used",
    "using",
    "was",
    "were",
    "what",
    "when",
    "where",
    "which",
    "while",
    "with",
    "within",
    "without",
    "would",
    "your",
}

SEARCH_ENTITY_HINT_TERMS = {
    "demo",
    "workflow",
    "workflows",
    "skill",
    "skills",
    "rule",
    "rules",
    "mcp",
    "agent",
    "agents",
    "cursor",
    "codex",
    "claude",
    "project",
    "规范",
    "规则",
    "工作流",
    "流程",
    "能力",
    "技能",
    "方法论",
    "演示",
    "示例",
    "原型",
    "设计",
    "方案",
}

ENTITY_STOP_TERMS = ENGLISH_SEARCH_STOP_TERMS | {"json", "jsonl", "md", "mdc", "txt", "yaml", "yml"}

QUERY_STOP_TERMS = {
    "当前",
    "有没有",
    "是否",
    "可以",
    "帮我",
    "一下",
    "一个",
    "某个",
    "这个",
    "那个",
    "需要",
    "想要",
    "想知道",
    "查一下",
    "怎么",
    "什么",
}


def build_search_query_plan(
    query: str,
    workspace: WorkspaceRecord | None,
    projects: list[ProjectRecord],
    user_aliases: dict[str, list[str]],
) -> dict[str, Any]:
    contract = validate_search_query(query)
    normalized = contract.normalized.casefold()
    lexical_terms = [
        item
        for item in contract.terms
        if is_search_term(item) and item not in QUERY_STOP_TERMS
    ]
    for keyword in SEARCH_KEYWORDS:
        if keyword in normalized and keyword not in lexical_terms:
            lexical_terms.append(keyword)
    alias_terms: list[str] = []
    type_hints: set[str] = set()
    question_types: set[str] = set()
    for alias_name, alias in SEARCH_ALIASES.items():
        if any(phrase in normalized for phrase in alias["phrases"]):
            alias_terms.extend([alias_name, *alias["phrases"]])
            type_hints.update(alias["types"])
    terms = set(
        list(
            dict.fromkeys(
                [*alias_terms, *lexical_terms]
            )
        )[:SEARCH_QUERY_MAX_TERMS]
    )
    if terms & {"规则", "规范", "代码风格", "工作约束", "rule", "rules"}:
        question_types.add("project_norms")
    if terms & {"demo", "演示", "示例", "样例", "原型"} and (terms & {"workflow", "工作流", "流程", "checklist", "清单"}):
        question_types.add("demo_workflow")
    if terms & {"能力", "技能", "skill", "方法", "方法论", "workflow", "工作流"}:
        question_types.add("capability_search")
    if any(phrase in normalized for phrase in ["怎么看", "怎么看待", "谁怎么看", "想知道", "观点", "看法"]):
        question_types.add("user_perspective")
    if any(
        phrase in normalized
        for phrase in ["为什么", "为何", "原因", "取舍", "决策依据", "设计依据", "为什么这么设计"]
    ):
        question_types.add("design_rationale")
    if (
        any(phrase in normalized for phrase in ["当前方案", "现在方案", "方案是怎么样", "方案是什么", "current solution"])
        or ("方案" in normalized and any(marker in normalized for marker in ["当前", "现在", "怎么样", "是什么", "现状"]))
    ):
        question_types.add("current_solution")
        type_hints.update({"design_evolution", "design_artifact"})
    if (
        any(phrase in normalized for phrase in ["模块为什么", "模块为何", "模块原因", "模块改动", "模块修改", "module change"])
        or ("模块" in normalized and any(marker in normalized for marker in ["为什么", "为何", "原因", "改动", "修改", "调整"]))
    ):
        question_types.add("module_change_reason")
        type_hints.update({"design_evolution", "design_artifact"})
    project_hints = project_hints_for_query(normalized, workspace, projects)
    user_hints = user_hints_for_query(normalized, user_aliases)
    if not question_types:
        question_types.add("general_context")
    return {
        "query": query,
        "terms": sorted(terms),
        "type_hints": sorted(type_hints),
        "question_types": sorted(question_types),
        "project_hints": sorted(project_hints),
        "user_hints": sorted(user_hints),
    }


def project_hints_for_query(normalized_query: str, workspace: WorkspaceRecord | None, projects: list[ProjectRecord]) -> set[str]:
    hints: set[str] = set()
    if workspace and workspace.workspace_id:
        hints.add(workspace.workspace_id)
    for project in projects:
        names = [project.project_id, project.display_name, *project.aliases, *project.workspace_ids]
        if workspace and (
            workspace.workspace_id == project.project_id
            or workspace.workspace_id in project.workspace_ids
            or (workspace.vcs_root and workspace.vcs_root in project.repo_fingerprints)
        ):
            hints.add(project.project_id)
        if any(name and name.lower() in normalized_query for name in names):
            hints.add(project.project_id)
    return hints


def user_hints_for_query(normalized_query: str, user_aliases: dict[str, list[str]]) -> set[str]:
    hints: set[str] = set()
    for user_id, aliases in user_aliases.items():
        if any(alias and alias.lower() in normalized_query for alias in aliases):
            hints.add(user_id)
    return hints


def compact_doc_discoverable(doc: dict[str, Any], identity: Identity, workspace: WorkspaceRecord | None) -> bool:
    if str(doc.get("owner_user_id", "")) == identity.user_id:
        return True
    principals = string_list(doc.get("discover_principals"))
    allowed = discover_principals(identity, workspace)
    return bool(set(principals).intersection(allowed))


def search_doc_authority_is_current(
    doc: dict[str, Any],
    resource: ResourceManifest,
) -> bool:
    if (
        str(doc.get("resource_id", "")) != resource.resource_id
        or str(doc.get("owner_user_id", "")) != resource.owner_user_id
        or str(doc.get("status", "")) != resource.status
        or resource.status == "revoked"
        or resource.access.publish_state == "revoked"
    ):
        return False
    indexed_principals = sorted(
        {
            str(value).strip()
            for value in doc.get("discover_principals", [])
            if str(value).strip()
        }
    )
    current_principals = sorted(
        {
            str(value).strip()
            for value in resource.access.discover
            if str(value).strip()
        }
    )
    return indexed_principals == current_principals


def current_acl_index_hit_counts(
    docs: list[dict[str, Any]],
    *,
    query_plan: dict[str, Any],
    workspace: WorkspaceRecord | None,
    scope: str,
    requested_labels: set[str],
) -> dict[str, int]:
    """Count only bounded candidates that passed current Manifest ACL.

    The immutable postings generation can briefly race an ACL update.  It may
    nominate a stale candidate, but response diagnostics must not disclose
    that candidate after the authoritative Manifest check rejected it.
    """

    counts: dict[str, int] = {}
    query_terms = {
        str(value).strip().casefold()
        for value in query_plan.get("terms", [])
        if str(value).strip()
    }
    project_hints = {
        str(value).strip().casefold()
        for value in query_plan.get("project_hints", [])
        if str(value).strip()
    }
    user_hints = {
        str(value).strip().casefold()
        for value in query_plan.get("user_hints", [])
        if str(value).strip()
    }
    type_hints = {
        str(value).strip().casefold()
        for value in query_plan.get("type_hints", [])
        if str(value).strip()
    }
    question_types = {
        str(value).strip().casefold()
        for value in query_plan.get("question_types", [])
        if str(value).strip()
    }
    scoped_project_ids: set[str] = set()
    if scope in {"project", "workspace"} and workspace:
        authorized = governed_project_ids(workspace)
        if authorized is not None:
            scoped_project_ids = {
                str(value).strip().casefold()
                for value in authorized
                if str(value).strip()
            }
        elif workspace.workspace_id:
            scoped_project_ids = {workspace.workspace_id.casefold()}
    default_types = {
        "project_rule",
        "cursor_rule",
        "workflow",
        "cursor_skill",
        "codex_skill",
    }
    for doc in docs:
        matched: set[str] = set()
        doc_projects = {
            str(value).strip().casefold()
            for value in doc.get("project_ids", [])
            if str(value).strip()
        }
        doc_questions = {
            str(value).strip().casefold()
            for value in doc.get("question_types", [])
            if str(value).strip()
        }
        resource_type = str(doc.get("resource_type", "")).casefold()
        if question_types.intersection(doc_questions):
            matched.add("question_type")
        if project_hints.intersection(doc_projects):
            matched.add("project")
        if str(doc.get("owner_user_id", "")).casefold() in user_hints:
            matched.add("user")
        if resource_type in type_hints:
            matched.add("type")
        for label, field in (
            ("tag", "tags"),
            ("intent", "intents"),
            ("entity", "entities"),
            ("term", "terms"),
        ):
            indexed_values = {
                str(value).strip().casefold()
                for value in doc.get(field, [])
                if str(value).strip()
            }
            if query_terms.intersection(indexed_values):
                matched.add(label)
        if scoped_project_ids.intersection(doc_projects):
            matched.add("scope_project")
        if resource_type in default_types:
            matched.add("project_defaults")
        for label in matched.intersection(requested_labels):
            counts[label] = counts.get(label, 0) + 1
    return dict(sorted(counts.items()))


def search_doc_matches_query(
    doc: dict[str, Any],
    query_plan: dict[str, Any],
) -> bool:
    """A non-empty query needs evidence beyond base quality/default scope."""

    haystack = " ".join(
        [
            str(doc.get("title", "")),
            str(doc.get("summary_short", "")),
            " ".join(string_list(doc.get("tags"))),
            " ".join(string_list(doc.get("intents"))),
            " ".join(string_list(doc.get("examples"))),
            " ".join(string_list(doc.get("entities"))),
            str(doc.get("evolution_excerpt", "")),
            " ".join(string_list(doc.get("module_terms"))),
            str(doc.get("resource_type", "")),
        ]
    ).casefold()
    if any(
        str(term).casefold() in haystack
        for term in query_plan.get("terms", [])
        if str(term)
    ):
        return True
    if doc.get("resource_type") in set(query_plan.get("type_hints", [])):
        return True
    specific_question_types = set(
        query_plan.get("question_types", [])
    ).difference({"general_context"})
    if specific_question_types.intersection(
        set(doc.get("question_types", []))
    ):
        return True
    if set(doc.get("project_ids", [])).intersection(
        set(query_plan.get("project_hints", []))
    ):
        return True
    if doc.get("owner_user_id") in set(query_plan.get("user_hints", [])):
        return True
    return False


def score_search_doc(doc: dict[str, Any], query_plan: dict[str, Any], workspace: WorkspaceRecord | None) -> float:
    score = float(doc.get("quality", 0.0))
    terms = set(query_plan.get("terms", []))
    haystack = " ".join(
        [
            str(doc.get("title", "")),
            str(doc.get("summary_short", "")),
            " ".join(string_list(doc.get("tags"))),
            " ".join(string_list(doc.get("intents"))),
            " ".join(string_list(doc.get("examples"))),
            " ".join(string_list(doc.get("entities"))),
            str(doc.get("evolution_excerpt", "")),
            " ".join(string_list(doc.get("module_terms"))),
            str(doc.get("resource_type", "")),
        ]
    ).lower()
    title = str(doc.get("title", "")).lower()
    summary = str(doc.get("summary_short", "")).lower()
    question_types = set(query_plan.get("question_types", []))
    doc_question_types = set(doc.get("question_types", []))
    if terms:
        score += min(0.5, sum(1 for term in terms if str(term).lower() in haystack) * 0.06)
    if doc.get("resource_type") in set(query_plan.get("type_hints", [])):
        score += 0.3
    if doc_question_types.intersection(question_types):
        score += 0.25
    if "demo_workflow" in question_types:
        if "demo_workflow" in doc_question_types:
            score += 0.35
        else:
            score -= 0.2
        if any(marker in title for marker in ["demo", "演示", "示例", "样例", "原型"]):
            score += 0.25
        elif any(marker in summary for marker in ["demo", "演示", "示例", "样例", "原型"]):
            score += 0.12
    if {"workflow", "工作流"}.intersection(terms) and any(marker in title for marker in ["workflow", "工作流", "流程"]):
        score += 0.12
    if set(doc.get("project_ids", [])).intersection(set(query_plan.get("project_hints", []))):
        score += 0.25
    if doc.get("owner_user_id") in set(query_plan.get("user_hints", [])):
        score += 0.25
    if workspace and doc.get("workspace_id") == workspace.workspace_id:
        score += 0.2
    if doc.get("view_route") == "capabilities" and "capability_search" in query_plan.get("question_types", []):
        score += 0.12
    score -= risk_score_penalty(string_list(doc.get("risk_flags")))
    return round(max(0.0, score), 4)


def resource_matches_search_scope(
    resource: ResourceManifest,
    doc: dict[str, Any],
    scope: str,
    workspace: WorkspaceRecord | None,
) -> bool:
    if scope in {"", "all", "local"}:
        return True
    if scope == "team":
        return (
            resource.status == "shared"
            and resource.space != "personal"
            and resource.visibility not in {"private", "personal"}
        )
    if scope in {"workspace", "project"} and workspace:
        authorized_project_ids = governed_project_ids(workspace)
        if authorized_project_ids is not None:
            if not authorized_project_ids:
                return False
            return bool(
                set(string_list(doc.get("project_ids"))).intersection(
                    authorized_project_ids
                )
            )
        workspace_id = workspace.workspace_id
        if workspace_id and (doc.get("workspace_id") == workspace_id or workspace_id in set(string_list(doc.get("project_ids")))):
            return True
        if scope == "workspace":
            return False
    return resource.space == scope or resource.visibility == scope


_GENERIC_RERANK_CACHE_LOCK = threading.Lock()
_GENERIC_RERANK_CACHE: OrderedDict[str, tuple[float, tuple[list[str], dict[str, Any]]]] = (
    OrderedDict()
)
_GENERIC_RERANK_CACHE_TTL_SECONDS = 300.0
_GENERIC_RERANK_CACHE_MAX_ENTRIES = 512


def should_use_search_rerank(scored: list[tuple[float, dict[str, Any], ResourceManifest]], rerank: str) -> bool:
    if rerank in {"off", "false", "disabled"}:
        return False
    if rerank in {"on", "true", "force"}:
        return len(scored) >= 2
    if central_search_rerank_mode() in {"off", "agent_delegated"}:
        return False
    if len(scored) < 4:
        return False
    top = scored[0][0]
    second = scored[1][0]
    if top - second >= 0.15:
        return False
    fourth = scored[min(3, len(scored) - 1)][0]
    return top - fourth < 0.25


def rerank_search_results(
    query: str,
    query_plan: dict[str, Any],
    scored: list[tuple[float, dict[str, Any], ResourceManifest]],
) -> tuple[list[str], dict[str, Any]]:
    candidates = [
        {
            "resource_id": resource.resource_id,
            "title": doc.get("title", ""),
            "resource_type": doc.get("resource_type", ""),
            "summary": str(doc.get("summary_short", ""))[:400],
            "tags": doc.get("tags", []),
            "intents": doc.get("intents", []),
            "examples": doc.get("examples", [])[:2],
            "score": score,
            "risk_flags": doc.get("risk_flags", []),
        }
        for score, doc, resource in scored
    ]
    cache_key = hashlib.sha256(
        json.dumps(
            {
                "fn": id(central_search_rerank_json),
                "query": str(query).strip().casefold(),
                "terms": sorted(str(t).casefold() for t in query_plan.get("terms", [])),
                "candidates": [
                    (
                        item["resource_id"],
                        item["title"],
                        hashlib.sha256(item["summary"].encode("utf-8")).hexdigest()[:16],
                    )
                    for item in candidates
                ],
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    now = time.monotonic()
    with _GENERIC_RERANK_CACHE_LOCK:
        cached = _GENERIC_RERANK_CACHE.get(cache_key)
        if cached is not None:
            expires_at, (cached_ids, cached_meta) = cached
            if expires_at > now:
                _GENERIC_RERANK_CACHE.move_to_end(cache_key)
                return list(cached_ids), {**cached_meta, "cache": "hit"}
            _GENERIC_RERANK_CACHE.pop(cache_key, None)
    try:
        result = central_search_rerank_json(query, query_plan, candidates)
    except CentralStewardLLMError as exc:
        return [], {"status": "skipped", "reason": str(exc)}
    ids = [item for item in string_list(result.get("resource_ids")) if any(candidate["resource_id"] == item for candidate in candidates)]
    if not ids:
        return [], {"status": "skipped", "reason": "llm_returned_no_valid_resource_ids"}
    meta = {"status": "used", "resource_ids": ids, "reason": str(result.get("reason", ""))}
    with _GENERIC_RERANK_CACHE_LOCK:
        _GENERIC_RERANK_CACHE[cache_key] = (
            now + _GENERIC_RERANK_CACHE_TTL_SECONDS,
            (list(ids), dict(meta)),
        )
        _GENERIC_RERANK_CACHE.move_to_end(cache_key)
        while len(_GENERIC_RERANK_CACHE) > _GENERIC_RERANK_CACHE_MAX_ENTRIES:
            _GENERIC_RERANK_CACHE.popitem(last=False)
    return ids, meta


def central_candidate_payload(
    resource: ResourceManifest,
    doc: dict[str, Any],
    score: float,
    identity: Identity,
    workspace: WorkspaceRecord | None,
    query_plan: dict[str, Any],
) -> dict[str, Any]:
    if resource.status == "revoked" or resource.access.publish_state == "revoked":
        access_status = "revoked"
    elif not can_read(identity, resource, workspace):
        access_status = "needs_permission"
    elif resource.content_strategy.mode == "reference_only":
        access_status = "summary_only"
    else:
        access_status = "readable_now"
    risks = central_risk_flags(resource)
    return {
        "resource_id": resource.resource_id,
        "exact_selector": exact_resource_selector(resource),
        "title": resource.title,
        "resource_type": resource.resource_type,
        "owner_user_id": resource.owner_user_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "access_status": access_status,
        "summary": doc.get("summary_short", resource.content_index.summary),
        "revision": int(doc.get("revision", resource.source.metadata.get("revision", 0)) or 0),
        "updated_at": doc.get("updated_at", resource.updated_at),
        "module_terms": doc.get("module_terms", []),
        "design_domain": doc.get("design_domain", ""),
        "object_kind": doc.get("object_kind", ""),
        "design_object_key": doc.get("design_object_key", ""),
        "canonical_name": doc.get("canonical_name", ""),
        "object_aliases": doc.get("object_aliases", []),
        "document_role": doc.get("document_role", ""),
        "lifecycle_state": doc.get("lifecycle_state", ""),
        "relative_path_display": doc.get("relative_path_display", ""),
        "artifact_members": list(doc.get("artifact_members", []))[:20],
        "tags": doc.get("tags", resource.content_index.tags),
        "intents": doc.get("intents", resource.content_index.intents),
        "confidence": score,
        "recommend_reason": doc.get("central_recommend_reason") or recommend_reason_from_query(doc, query_plan),
        "central_view_route": doc.get("view_route", ""),
        "risk_flags": risks,
        "applicability": doc.get("applicability", []),
        "anti_applicability": doc.get("anti_applicability", []),
        "source_display": doc.get("source_display", resource.source.path_display or resource.source.source_type),
        "requires_user_confirmation": requires_confirmation_for_risks(risks),
        "matched_fields": matched_fields(doc, query_plan),
        "allowed_next_actions": ["inspect_context_resource", "check_context_access", "get_context_pack"],
    }


def recommend_reason_from_query(doc: dict[str, Any], query_plan: dict[str, Any]) -> str:
    fields = matched_fields(doc, query_plan)
    if fields:
        return "命中 " + "、".join(fields[:4]) + "，适合作为当前问题的候选上下文。"
    if doc.get("resource_type") in {"project_rule", "cursor_rule"}:
        return "项目规则类资源，适合先加载以避免 Agent 偏离项目约束。"
    if doc.get("view_route") == "capabilities":
        return "团队能力类资源，可复用到当前任务执行。"
    return "当前权限范围内可见的上下文资源。"


def matched_fields(doc: dict[str, Any], query_plan: dict[str, Any]) -> list[str]:
    fields: list[str] = []
    if set(doc.get("project_ids", [])).intersection(set(query_plan.get("project_hints", []))):
        fields.append("project")
    if doc.get("owner_user_id") in set(query_plan.get("user_hints", [])):
        fields.append("user")
    if doc.get("resource_type") in set(query_plan.get("type_hints", [])):
        fields.append("resource_type")
    if set(doc.get("question_types", [])).intersection(set(query_plan.get("question_types", []))):
        fields.append("question_type")
    terms = set(query_plan.get("terms", []))
    if set(doc.get("tags", [])).intersection(terms):
        fields.append("tags")
    if set(doc.get("intents", [])).intersection(terms):
        fields.append("intents")
    if set(doc.get("entities", [])).intersection(terms):
        fields.append("entities")
    member_text = " ".join(
        " ".join(
            [
                str(item.get("relative_path", "")),
                str(item.get("title", "")),
                " ".join(item.get("module_terms", [])),
            ]
        )
        for item in doc.get("artifact_members", [])
        if isinstance(item, dict)
    ).casefold()
    if any(str(term).casefold() in member_text for term in terms if len(str(term).strip()) >= 2):
        fields.append("artifact_member")
    return fields


def project_entry(project: ProjectRecord) -> dict[str, Any]:
    return {
        "project_id": project.project_id,
        "display_name": project.display_name,
        "aliases": project.aliases,
        "workspace_ids": project.workspace_ids,
        "repo_fingerprints": project.repo_fingerprints,
        "governance_state": project.governance_state,
        "access_principals": sorted(set(project.access_principals)),
        "maintainers": [item.user_id for item in project.maintainers],
        "official_resource_ids": project.official_resource_ids,
        "status": project.status,
        "created_by": project.created_by,
        "updated_at": project.updated_at,
    }


def string_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value] if value else []
    if isinstance(value, list):
        return [str(item) for item in value if str(item)]
    return [str(value)]


def normalized_string_list(value: Any, limit: int = CENTRAL_STEWARD_MAX_LIST_ITEMS, max_length: int = 80) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for item in string_list(value):
        cleaned = clean_string(item)
        if not cleaned:
            continue
        cleaned = " ".join(cleaned.split())
        if len(cleaned) > max_length:
            cleaned = cleaned[:max_length].rstrip()
        key = cleaned.lower()
        if key in seen:
            continue
        seen.add(key)
        result.append(cleaned)
        if len(result) >= limit:
            break
    return result


def split_ids(value: str) -> list[str]:
    if not value:
        return []
    return [item.strip() for item in value.replace(";", ",").split(",") if item.strip()]


def validate_json_schema_like(value: Any, schema: dict[str, Any], path: str = "$", optional: bool = False) -> list[str]:
    if optional and (value is None or value == {}):
        return []
    errors: list[str] = []
    expected = schema.get("type")
    if expected == "object":
        if not isinstance(value, dict):
            return [f"{path}:type_object_required"]
        required = schema.get("required", [])
        for key in required:
            item = value.get(key)
            if key not in value or item is None or (isinstance(item, str) and not item.strip()):
                errors.append(f"{path}.{key}:required")
        properties = schema.get("properties", {})
        for key, child_schema in properties.items():
            if key not in value:
                continue
            child_value = value.get(key)
            child_optional = key not in required
            errors.extend(validate_json_schema_like(child_value, child_schema, f"{path}.{key}", optional=child_optional))
        return errors
    if expected == "array":
        if value is None and optional:
            return []
        if not isinstance(value, list):
            return [f"{path}:type_array_required"]
        min_items = schema.get("minItems")
        if isinstance(min_items, int) and len(value) < min_items:
            errors.append(f"{path}:min_items_{min_items}")
        item_schema = schema.get("items")
        if item_schema:
            for index, item in enumerate(value):
                errors.extend(validate_json_schema_like(item, item_schema, f"{path}[{index}]", optional=False))
        return errors
    if expected == "string":
        if value is None and optional:
            return []
        if not isinstance(value, str):
            return [f"{path}:type_string_required"]
        min_length = schema.get("minLength")
        if isinstance(min_length, int) and len(value.strip()) < min_length:
            errors.append(f"{path}:min_length_{min_length}")
        enum = schema.get("enum")
        if enum and value not in enum:
            errors.append(f"{path}:enum_invalid")
        return errors
    if expected == "number":
        if value is None and optional:
            return []
        if not isinstance(value, (int, float)) or isinstance(value, bool):
            return [f"{path}:type_number_required"]
        minimum = schema.get("minimum")
        maximum = schema.get("maximum")
        numeric = float(value)
        if isinstance(minimum, (int, float)) and numeric < float(minimum):
            errors.append(f"{path}:minimum_{minimum}")
        if isinstance(maximum, (int, float)) and numeric > float(maximum):
            errors.append(f"{path}:maximum_{maximum}")
        return errors
    return errors


def validate_steward_decision(raw: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {}, ["decision_must_be_object"]
    normalized_raw = dict(raw)
    duplicate_hint = normalized_raw.get("duplicate_hint")
    if isinstance(duplicate_hint, dict) and not string_list(duplicate_hint.get("resource_ids")):
        normalized_raw.pop("duplicate_hint", None)
    errors.extend(validate_json_schema_like(normalized_raw, CENTRAL_STEWARD_DECISION_SCHEMA))
    schema_version = clean_string(normalized_raw.get("schema_version")) or CENTRAL_STEWARD_SCHEMA_VERSION
    summary = clean_string(normalized_raw.get("summary"))
    reason = clean_string(normalized_raw.get("reason"))
    recommend_reason = clean_string(normalized_raw.get("recommend_reason"))
    view_route = clean_string(normalized_raw.get("view_route")).lower()
    confidence = normalized_raw.get("confidence")
    if not summary:
        errors.append("summary_required")
    if not reason:
        errors.append("reason_required")
    if view_route not in {"projects", "users", "capabilities"}:
        errors.append("view_route_invalid")
    if not isinstance(confidence, (int, float)):
        errors.append("confidence_number_required")
        confidence_value = 0.1
    else:
        confidence_value = round(min(0.95, max(0.1, float(confidence))), 4)
    return {
        "schema_version": schema_version,
        "summary": summary,
        "tags": normalized_string_list(normalized_raw.get("tags"), limit=10, max_length=48),
        "intents": normalized_string_list(normalized_raw.get("intents"), limit=10, max_length=64),
        "examples": normalized_string_list(normalized_raw.get("examples"), limit=5, max_length=120),
        "view_route": view_route,
        "reason": reason,
        "recommend_reason": recommend_reason,
        "applicability": normalized_string_list(normalized_raw.get("applicability"), limit=8, max_length=100),
        "anti_applicability": normalized_string_list(normalized_raw.get("anti_applicability"), limit=8, max_length=100),
        "risk_flags": normalized_string_list(normalized_raw.get("risk_flags"), limit=10, max_length=64),
        "confidence": confidence_value,
        "maintenance_actions": maintenance_actions_from_llm(normalized_raw.get("maintenance_actions")),
        "duplicate_hint": duplicate_hint_from_llm(normalized_raw.get("duplicate_hint")),
    }, errors


def batch_decisions_by_resource_id(raw: dict[str, Any], expected_resource_ids: set[str]) -> tuple[dict[str, dict[str, Any]], list[str]]:
    errors: list[str] = []
    if not isinstance(raw, dict):
        return {}, ["batch_decision_must_be_object"]
    decisions = raw.get("decisions")
    if not isinstance(decisions, list):
        return {}, ["batch_decisions_array_required"]
    mapped: dict[str, dict[str, Any]] = {}
    for index, item in enumerate(decisions):
        if not isinstance(item, dict):
            errors.append(f"decisions[{index}]:object_required")
            continue
        resource_id = clean_string(item.get("resource_id"))
        if not resource_id:
            errors.append(f"decisions[{index}]:resource_id_required")
            continue
        if resource_id not in expected_resource_ids:
            errors.append(f"decisions[{index}]:unexpected_resource_id:{resource_id}")
            continue
        if resource_id in mapped:
            errors.append(f"decisions[{index}]:duplicate_resource_id:{resource_id}")
            continue
        mapped[resource_id] = item
    return mapped, errors


def duplicate_hint_from_llm(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    resource_ids = string_list(value.get("resource_ids"))
    reason = clean_string(value.get("reason"))
    confidence = value.get("confidence")
    if not resource_ids or not reason:
        return {}
    if not isinstance(confidence, (int, float)):
        confidence = 0.5
    return {
        "resource_ids": resource_ids,
        "confidence": round(min(0.95, max(0.1, float(confidence))), 4),
        "reason": reason,
    }


def filter_duplicate_hint(value: dict[str, Any], existing_resource_ids: set[str]) -> dict[str, Any]:
    if not value:
        return {}
    resource_ids = [item for item in string_list(value.get("resource_ids")) if item in existing_resource_ids]
    if not resource_ids:
        return {}
    return {
        **value,
        "resource_ids": resource_ids,
    }


def maintenance_actions_from_llm(value: Any) -> list[dict[str, str]]:
    if value is None:
        return []
    raw_items = value if isinstance(value, list) else [value]
    actions: list[dict[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for raw in raw_items:
        if isinstance(raw, dict):
            action_type = clean_string(raw.get("action_type")) or "review"
            reason = clean_string(raw.get("reason"))
            priority = clean_string(raw.get("priority")).lower() or "normal"
        else:
            action_type = "review"
            reason = clean_string(raw)
            priority = "normal"
        if action_type not in {"review", "merge", "deprecate", "refresh", "promote", "split", "owner_confirm"}:
            action_type = "review"
        if priority not in {"low", "normal", "high"}:
            priority = "normal"
        if not reason:
            continue
        if len(reason) > 160:
            reason = reason[:160].rstrip()
        key = (action_type, reason.lower())
        if key in seen:
            continue
        seen.add(key)
        actions.append({"action_type": action_type, "reason": reason, "priority": priority})
        if len(actions) >= 8:
            break
    return actions


def route_guard(view_route: str, project: ProjectRecord | None) -> dict[str, str] | None:
    if view_route == "projects" and project is None:
        return {
            "view_route": "users",
            "risk_flag": "project_identity_required_for_project_view",
            "reason": "Central Steward LLM 请求写入 projects 视图，但当前资源缺少 workspace / repo fingerprint，无法建立项目身份；工程层按边界保留到 users 视图。",
        }
    return None


def engineering_view_route_preference(resource: ResourceManifest, current_route: str) -> str:
    if current_route not in {"projects", "users", "capabilities"}:
        return current_route
    text = central_route_signal_text(resource)
    title_path_text = " ".join([resource.title, resource.source.relative_path, resource.source.path_display]).lower()
    route_hint = str(resource.source.metadata.get("route_hint", ""))
    role = str(resource.source.metadata.get("project_context_role", ""))
    hard_project_markers = {
        "全局规则",
        "接口规范",
        "行为准则",
        "适配说明",
        "agents.md",
        "global.mdc",
    }
    title_rule_markers = {"规则", "规范", "准则"}
    has_title_rule_marker = any(marker in resource.title for marker in title_rule_markers)
    has_title_workflow_marker = any(marker in resource.title.lower() for marker in {"工作流", "workflow", "方法论", "demo", "mvp", "研究", "学习", "拆解"})
    if resource.resource_type == "project_rule" or any(marker.lower() in title_path_text for marker in hard_project_markers):
        return "projects"
    if has_title_rule_marker and not has_title_workflow_marker:
        return "projects"
    if resource.resource_type in {"workflow", "codex_skill", "cursor_skill", "project_skill"}:
        return "capabilities"
    if route_hint == "capability_view" or role in {"project_skill", "project_workflow", "project_agent_asset"}:
        return "capabilities"
    capability_markers = {
        "workflow",
        "工作流",
        "方法论",
        "方法",
        "skill",
        "能力",
        "demo",
        "mvp",
        "研究",
        "学习",
        "拆解",
        "生成",
        "checklist",
        "prompt",
    }
    if any(marker.lower() in text for marker in capability_markers):
        return "capabilities"
    return current_route


def engineering_pending_view_route(resource: ResourceManifest) -> str:
    preferred = engineering_view_route_preference(resource, "users")
    return preferred if preferred in {"projects", "users", "capabilities"} else "users"


def central_route_signal_text(resource: ResourceManifest) -> str:
    values = [
        resource.title,
        resource.description,
        resource.resource_type,
        resource.source.relative_path,
        resource.source.path_display,
        resource.content_index.summary,
        " ".join(resource.content_index.tags),
        " ".join(resource.content_index.intents),
        str(resource.source.metadata.get("route_hint", "")),
        str(resource.source.metadata.get("project_context_role", "")),
    ]
    return " ".join(values).lower()


def central_steward_retry_backoff_seconds(attempt_count: int) -> int:
    exponent = max(0, min(20, int(attempt_count) - 1))
    return min(
        CENTRAL_STEWARD_RETRY_MAX_SECONDS,
        CENTRAL_STEWARD_RETRY_BASE_SECONDS * (2**exponent),
    )


def maintenance_job_sort_key(job: MaintenanceJob) -> tuple[int, int, str, str]:
    type_rank = 0 if job.job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE else 1
    priority_rank = {"high": 0, "normal": 1, "low": 2}.get(str(job.payload.get("priority", "normal")), 1)
    return (type_rank, priority_rank, job.created_at, job.job_id)


def related_resource_score(
    resource: ResourceManifest,
    candidate: ResourceManifest,
    project: ProjectRecord | None,
) -> float:
    score = 0.0
    if candidate.owner_user_id == resource.owner_user_id:
        score += 0.8
    if candidate.resource_type == resource.resource_type:
        score += 1.0
    if resource.workspace_id and candidate.workspace_id == resource.workspace_id:
        score += 1.2
    if resource.source.repo_fingerprint and candidate.source.repo_fingerprint == resource.source.repo_fingerprint:
        score += 1.2
    if project and (
        candidate.workspace_id in project.workspace_ids
        or candidate.source.repo_fingerprint in project.repo_fingerprints
        or candidate.resource_id in project.official_resource_ids
    ):
        score += 1.0
    tag_overlap = set(resource.content_index.tags) & set(candidate.content_index.tags)
    intent_overlap = set(resource.content_index.intents) & set(candidate.content_index.intents)
    score += min(1.5, len(tag_overlap) * 0.35)
    score += min(1.5, len(intent_overlap) * 0.45)
    title_tokens = text_tokens(resource.title) & text_tokens(candidate.title)
    summary_tokens = text_tokens(resource.content_index.summary) & text_tokens(candidate.content_index.summary)
    score += min(0.8, len(title_tokens) * 0.2)
    score += min(0.8, len(summary_tokens) * 0.1)
    score += min(0.4, float(candidate.quality.confidence) * 0.2)
    return round(score, 4)


def text_tokens(value: str) -> set[str]:
    normalized = "".join(ch.lower() if ch.isalnum() else " " for ch in value)
    return {item for item in normalized.split() if len(item) >= 2}


def resource_type_guidelines() -> dict[str, str]:
    return {
        "project_rule": "项目内必须遵循的规则；优先进入 projects，除非缺少项目身份。",
        "cursor_rule": "项目或工具规则；全局规则、接口规范、行为准则进入 projects；workflow、demo、MVP、研究、学习、拆解、方法论类规则进入 capabilities。",
        "codex_skill": "可复用技能；默认进入 capabilities，并用 applicability/anti_applicability 说明项目边界。",
        "cursor_skill": "可复用技能；默认进入 capabilities，并用 applicability/anti_applicability 说明项目边界。",
        "workflow": "流程方法；跨项目通用时进入 capabilities，个人流程或证据不足时进入 users。",
        "context_note": "备注或补充；默认 users，只有明确项目身份和项目价值时进入 projects。",
        "artifact": "用户产出文档；默认 users 或 projects，不应因质量高自动进入 capabilities。",
        "methodology": "个人方法论；默认 users，经过明确跨项目抽象时才进入 capabilities。",
    }


def view_route_guidelines() -> dict[str, str]:
    return {
        "projects": "资源服务某个项目维度，并且 manifest 提供 workspace_id、repo_fingerprint、matched_project 或清晰项目证据；项目目录位置只是证据之一，不能单独压过 workflow/skill 的能力属性。",
        "users": "资源主要归属于个人、归属不清、风险较高、证据不足或只是个人 artifact。",
        "capabilities": "资源是可复用能力，能帮助其他 Agent 完成 workflow、skill、checklist、prompt、demo/MVP/研究/学习/拆解或方法论类任务；即使来自某项目，也可通过适用边界表达项目约束。",
    }


def risk_flag_guidelines() -> dict[str, str]:
    return {
        "sensitive_content_detected": "manifest 或本地抽取提示中出现敏感信息风险。",
        "permission_boundary_unclear": "资源的 discover/read/publish 语义或归属边界不清。",
        "project_identity_required_for_project_view": "资源看似项目相关，但缺少稳定 workspace/repo/project 身份。",
        "scope_requires_confirmation": "资源可能跨用户、跨项目或跨团队使用，需要使用端确认上下文范围。",
        "stale_or_unverified": "资源可能过期、缺少 last_verified 或与当前项目状态不一致。",
        "conflict_with_existing_resource": "资源与 existing_resources 中已有规则、流程或说明存在冲突。",
        "duplicate_candidate": "资源与 existing_resources 高度重叠，但还不足以自动合并。",
    }


def maintenance_action_guidelines() -> dict[str, str]:
    return {
        "review": "需要治理者后续检查，但不阻塞当前发布。",
        "merge": "疑似重复或可合并内容；工程层只创建 merge proposal，不自动合并。",
        "deprecate": "已有更新替代资源时可建议废弃旧资源。",
        "refresh": "资源可能过期或摘要不足，建议重新抽取或重新验证。",
        "promote": "资源具备跨项目复用价值，可建议沉淀为团队能力或官方资源候选。",
        "split": "资源混合多个主题或多个项目边界，建议拆分。",
        "owner_confirm": "需要资源 owner 或项目负责人确认归属、范围或官方性。",
    }


def merge_proposal_payload(resource: ResourceManifest, duplicate_hint: dict[str, Any]) -> dict[str, Any]:
    duplicate_ids = string_list(duplicate_hint.get("resource_ids"))
    canonical = duplicate_ids[0] if duplicate_ids else resource.resource_id
    return {
        "proposal_schema": "central_steward.merge_proposal.v1",
        "primary_resource_id": canonical,
        "candidate_resource_id": resource.resource_id,
        "related_resource_ids": duplicate_ids,
        "duplicate_confidence": duplicate_hint.get("confidence", 0.5),
        "alias_map": {resource.resource_id: canonical} if canonical != resource.resource_id else {},
        "supersedes": [
            {"superseded_resource_id": resource.resource_id, "superseded_by_resource_id": canonical}
        ] if canonical != resource.resource_id else [],
        "tombstone_candidates": [resource.resource_id] if canonical != resource.resource_id else [],
        "keep_separate_if": [
            "资源适用范围不同",
            "owner 不同且维护责任无法合并",
            "项目边界或权限边界不同",
        ],
        "proposal": "compare_then_merge_deprecate_or_keep_separate",
    }


def should_suggest_official_resource(
    resource: ResourceManifest,
    project: ProjectRecord | None,
    decision: dict[str, Any],
) -> bool:
    if project is None or project.governance_state != "public":
        return False
    if resource.resource_id in project.official_resource_ids:
        return False
    if decision["view_route"] != "projects" or decision["confidence"] < 0.75:
        return False
    blocking_risks = {"sensitive_content_detected", "permission_boundary_unclear", "project_identity_required_for_project_view"}
    if blocking_risks & set(decision["risk_flags"]):
        return False
    promotable_types = {"project_rule", "cursor_rule", "workflow", "codex_skill", "cursor_skill", "context_note"}
    if resource.resource_type in promotable_types:
        return True
    return any(action["action_type"] == "promote" for action in decision["maintenance_actions"])


def priority_for_risk_flags(flags: list[str]) -> str:
    high_risks = {"sensitive_content_detected", "permission_boundary_unclear", "conflict_with_existing_resource"}
    if high_risks & set(flags):
        return "high"
    if flags:
        return "normal"
    return "low"


def priority_for_confidence(confidence: Any) -> str:
    try:
        value = float(confidence)
    except (TypeError, ValueError):
        value = 0.5
    if value >= 0.8:
        return "high"
    if value >= 0.55:
        return "normal"
    return "low"


def resource_state(resource: ResourceManifest) -> dict[str, Any]:
    return {
        "space": resource.space,
        "visibility": resource.visibility,
        "summary": resource.content_index.summary,
        "tags": list(resource.content_index.tags),
        "intents": list(resource.content_index.intents),
        "confidence": resource.quality.confidence,
        "review_state": resource.quality.review_state,
        "central_view_route": resource.source.metadata.get("central_view_route", ""),
        "central_steward_status": resource.source.metadata.get("central_steward_status", ""),
    }


def steward_work_token(
    resource: ResourceManifest,
    project: ProjectRecord | None,
) -> str:
    """Fence an asynchronous LLM decision to its exact authority inputs."""

    return sha256_text(
        json.dumps(
            {
                "resource": to_plain(resource),
                "matched_project": to_plain(project) if project else None,
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    )


def publish_decision(
    resource: ResourceManifest,
    incoming: ResourceManifest,
    publish_action: str,
    requires_steward: bool,
) -> dict[str, Any]:
    return {
        "resource": resource,
        "incoming_resource": incoming,
        "publish_action": publish_action,
        "requires_steward": requires_steward,
    }


def ensure_asset_identity(resource: ResourceManifest, actor: Identity) -> None:
    metadata = resource.source.metadata
    source_identity = metadata.get("source_identity") if isinstance(metadata.get("source_identity"), dict) else {}
    repo = clean_string(
        source_identity.get("repo_fingerprint")
        or resource.source.repo_fingerprint
        or metadata.get("repo_fingerprint")
    )
    relative_path = clean_string(
        source_identity.get("relative_path")
        or resource.source.relative_path
        or resource.source.path_display
    ).replace("\\", "/").strip("/")
    resource_type = clean_string(source_identity.get("resource_type") or resource.resource_type)
    owner_user_id = clean_string(source_identity.get("owner_user_id") or resource.owner_user_id or actor.user_id)
    space = clean_string(source_identity.get("space") or resource.space or "team").lower()
    project_asset_key = clean_string(source_identity.get("project_asset_key") or metadata.get("project_asset_key"))
    if not project_asset_key and repo and relative_path and space in {"workspace", "project", "team"}:
        project_asset_key = stable_id("asset", f"project:{repo.lower()}:{relative_path.lower()}:{resource_type.lower()}")
    owner_asset_key = clean_string(source_identity.get("owner_asset_key") or metadata.get("owner_asset_key"))
    if not owner_asset_key:
        owner_asset_key = stable_id(
            "asset",
            f"owner:{owner_user_id}:{space}:{repo.lower()}:{relative_path.lower()}:{resource_type.lower()}",
        )
    normalized = {
        "schema_version": CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION,
        "owner_user_id": owner_user_id,
        "space": space,
        "repo_fingerprint": repo,
        "relative_path": relative_path,
        "resource_type": resource_type,
        "owner_asset_key": owner_asset_key,
        "project_asset_key": project_asset_key,
    }
    metadata["source_identity"] = normalized
    metadata["owner_asset_key"] = owner_asset_key
    metadata["project_asset_key"] = project_asset_key
    metadata["central_asset_identity_schema"] = CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION


def asset_identity(resource: ResourceManifest) -> dict[str, str]:
    raw = resource.source.metadata.get("source_identity")
    if isinstance(raw, dict):
        return {str(key): clean_string(value) for key, value in raw.items()}
    return {
        "owner_asset_key": clean_string(resource.source.metadata.get("owner_asset_key")),
        "project_asset_key": clean_string(resource.source.metadata.get("project_asset_key")),
        "repo_fingerprint": resource.source.repo_fingerprint,
        "relative_path": resource.source.relative_path,
        "resource_type": resource.resource_type,
        "owner_user_id": resource.owner_user_id,
        "space": resource.space,
    }


def touch_existing_resource(existing: ResourceManifest, incoming: ResourceManifest, action: str) -> ResourceManifest:
    existing.source.owner_endpoint_id = incoming.source.owner_endpoint_id or existing.source.owner_endpoint_id
    existing.source.last_seen_at = now_iso()
    existing.access = incoming.access
    existing.content_strategy = incoming.content_strategy
    existing.status = incoming.status or existing.status
    existing.visibility = incoming.visibility or existing.visibility
    existing.source.metadata["central_publish_action"] = action
    existing.source.metadata["last_publish_seen_at"] = now_iso()
    existing.source.metadata["central_publish_seen_count"] = int(existing.source.metadata.get("central_publish_seen_count", 0) or 0) + 1
    if incoming.source.metadata.get("publish_reason"):
        existing.source.metadata["publish_reason"] = incoming.source.metadata["publish_reason"]
    ensure_asset_identity(existing, Identity(user_id=existing.owner_user_id, local_device_id=existing.source.owner_endpoint_id or "central"))
    existing.updated_at = now_iso()
    return existing


def add_project_mirror(canonical: ResourceManifest, incoming: ResourceManifest) -> ResourceManifest:
    ensure_asset_identity(incoming, Identity(user_id=incoming.owner_user_id, local_device_id=incoming.source.owner_endpoint_id or "central"))
    incoming_identity = asset_identity(incoming)
    mirror = {
        "owner_user_id": incoming.owner_user_id,
        "resource_id": incoming.resource_id,
        "owner_asset_key": incoming_identity.get("owner_asset_key", ""),
        "owner_endpoint_id": incoming.source.owner_endpoint_id,
        "content_hash": incoming.source.last_known_hash,
        "last_seen_at": now_iso(),
    }
    mirrors = [
        item
        for item in list(canonical.source.metadata.get("asset_mirrors", []))
        if isinstance(item, dict) and item.get("owner_asset_key") != mirror["owner_asset_key"]
    ]
    mirrors.append(mirror)
    canonical.source.metadata["asset_mirrors"] = mirrors
    canonical.source.metadata["central_publish_action"] = "project_mirror"
    canonical.source.metadata["last_publish_seen_at"] = now_iso()
    canonical.source.metadata["central_publish_seen_count"] = int(canonical.source.metadata.get("central_publish_seen_count", 0) or 0) + 1
    canonical.updated_at = now_iso()
    return canonical


def clean_string(value: Any) -> str:
    return str(value or "").strip()


def merge_unique(left: list[str], right: list[str]) -> list[str]:
    seen: set[str] = set()
    merged: list[str] = []
    for item in [*left, *right]:
        if not item or item in seen:
            continue
        seen.add(item)
        merged.append(item)
    return merged


def merge_maintainers(left: list[ProjectMaintainer], right: list[ProjectMaintainer]) -> list[ProjectMaintainer]:
    merged: dict[str, ProjectMaintainer] = {item.user_id: item for item in left}
    for item in right:
        merged[item.user_id] = item
    return list(merged.values())


def merge_project_governance_state(left: str, right: str) -> str:
    if "public" in {left, right}:
        return "public"
    return right or left or "private"


def sort_projects_for_matching(projects: list[ProjectRecord]) -> list[ProjectRecord]:
    return sorted(
        projects,
        key=lambda item: (
            item.status != "active",
            item.governance_state != "public",
            item.updated_at,
        ),
        reverse=False,
    )


def project_for_repo_from_projects(
    repo_fingerprint: str,
    projects: list[ProjectRecord],
    *,
    active_only: bool = False,
) -> ProjectRecord | None:
    if not repo_fingerprint:
        return None
    for project in sort_projects_for_matching(projects):
        if active_only and project.status != "active":
            continue
        if repo_fingerprint in project.repo_fingerprints:
            return project
    return None


def project_for_resource_from_projects(resource: ResourceManifest, projects: list[ProjectRecord]) -> ProjectRecord | None:
    public_match = public_project_for_resource(resource, projects)
    if public_match is not None:
        return public_match
    explicit_project_id = (
        resource.source.metadata.get("matched_project_id")
        or resource.source.metadata.get("matched_public_project_id")
    )
    if explicit_project_id:
        for project in projects:
            if project.project_id == explicit_project_id:
                return project
    for project in sort_projects_for_matching(projects):
        if resource.resource_id in project.official_resource_ids:
            return project
        if resource.workspace_id and (resource.workspace_id == project.project_id or resource.workspace_id in project.workspace_ids):
            return project
        if resource.source.repo_fingerprint and resource.source.repo_fingerprint in project.repo_fingerprints:
            return project
    return None


def public_project_for_resource(resource: ResourceManifest, projects: list[ProjectRecord]) -> ProjectRecord | None:
    for project in sort_projects_for_matching(projects):
        if project.governance_state != "public":
            continue
        if resource.resource_id in project.official_resource_ids:
            return project
        if resource.workspace_id and (resource.workspace_id == project.project_id or resource.workspace_id in project.workspace_ids):
            return project
        if resource.source.repo_fingerprint and resource.source.repo_fingerprint in project.repo_fingerprints:
            return project
    return None


def project_access_allows(identity: Identity, project: ProjectRecord) -> bool:
    return bool(
        discover_principals(identity).intersection(
            set(project.access_principals)
        )
    )


def project_from_dict(data: dict[str, Any]) -> ProjectRecord:
    allowed = {field.name for field in fields(ProjectRecord)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(
            f"ProjectRecord_unknown_fields:{','.join(unknown)}"
        )
    copied = dict(data)
    copied["maintainers"] = [maintainer_from_dict(item) for item in copied.get("maintainers", [])]
    return ProjectRecord(**copied)


def maintainer_from_dict(data: dict[str, Any]) -> ProjectMaintainer:
    allowed = {field.name for field in fields(ProjectMaintainer)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(
            f"ProjectMaintainer_unknown_fields:{','.join(unknown)}"
        )
    return ProjectMaintainer(**data)
