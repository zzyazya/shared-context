from __future__ import annotations

import json
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..contracts.models import (
    Identity,
    MaintenanceJob,
    ProjectMaintainer,
    ProjectRecord,
    ResourceManifest,
)
from .steward_llm import CentralStewardLLMError, central_steward_json
from ..contracts.serde import manifest_from_dict
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, safe_name, sha256_text, stable_id, to_plain

CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE = 0.45
CENTRAL_STEWARD_SCHEMA_VERSION = "central_steward.v2"
CENTRAL_STEWARD_MAX_RELATED_RESOURCES = 50
CENTRAL_STEWARD_MAX_LIST_ITEMS = 12
CENTRAL_STEWARD_RETRY_JOB_TYPE = "central_steward_retry_classification"
CENTRAL_STEWARD_RISK_REVIEW_JOB_TYPE = "central_steward_risk_review"
CENTRAL_STEWARD_MERGE_PROPOSAL_JOB_TYPE = "central_steward_merge_proposal"
CENTRAL_STEWARD_OFFICIAL_CANDIDATE_JOB_TYPE = "central_steward_official_resource_candidate"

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
        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        self.paths.ensure()
        if not self.paths.owner_endpoints.exists():
            self.store.write_json(self.paths.owner_endpoints, {"endpoints": {}})
        catalog = self.paths.team_recommendation_index / "catalog.json"
        if not catalog.exists():
            self.store.write_json(catalog, {"generated_at": now_iso(), "resources": []})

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

    def upsert_project(self, project: ProjectRecord) -> ProjectRecord:
        path = project_path(self.paths.team_projects, project.project_id)
        existing = project_from_dict(self.store.read_json(path, {})) if path.exists() else None
        if existing:
            project.created_at = existing.created_at
            project.aliases = merge_unique(existing.aliases, project.aliases)
            project.workspace_ids = merge_unique(existing.workspace_ids, project.workspace_ids)
            project.repo_fingerprints = merge_unique(existing.repo_fingerprints, project.repo_fingerprints)
            project.official_resource_ids = merge_unique(existing.official_resource_ids, project.official_resource_ids)
            project.maintainers = merge_maintainers(existing.maintainers, project.maintainers)
            project.visibility = merge_project_visibility(existing.visibility, project.visibility)
        project.updated_at = now_iso()
        self.store.write_json(path, project)
        self.rebuild_indexes()
        return project

    def list_projects(self) -> list[ProjectRecord]:
        return [project_from_dict(self.store.read_json(path, {})) for path in iter_json_files(self.paths.team_projects)]

    def find_project(self, project_id: str) -> ProjectRecord | None:
        path = project_path(self.paths.team_projects, project_id)
        if not path.exists():
            return None
        return project_from_dict(self.store.read_json(path, {}))

    def find_project_for_workspace(self, workspace_id: str) -> ProjectRecord | None:
        if not workspace_id:
            return None
        for project in sort_projects_for_matching(self.list_projects()):
            if workspace_id == project.project_id or workspace_id in project.workspace_ids:
                return project
        return None

    def find_project_for_resource(self, resource: ResourceManifest) -> ProjectRecord | None:
        return project_for_resource_from_projects(resource, self.list_projects())

    def add_official_resource(self, project_id: str, resource_id: str, actor: Identity) -> ProjectRecord:
        project = self.find_project(project_id)
        if project is None:
            raise KeyError("project_not_found")
        project.official_resource_ids = merge_unique(project.official_resource_ids, [resource_id])
        return self.upsert_project(project)

    def set_project_maintainers(
        self,
        project_id: str,
        maintainer_user_ids: list[str],
        actor_user_id: str = "",
        display_name: str = "",
        create_if_missing: bool = False,
    ) -> ProjectRecord:
        project = self.find_project(project_id)
        if project is None:
            if not create_if_missing:
                raise KeyError("project_not_found")
            project = ProjectRecord(
                project_id=project_id,
                display_name=display_name or project_id,
                created_by=actor_user_id or (maintainer_user_ids[0] if maintainer_user_ids else ""),
            )
        project.display_name = display_name or project.display_name or project_id
        project.visibility = "public"
        project.maintainers = [
            ProjectMaintainer(user_id=user_id, role="maintainer", added_by=actor_user_id)
            for user_id in maintainer_user_ids
        ]
        if not project.created_by and maintainer_user_ids:
            project.created_by = maintainer_user_ids[0]
        project.updated_at = now_iso()
        self.store.write_json(project_path(self.paths.team_projects, project.project_id), project)
        self.rebuild_indexes()
        return project

    def upsert_resource(self, resource: ResourceManifest, actor: Identity) -> ResourceManifest:
        with self.store.lock():
            self.upsert_user(actor)
            self._apply_resource_steward_effects(resource)
            self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
            self._sync_capability_record(resource)
            self._write_authorized_summary_snapshot(resource)
            self.rebuild_indexes()
        return resource

    def revoke_resource(self, resource_id: str) -> ResourceManifest | None:
        resource = self.find_resource(resource_id)
        if resource is None:
            return None
        resource.status = "revoked"
        resource.access.publish_state = "revoked"
        resource.updated_at = now_iso()
        with self.store.lock():
            self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
            self._sync_capability_record(resource)
            self.rebuild_indexes()
        return resource

    def list_resources(self, include_revoked: bool = True) -> list[ResourceManifest]:
        resources = [manifest_from_dict(self.store.read_json(path, {})) for path in iter_json_files(self.paths.team_resources)]
        if include_revoked:
            return sorted(resources, key=lambda item: item.updated_at, reverse=True)
        return sorted([item for item in resources if item.status != "revoked"], key=lambda item: item.updated_at, reverse=True)

    def find_resource(self, resource_id: str) -> ResourceManifest | None:
        path = resource_path(self.paths.team_resources, resource_id)
        if not path.exists():
            return None
        return manifest_from_dict(self.store.read_json(path, {}))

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

    def retry_pending_steward_resources(self, limit: int = 20) -> dict[str, Any]:
        retried: list[dict[str, Any]] = []
        max_items = max(0, min(100, int(limit)))
        with self.store.lock():
            pending = [
                item
                for item in self.list_resources(include_revoked=False)
                if item.source.metadata.get("central_steward_status") == "pending"
            ]
            for resource in pending[:max_items]:
                before = resource.source.metadata.get("central_view_route", "")
                self._apply_resource_steward_effects(resource)
                self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
                self._sync_capability_record(resource)
                self._write_authorized_summary_snapshot(resource)
                retried.append(
                    {
                        "resource_id": resource.resource_id,
                        "before_view_route": before,
                        "after_view_route": resource.source.metadata.get("central_view_route", ""),
                        "status": resource.source.metadata.get("central_steward_status", ""),
                    }
                )
            self.rebuild_indexes()
        return {
            "status": "ok",
            "retried": retried,
            "limit": max_items,
            "remaining_pending": max(0, len(pending) - len(retried)),
        }

    def run_maintenance_jobs(self, limit: int = 20) -> dict[str, Any]:
        max_items = max(0, min(100, int(limit)))
        processed: list[dict[str, Any]] = []
        with self.store.lock():
            jobs = [
                job
                for job in self.list_maintenance_jobs()
                if job.status in {"queued", "retryable"}
            ][:max_items]
            for job in jobs:
                result = self._process_maintenance_job(job)
                processed.append(result)
            self.rebuild_indexes()
        return {
            "status": "ok",
            "processed": processed,
            "limit": max_items,
            "remaining_queued": max(0, len([job for job in self.list_maintenance_jobs() if job.status in {"queued", "retryable"}]) - len(processed)),
        }

    def _process_maintenance_job(self, job: MaintenanceJob) -> dict[str, Any]:
        resource_id = str(job.payload.get("resource_id") or "")
        resource = self.find_resource(resource_id) if resource_id else None
        result: dict[str, Any] = {
            "job_id": job.job_id,
            "job_type": job.job_type,
            "resource_id": resource_id,
        }
        if resource is None:
            job.status = "failed"
            job.payload = {**job.payload, "result": "resource_not_found", "executed_at": now_iso()}
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {**result, "status": job.status, "reason": "resource_not_found"}

        if job.job_type == CENTRAL_STEWARD_RETRY_JOB_TYPE:
            before_status = resource.source.metadata.get("central_steward_status", "")
            if before_status == "pending":
                self._apply_resource_steward_effects(resource)
                self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
                self._sync_capability_record(resource)
                self._write_authorized_summary_snapshot(resource)
            after_status = resource.source.metadata.get("central_steward_status", "")
            job.status = "completed" if after_status == "classified" else "retryable"
            job.payload = {
                **job.payload,
                "before_status": before_status,
                "after_status": after_status,
                "executed_at": now_iso(),
            }
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {**result, "status": job.status, "before_status": before_status, "after_status": after_status}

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
            resource.source.metadata["central_refresh_requested_at"] = now_iso()
            self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
        job.status = action_status
        job.payload = {**job.payload, "executed_at": now_iso(), "result": f"{action_type}_{action_status}"}
        job.updated_at = now_iso()
        self._write_maintenance_job(job)
        return {**result, "status": job.status, "action_type": action_type}

    def rebuild_indexes(self) -> None:
        resources = self.list_resources(include_revoked=False)
        projects = self.list_projects()
        official_resource_to_project_id = {
            resource_id: project.project_id
            for project in projects
            for resource_id in project.official_resource_ids
            if resource_id
        }
        for directory in [
            self.paths.team_index_by_project,
            self.paths.team_index_by_user,
            self.paths.team_index_by_tag,
            self.paths.team_index_by_intent,
            self.paths.team_index_by_type,
        ]:
            clear_json_files(directory)

        by_project: dict[str, list[ResourceManifest]] = {}
        by_user: dict[str, list[ResourceManifest]] = {}
        by_tag: dict[str, list[ResourceManifest]] = {}
        by_intent: dict[str, list[ResourceManifest]] = {}
        by_type: dict[str, list[ResourceManifest]] = {}

        for resource in resources:
            by_user.setdefault(resource.owner_user_id, []).append(resource)
            project = project_for_resource_from_projects(resource, projects)
            project_id = project.project_id if project else ""
            project_id = project_id or official_resource_to_project_id.get(resource.resource_id, "")
            if project_id:
                by_project.setdefault(project_id, []).append(resource)
            for tag in resource.content_index.tags:
                by_tag.setdefault(tag, []).append(resource)
            for intent in resource.content_index.intents:
                by_intent.setdefault(intent, []).append(resource)
            by_type.setdefault(resource.resource_type, []).append(resource)

        write_index_group(self.store, self.paths.team_index_by_project, by_project)
        write_index_group(self.store, self.paths.team_index_by_user, by_user)
        write_index_group(self.store, self.paths.team_index_by_tag, by_tag)
        write_index_group(self.store, self.paths.team_index_by_intent, by_intent)
        write_index_group(self.store, self.paths.team_index_by_type, by_type)
        self.store.write_json(
            self.paths.team_recommendation_index / "catalog.json",
            {
                "generated_at": now_iso(),
                "resources": [catalog_entry(item) for item in resources],
                "catalog_version": self.catalog_version(resources),
                "permission_version": self.permission_version(resources),
            },
        )
        self.rebuild_overview(resources)

    def catalog_version(self, resources: list[ResourceManifest] | None = None) -> str:
        resources = resources if resources is not None else self.list_resources(include_revoked=False)
        digest_input = [
            {
                "resource_id": item.resource_id,
                "updated_at": item.updated_at,
                "status": item.status,
                "summary_hash": sha256_text(item.content_index.summary),
            }
            for item in sorted(resources, key=lambda value: value.resource_id)
        ]
        return sha256_text(str(digest_input))[:16]

    def permission_version(self, resources: list[ResourceManifest] | None = None) -> str:
        resources = resources if resources is not None else self.list_resources(include_revoked=False)
        digest_input = [
            {
                "resource_id": item.resource_id,
                "discover": sorted(item.access.discover),
                "read": sorted(item.access.read),
                "publish_state": item.access.publish_state,
            }
            for item in sorted(resources, key=lambda value: value.resource_id)
        ]
        return sha256_text(str(digest_input))[:16]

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
                "catalog_version": self.catalog_version(resources),
                "permission_version": self.permission_version(resources),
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

    def _apply_resource_steward_effects(self, resource: ResourceManifest) -> None:
        before = resource_state(resource)
        project = self.find_project_for_resource(resource)
        try:
            raw_decision = central_steward_json("classify_resource", self._steward_payload(resource, project))
        except CentralStewardLLMError as exc:
            self._mark_steward_pending(
                resource,
                action_type="llm_required_but_unavailable",
                reason=f"Central Steward LLM 是必需治理能力，但本次不可用：{exc}",
                before=before,
                raw_decision=None,
            )
            return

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

        if decision["view_route"] == "projects" and project is None:
            project = self._ensure_private_project_for_resource(resource)

        guard = route_guard(decision["view_route"], project)
        if guard:
            decision["view_route"] = guard["view_route"]
            decision["risk_flags"] = merge_unique(decision["risk_flags"], [guard["risk_flag"]])
            decision["reason"] = f"{decision['reason']}；{guard['reason']}"

        original_confidence = float(resource.quality.confidence)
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
            resource.source.metadata["matched_project_visibility"] = project.visibility
            if project.visibility == "public":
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
                "project_visibility": project.visibility if project else "",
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
                        "project_visibility": project.visibility if project else "",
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
            {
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
        job = MaintenanceJob(
            job_id=job_id,
            job_type=job_type,
            status=existing.status if existing and existing.status not in {"queued", "retryable"} else "queued",
            reason=reason,
            payload=job_payload,
            created_by=created_by,
            created_at=existing.created_at if existing else now_iso(),
        )
        job.updated_at = now_iso()
        self.store.write_json(path, job)
        return job

    def _steward_payload(self, resource: ResourceManifest, project: ProjectRecord | None) -> dict[str, Any]:
        existing_resources = [catalog_entry(item) for item in self._related_resources_for_steward(resource, project)]
        projects = [project_entry(item) for item in self.list_projects()]
        return {
            "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
            "resource": {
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
            },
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
                "normalize": "归一 summary、tags、intents、examples，降低同义词膨胀。",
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
                "human_review_is_not_required": True,
                "low_confidence_apply_threshold": CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE,
                "risk_flags_are_governance_hints_not_permission_changes": True,
                "risk_flags_affect_recommendation_and_create_maintenance_jobs": True,
                "duplicate_hints_must_reference_existing_resources": True,
                "duplicate_hints_create_merge_proposal_jobs_not_auto_merge": True,
                "maintenance_actions_create_queue_jobs": True,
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

    def _ensure_private_project_for_resource(self, resource: ResourceManifest) -> ProjectRecord | None:
        project_id = resource.workspace_id
        if not project_id and resource.source.repo_fingerprint:
            project_id = stable_id("project", resource.source.repo_fingerprint)
        if not project_id:
            return None
        project = self.find_project(project_id)
        if project is None and resource.source.repo_fingerprint:
            project = project_for_repo_from_projects(resource.source.repo_fingerprint, self.list_projects())
        if project:
            return project
        display_name = (
            clean_string(resource.source.metadata.get("display_name"))
            or clean_string(resource.source.metadata.get("workspace_display_name"))
            or project_id
        )
        project = ProjectRecord(
            project_id=project_id,
            display_name=display_name,
            workspace_ids=[resource.workspace_id] if resource.workspace_id else [],
            repo_fingerprints=[resource.source.repo_fingerprint] if resource.source.repo_fingerprint else [],
            visibility="private",
            created_by=resource.owner_user_id,
        )
        return self.upsert_project(project)

    def _mark_steward_pending(
        self,
        resource: ResourceManifest,
        action_type: str,
        reason: str,
        before: dict[str, Any],
        raw_decision: dict[str, Any] | None,
        errors: list[str] | None = None,
    ) -> None:
        resource.source.metadata["central_steward_status"] = "pending"
        resource.source.metadata["central_steward_source"] = "central_steward_llm_required"
        resource.source.metadata["central_view_route"] = "steward_pending"
        resource.source.metadata["central_view_reason"] = reason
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


def resource_path(directory: Path, resource_id: str) -> Path:
    return directory / f"{safe_name(resource_id, 'resource')}.json"


def project_path(directory: Path, project_id: str) -> Path:
    return directory / f"{safe_name(project_id, 'project')}.json"


def write_index_group(store: JsonStore, directory: Path, grouped: dict[str, list[ResourceManifest]]) -> None:
    for key, resources in grouped.items():
        store.write_json(
            directory / f"{safe_name(key, 'index')}.json",
            {
                "index_key": key,
                "generated_at": now_iso(),
                "resources": [catalog_entry(item) for item in resources],
            },
        )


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


def project_entry(project: ProjectRecord) -> dict[str, Any]:
    return {
        "project_id": project.project_id,
        "display_name": project.display_name,
        "aliases": project.aliases,
        "workspace_ids": project.workspace_ids,
        "repo_fingerprints": project.repo_fingerprints,
        "visibility": project.visibility,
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
    errors.extend(validate_json_schema_like(raw, CENTRAL_STEWARD_DECISION_SCHEMA))
    schema_version = clean_string(raw.get("schema_version")) or CENTRAL_STEWARD_SCHEMA_VERSION
    summary = clean_string(raw.get("summary"))
    reason = clean_string(raw.get("reason"))
    recommend_reason = clean_string(raw.get("recommend_reason"))
    view_route = clean_string(raw.get("view_route")).lower()
    confidence = raw.get("confidence")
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
        "tags": normalized_string_list(raw.get("tags"), limit=10, max_length=48),
        "intents": normalized_string_list(raw.get("intents"), limit=10, max_length=64),
        "examples": normalized_string_list(raw.get("examples"), limit=5, max_length=120),
        "view_route": view_route,
        "reason": reason,
        "recommend_reason": recommend_reason,
        "applicability": normalized_string_list(raw.get("applicability"), limit=8, max_length=100),
        "anti_applicability": normalized_string_list(raw.get("anti_applicability"), limit=8, max_length=100),
        "risk_flags": normalized_string_list(raw.get("risk_flags"), limit=10, max_length=64),
        "confidence": confidence_value,
        "maintenance_actions": maintenance_actions_from_llm(raw.get("maintenance_actions")),
        "duplicate_hint": duplicate_hint_from_llm(raw.get("duplicate_hint")),
    }, errors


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
        "cursor_rule": "项目或工具规则；有 workspace/repo 时进入 projects，否则进入 users。",
        "codex_skill": "可复用技能；跨项目适用时进入 capabilities，项目专用时进入 projects。",
        "cursor_skill": "可复用技能；跨项目适用时进入 capabilities，项目专用时进入 projects。",
        "workflow": "流程方法；跨项目通用时进入 capabilities，个人流程或证据不足时进入 users。",
        "context_note": "备注或补充；默认 users，只有明确项目身份和项目价值时进入 projects。",
        "artifact": "用户产出文档；默认 users 或 projects，不应因质量高自动进入 capabilities。",
        "methodology": "个人方法论；默认 users，经过明确跨项目抽象时才进入 capabilities。",
    }


def view_route_guidelines() -> dict[str, str]:
    return {
        "projects": "资源服务某个项目维度，并且 manifest 提供 workspace_id、repo_fingerprint、matched_project 或清晰项目证据。",
        "users": "资源主要归属于个人、归属不清、风险较高、证据不足或只是个人 artifact。",
        "capabilities": "资源是跨项目可复用能力，能独立帮助其他 Agent 完成 workflow、skill、checklist 或 prompt 类任务。",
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
    if project is None or project.visibility != "public":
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


def merge_project_visibility(left: str, right: str) -> str:
    if "public" in {left, right}:
        return "public"
    return right or left or "private"


def sort_projects_for_matching(projects: list[ProjectRecord]) -> list[ProjectRecord]:
    return sorted(projects, key=lambda item: (item.visibility != "public", item.updated_at), reverse=False)


def project_for_repo_from_projects(repo_fingerprint: str, projects: list[ProjectRecord]) -> ProjectRecord | None:
    if not repo_fingerprint:
        return None
    for project in sort_projects_for_matching(projects):
        if repo_fingerprint in project.repo_fingerprints:
            return project
    return None


def project_for_resource_from_projects(resource: ResourceManifest, projects: list[ProjectRecord]) -> ProjectRecord | None:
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


def project_from_dict(data: dict[str, Any]) -> ProjectRecord:
    allowed = {field.name for field in fields(ProjectRecord)}
    copied = {key: value for key, value in data.items() if key in allowed}
    copied["maintainers"] = [maintainer_from_dict(item) for item in copied.get("maintainers", [])]
    return ProjectRecord(**copied)


def maintainer_from_dict(data: dict[str, Any]) -> ProjectMaintainer:
    allowed = {field.name for field in fields(ProjectMaintainer)}
    return ProjectMaintainer(**{key: value for key, value in data.items() if key in allowed})


def maintenance_job_from_dict(data: dict[str, Any]) -> MaintenanceJob:
    allowed = {field.name for field in fields(MaintenanceJob)}
    return MaintenanceJob(**{key: value for key, value in data.items() if key in allowed})
