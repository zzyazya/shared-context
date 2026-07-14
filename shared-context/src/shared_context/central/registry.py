from __future__ import annotations

import json
import os
import re
import shutil
import time
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    GeneratedContentRevision,
    Identity,
    MaintenanceJob,
    ProjectMaintainer,
    ProjectRecord,
    ResourceQuality,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from ..contracts.generated_storage import (
    list_bounded_generated_revisions,
    persist_bounded_generated_revision,
    read_bounded_generated_revision,
)
from .steward_llm import (
    CentralStewardLLMError,
    central_design_proposal_json,
    central_design_search_json,
    central_search_rerank_json,
    central_steward_json,
)
from ..contracts.policy import can_discover, can_read
from ..contracts.risk import blocks_full_read_for_risks, central_risk_flags, requires_confirmation_for_risks, risk_score_penalty, string_list
from ..contracts.serde import manifest_from_dict
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, safe_name, sha256_text, stable_id, to_plain

CENTRAL_STEWARD_MIN_APPLY_CONFIDENCE = 0.45
CENTRAL_STEWARD_SCHEMA_VERSION = "central_steward.v2"
CENTRAL_STEWARD_MAX_RELATED_RESOURCES = 12
CENTRAL_STEWARD_BATCH_SIZE = 3
CENTRAL_STEWARD_MAX_LIST_ITEMS = 12
CENTRAL_STEWARD_RETRY_JOB_TYPE = "central_steward_retry_classification"
CENTRAL_STEWARD_RISK_REVIEW_JOB_TYPE = "central_steward_risk_review"
CENTRAL_STEWARD_MERGE_PROPOSAL_JOB_TYPE = "central_steward_merge_proposal"
CENTRAL_STEWARD_OFFICIAL_CANDIDATE_JOB_TYPE = "central_steward_official_resource_candidate"
CENTRAL_ASSET_IDENTITY_CONFLICT_JOB_TYPE = "central_asset_identity_conflict"
CENTRAL_ASSET_IDENTITY_SCHEMA_VERSION = "central_asset_identity.v1"
CENTRAL_DESIGN_PROPOSAL_JOB_TYPE = "central_design_change_proposal"
CENTRAL_DESIGN_PROPOSAL_SCHEMA_VERSION = "design_change_proposal.v1"
CENTRAL_DESIGN_PROPOSAL_RECEIPT_LIMIT = 5000
CENTRAL_SEARCH_SCHEMA_VERSION = "central_search.v4"
CENTRAL_SEARCH_RERANK_CANDIDATE_LIMIT = 30
CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT = 240
CENTRAL_SEARCH_LEXICAL_SHARDS = 16
DESIGN_SEARCH_QUESTION_TYPES = frozenset({"current_solution", "design_rationale", "module_change_reason"})


def sync_steward_on_publish() -> bool:
    value = os.environ.get("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "").strip().lower()
    return value in {"1", "true", "yes", "on", "enabled"}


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
        self._search_docs_cache: dict[str, dict[str, Any]] = {}
        self._search_docs_cache_generation = ""
        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        self.paths.ensure()
        if not self.paths.owner_endpoints.exists():
            self.store.write_json(self.paths.owner_endpoints, {"endpoints": {}})
        version = self.paths.team_search_index / "version.json"
        if not version.exists():
            self.store.write_json(version, {"schema_version": CENTRAL_SEARCH_SCHEMA_VERSION, "generated_at": now_iso(), "resource_count": 0})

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

    def upsert_resource(self, resource: ResourceManifest, actor: Identity) -> dict[str, Any]:
        with self.store.lock():
            self.upsert_user(actor)
            decision = self._prepare_resource_publish(resource, actor)
            saved = decision["resource"]
            if decision["requires_steward"]:
                if sync_steward_on_publish():
                    self._apply_resource_steward_effects(saved)
                else:
                    self._mark_steward_pending(
                        saved,
                        action_type="llm_deferred_to_maintenance",
                        reason=(
                            "Central Steward LLM 治理已转入中央维护队列；发布接口只做工程去重、"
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

    def upsert_generated_resource(
        self,
        resource: ResourceManifest,
        revision: GeneratedContentRevision,
        actor: Identity,
    ) -> dict[str, Any]:
        validate_generated_resource_request(resource, revision, actor)
        actual_hash = sha256_text(revision.content)
        if revision.content_hash != actual_hash or resource.source.last_known_hash != actual_hash:
            raise ValueError("generated_content_hash_mismatch")
        root = generated_resource_root(self.paths.team_generated_resources, resource.resource_id)

        with self.store.lock():
            existing_manifest = self.find_resource(resource.resource_id)
            persisted = persist_bounded_generated_revision(self.store, root, revision)
            publish_action = {
                "noop": "noop",
                "repaired": "generated_revision_repaired",
            }.get(str(persisted.get("status", "")), "generated_revision_upsert")
            if existing_manifest is not None:
                resource.created_at = existing_manifest.created_at
            resource.updated_at = now_iso()
            resource.source.metadata.update(
                {
                    "revision": revision.revision,
                    "parent_revision": revision.parent_revision,
                    "base_content_hash": revision.base_content_hash,
                    "latest_content_ref": generated_content_ref(resource.resource_id, "latest.md"),
                    "persistence_status": "centrally_persisted",
                    "central_publish_action": "generated_revision_upsert",
                }
            )
            if sync_steward_on_publish():
                self._apply_resource_steward_effects(resource)
            else:
                self._mark_steward_pending(
                    resource,
                    action_type="llm_deferred_to_maintenance",
                    reason="生成内容 revision 已持久化；中央语义治理进入维护队列。",
                    before=resource_state(existing_manifest) if existing_manifest else {},
                    raw_decision=None,
                )
            self.store.write_json(resource_path(self.paths.team_resources, resource.resource_id), resource)
            self._sync_capability_record(resource)
            self._write_authorized_summary_snapshot(resource)
            self.rebuild_indexes()
        return generated_publish_result(resource, revision, publish_action)

    def submit_design_change_proposal(
        self,
        resource: ResourceManifest,
        revision: GeneratedContentRevision,
        actor: Identity,
    ) -> dict[str, Any]:
        validate_generated_resource_request(resource, revision, actor)
        metadata = resource.source.metadata
        if metadata.get("submission_mode") != "design_change_proposal":
            raise ValueError("design_change_proposal_mode_required")
        if metadata.get("proposal_schema_version") != CENTRAL_DESIGN_PROPOSAL_SCHEMA_VERSION:
            raise ValueError("design_change_proposal_schema_invalid")
        if metadata.get("standalone_value") != "high" or metadata.get("object_level") not in {
            "product",
            "capability",
            "system",
            "framework",
            "cross_cutting_contract",
            "visual_system",
        }:
            raise ValueError("design_change_proposal_not_standalone")
        actual_hash = sha256_text(revision.content)
        if revision.content_hash != actual_hash or resource.source.last_known_hash != actual_hash:
            raise ValueError("generated_content_hash_mismatch")
        proposal_id = str(metadata.get("proposal_id") or stable_id(
            "design_proposal",
            f"{actor.user_id}:{resource.resource_id}:{revision.revision}:{revision.content_hash}",
        ))
        path = self.paths.team_design_proposals / f"{safe_name(proposal_id, 'proposal')}.json"
        receipt = self._design_proposal_receipt(proposal_id)
        if receipt:
            if receipt.get("content_hash") != revision.content_hash:
                raise ValueError("design_change_proposal_receipt_conflict")
            return {
                "status": "ok",
                "resource_id": resource.resource_id,
                "proposal_id": proposal_id,
                "publish_action": "proposal_noop",
                "persistence_status": "proposal_submitted",
                "canonical_resource_id": receipt.get("canonical_resource_id", ""),
            }
        existing = self.store.read_json(path, {})
        if existing and existing.get("content_hash") == revision.content_hash and existing.get("status") in {
            "queued",
            "running",
            "completed",
            "member_only",
            "reject",
            "rejected",
            "noop",
            "conflict",
        }:
            return {
                "status": "ok",
                "resource_id": resource.resource_id,
                "proposal_id": proposal_id,
                "publish_action": "proposal_noop",
                "persistence_status": "proposal_submitted",
                "canonical_resource_id": existing.get("canonical_resource_id", ""),
            }
        proposal = {
            "schema_version": CENTRAL_DESIGN_PROPOSAL_SCHEMA_VERSION,
            "proposal_id": proposal_id,
            "status": "queued",
            "actor": {"user_id": actor.user_id, "display_name": actor.display_name, "team_id": actor.team_id},
            "resource": proposal_manifest_payload(resource),
            "content": revision.content,
            "content_hash": revision.content_hash,
            "local_revision": revision.revision,
            "source_hashes": revision.source_hashes,
            "artifact_refs": revision.artifact_refs,
            "coverage": revision.coverage,
            "created_at": existing.get("created_at") or now_iso(),
            "updated_at": now_iso(),
            "raw_transcript_included": False,
            "project_file_content_included": False,
        }
        job = MaintenanceJob(
            job_id=stable_id("job", f"{CENTRAL_DESIGN_PROPOSAL_JOB_TYPE}:{proposal_id}"),
            job_type=CENTRAL_DESIGN_PROPOSAL_JOB_TYPE,
            reason="本地 Design Change Proposal 等待中央按上层对象归并为 canonical revision。",
            payload={
                "proposal_id": proposal_id,
                "resource_id": resource.resource_id,
                "priority": "normal",
                "source": "design_change_proposal",
            },
            created_by=actor.user_id,
        )
        with self.store.lock():
            self.store.write_json(path, proposal)
            self._write_maintenance_job(job)
        return {
            "status": "ok",
            "resource_id": resource.resource_id,
            "proposal_id": proposal_id,
            "publish_action": "proposal_queued",
            "persistence_status": "proposal_submitted",
            "canonical_resource_id": "",
        }

    def _design_proposal_receipt(self, proposal_id: str) -> dict[str, Any]:
        data = self.store.read_json(self.paths.team_design_proposals / "receipts.json", {"receipts": {}})
        receipt = dict(data.get("receipts", {}).get(proposal_id, {}))
        return receipt

    def _finalize_design_proposal(self, path: Path, proposal: dict[str, Any]) -> None:
        receipts_path = self.paths.team_design_proposals / "receipts.json"
        data = self.store.read_json(receipts_path, {"receipts": {}})
        receipts = dict(data.get("receipts", {}))
        proposal_id = str(proposal.get("proposal_id", ""))
        receipts[proposal_id] = {
            "proposal_id": proposal_id,
            "content_hash": str(proposal.get("content_hash", "")),
            "status": str(proposal.get("status", "")),
            "decision": str(dict(proposal.get("central_decision", {})).get("decision", proposal.get("status", ""))),
            "canonical_resource_id": str(proposal.get("canonical_resource_id", "")),
            "canonical_revision": int(proposal.get("canonical_revision", 0) or 0),
            "canonical_content_hash": str(proposal.get("canonical_content_hash", "")),
            "updated_at": str(proposal.get("updated_at", now_iso())),
        }
        ordered = sorted(
            receipts.values(),
            key=lambda item: (str(item.get("updated_at", "")), str(item.get("proposal_id", ""))),
            reverse=True,
        )[:CENTRAL_DESIGN_PROPOSAL_RECEIPT_LIMIT]
        self.store.write_json(
            receipts_path,
            {
                "schema_version": "design_proposal_receipts.v1",
                "receipt_limit": CENTRAL_DESIGN_PROPOSAL_RECEIPT_LIMIT,
                "receipts": {str(item["proposal_id"]): item for item in ordered},
                "updated_at": now_iso(),
                "terminal_proposal_content_stored": False,
            },
        )
        try:
            path.unlink()
        except FileNotFoundError:
            pass

    def read_generated_revision(self, resource_id: str, revision: int = 0) -> GeneratedContentRevision | None:
        root = generated_resource_root(self.paths.team_generated_resources, resource_id)
        return read_bounded_generated_revision(self.store, root, revision)

    def list_generated_revisions(self, resource_id: str) -> list[dict[str, Any]]:
        root = generated_resource_root(self.paths.team_generated_resources, resource_id)
        return list_bounded_generated_revisions(self.store, root)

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
        if project and project.visibility == "public" and resource.source.metadata.get("matched_project_visibility") != "public":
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
            self._dedupe_retry_maintenance_jobs()
            jobs = [
                job
                for job in self.list_maintenance_jobs()
                if job.status in {"queued", "retryable"}
            ]
            jobs.sort(key=maintenance_job_sort_key)
            jobs = jobs[:max_items]
            for job in jobs:
                job.status = "running"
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
                if len(batch_jobs) > 1:
                    processed.extend(self._process_steward_retry_job_batch(batch_jobs))
                    index += len(batch_jobs)
                    continue
                result = self._process_maintenance_job(job)
            except Exception as exc:
                for failed_job in batch_jobs:
                    failed_job.status = "retryable"
                    failed_job.payload = {
                        **failed_job.payload,
                        "maintenance_error": f"{type(exc).__name__}:{exc}",
                        "executed_at": now_iso(),
                        "retryable": True,
                    }
                    failed_job.updated_at = now_iso()
                    self._write_maintenance_job(failed_job)
                    processed.append(
                        {
                            "job_id": failed_job.job_id,
                            "job_type": failed_job.job_type,
                            "resource_id": str(failed_job.payload.get("resource_id") or ""),
                            "status": failed_job.status,
                            "reason": "maintenance_exception",
                        }
                    )
                index += len(batch_jobs)
                continue
            processed.append(result)
            index += 1
        with self.store.lock():
            self.rebuild_indexes()
        remaining_queued = len([job for job in self.list_maintenance_jobs() if job.status in {"queued", "retryable"}])
        return {
            "status": "ok",
            "processed": processed,
            "limit": max_items,
            "remaining_queued": remaining_queued,
        }

    def run_design_proposal_jobs(self, limit: int = 3) -> dict[str, Any]:
        """Run only canonical design proposal jobs from the broker background worker."""

        max_items = max(0, min(20, int(limit)))
        with self.store.lock():
            jobs = [
                job
                for job in self.list_maintenance_jobs()
                if job.job_type == CENTRAL_DESIGN_PROPOSAL_JOB_TYPE and job.status in {"queued", "retryable"}
            ]
            jobs.sort(key=maintenance_job_sort_key)
            jobs = jobs[:max_items]
            for job in jobs:
                job.status = "running"
                job.payload = {**job.payload, "maintenance_started_at": now_iso()}
                job.updated_at = now_iso()
                self._write_maintenance_job(job)
        processed: list[dict[str, Any]] = []
        for job in jobs:
            try:
                processed.append(self._process_maintenance_job(job))
            except Exception as exc:
                job.status = "retryable"
                job.payload = {
                    **job.payload,
                    "maintenance_error": f"{type(exc).__name__}:{exc}",
                    "executed_at": now_iso(),
                    "retryable": True,
                }
                job.updated_at = now_iso()
                self._write_maintenance_job(job)
                processed.append(
                    {
                        "job_id": job.job_id,
                        "job_type": job.job_type,
                        "resource_id": str(job.payload.get("resource_id") or ""),
                        "status": "retryable",
                        "reason": "maintenance_exception",
                    }
                )
        remaining = len(
            [
                job
                for job in self.list_maintenance_jobs()
                if job.job_type == CENTRAL_DESIGN_PROPOSAL_JOB_TYPE and job.status in {"queued", "retryable"}
            ]
        )
        return {"status": "ok", "processed": processed, "limit": max_items, "remaining_queued": remaining}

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

    def _process_steward_retry_job_batch(self, jobs: list[MaintenanceJob]) -> list[dict[str, Any]]:
        processed: list[dict[str, Any]] = []
        pending_items: list[tuple[MaintenanceJob, ResourceManifest, dict[str, Any], ProjectRecord | None]] = []
        for job in jobs:
            resource_id = str(job.payload.get("resource_id") or "")
            resource = self.find_resource(resource_id) if resource_id else None
            result = {
                "job_id": job.job_id,
                "job_type": job.job_type,
                "resource_id": resource_id,
                "batch": True,
            }
            if resource is None:
                job.status = "failed"
                job.payload = {**job.payload, "result": "resource_not_found", "executed_at": now_iso()}
                job.updated_at = now_iso()
                self._write_maintenance_job(job)
                processed.append({**result, "status": job.status, "reason": "resource_not_found"})
                continue
            before_status = resource.source.metadata.get("central_steward_status", "")
            if before_status != "pending":
                after_status = before_status
                job.status = "completed" if after_status == "classified" else "retryable"
                job.payload = {
                    **job.payload,
                    "before_status": before_status,
                    "after_status": after_status,
                    "executed_at": now_iso(),
                    "batch_result": "skipped_non_pending",
                }
                job.updated_at = now_iso()
                self._write_maintenance_job(job)
                processed.append({**result, "status": job.status, "before_status": before_status, "after_status": after_status})
                continue
            pending_items.append((job, resource, resource_state(resource), self.find_project_for_resource(resource)))

        decisions_by_id: dict[str, dict[str, Any]] = {}
        batch_errors: list[str] = []
        unavailable_reason = ""
        if pending_items:
            try:
                raw_batch = central_steward_json("classify_resources_batch", self._steward_batch_payload(pending_items))
                expected_ids = {resource.resource_id for _, resource, _, _ in pending_items}
                decisions_by_id, batch_errors = batch_decisions_by_resource_id(raw_batch, expected_ids)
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

        for job, resource, before, project in pending_items:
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
                        errors=[*batch_errors, f"missing_decision:{resource.resource_id}"],
                    )
                else:
                    self._apply_raw_resource_steward_decision(resource, raw_decision, before, project)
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
                "batch_size": len(pending_items),
                "batch_errors": batch_errors,
            }
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            processed.append(
                {
                    "job_id": job.job_id,
                    "job_type": job.job_type,
                    "resource_id": resource.resource_id,
                    "status": job.status,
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
        if job.job_type == CENTRAL_DESIGN_PROPOSAL_JOB_TYPE:
            return self._process_design_change_proposal(job, result)

        resource = self.find_resource(resource_id) if resource_id else None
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

    def _process_design_change_proposal(self, job: MaintenanceJob, result: dict[str, Any]) -> dict[str, Any]:
        proposal_id = str(job.payload.get("proposal_id") or "")
        path = self.paths.team_design_proposals / f"{safe_name(proposal_id, 'proposal')}.json"
        proposal = self.store.read_json(path, {})
        if not proposal:
            receipt = self._design_proposal_receipt(proposal_id)
            if receipt:
                job.status = "completed"
                job.payload = {
                    **job.payload,
                    "result": "proposal_already_terminal",
                    "canonical_resource_id": receipt.get("canonical_resource_id", ""),
                    "executed_at": now_iso(),
                }
                job.updated_at = now_iso()
                self._write_maintenance_job(job)
                return {
                    **result,
                    "proposal_id": proposal_id,
                    "canonical_resource_id": receipt.get("canonical_resource_id", ""),
                    "status": "completed",
                    "decision": receipt.get("decision", receipt.get("status", "")),
                    "idempotent": True,
                }
            job.status = "failed"
            job.payload = {**job.payload, "result": "proposal_not_found", "executed_at": now_iso()}
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {**result, "status": job.status, "reason": "proposal_not_found", "proposal_id": proposal_id}
        if proposal.get("status") in {"completed", "member_only", "reject", "rejected", "noop", "conflict"}:
            job.status = "proposed" if proposal.get("status") == "conflict" else "completed"
            job.payload = {
                **job.payload,
                "result": "proposal_already_terminal",
                "canonical_resource_id": proposal.get("canonical_resource_id", ""),
                "executed_at": now_iso(),
            }
            job.updated_at = now_iso()
            self._write_maintenance_job(job)
            return {
                **result,
                "proposal_id": proposal_id,
                "canonical_resource_id": proposal.get("canonical_resource_id", ""),
                "status": job.status,
                "decision": proposal.get("status", ""),
                "idempotent": True,
            }
        resource_payload = dict(proposal.get("resource", {}))
        metadata = dict(resource_payload.get("source_metadata", {}))
        actor_data = dict(proposal.get("actor", {}))
        actor = Identity(
            user_id=str(actor_data.get("user_id", "")),
            display_name=str(actor_data.get("display_name", "")),
            team_id=str(actor_data.get("team_id", "")),
            local_device_id="central-design-governance",
        )
        canonical_id = stable_canonical_design_resource_id(
            owner_user_id=actor.user_id,
            governed_scope_type=str(metadata.get("governed_scope_type", "")),
            governed_scope_id=str(metadata.get("governed_scope_id", "")),
            design_domain=str(metadata.get("design_domain", "")),
            object_key=str(metadata.get("design_object_key", "")),
            shared=bool(resource_payload.get("workspace_shared")),
        )
        current = self.find_resource(canonical_id)
        current_revision = self.read_generated_revision(canonical_id) if current else None
        related_canonicals = self._related_canonical_design_resources(
            metadata,
            owner_user_id=actor.user_id,
            shared=bool(resource_payload.get("workspace_shared")),
            exclude_resource_id=canonical_id,
        )
        allowed_members = normalized_artifact_members(metadata.get("artifact_members", []))
        payload = {
            "proposal": {
                "proposal_id": proposal_id,
                "owner_user_id": actor.user_id,
                "governed_scope_type": metadata.get("governed_scope_type", ""),
                "governed_scope_id": metadata.get("governed_scope_id", ""),
                "design_domain": metadata.get("design_domain", ""),
                "object_kind": metadata.get("object_kind", ""),
                "object_level": metadata.get("object_level", ""),
                "standalone_value": metadata.get("standalone_value", ""),
                "object_key": metadata.get("design_object_key", ""),
                "canonical_name": metadata.get("canonical_name", resource_payload.get("title", "")),
                "aliases": metadata.get("object_aliases", []),
                "summary": resource_payload.get("summary", ""),
                "content": proposal.get("content", ""),
                "source_workspace_ids": metadata.get("source_workspace_ids", []),
                "source_hashes": proposal.get("source_hashes", []),
                "coverage": proposal.get("coverage", {}),
            },
            "current_canonical": canonical_design_payload(current, current_revision),
            "related_canonical_candidates": [
                compact_related_canonical_payload(
                    canonical_design_payload(item, self.read_generated_revision(item.resource_id))
                )
                for item in related_canonicals
            ],
            "allowed_artifact_members": allowed_members,
            "raw_transcript_available": False,
            "project_file_content_available": False,
        }
        decision = validate_canonical_design_decision(
            central_design_proposal_json(payload),
            proposal=payload["proposal"],
            current=current,
            related_canonicals=related_canonicals,
            allowed_members=allowed_members,
        )
        if decision.get("matched_canonical_resource_id"):
            canonical_id = str(decision["matched_canonical_resource_id"])
            current = self.find_resource(canonical_id)
            current_revision = self.read_generated_revision(canonical_id) if current else None
        proposal["updated_at"] = now_iso()
        proposal["canonical_resource_id"] = canonical_id if current or decision["decision"] in {"create", "merge"} else ""
        proposal["central_decision"] = {
            key: value
            for key, value in decision.items()
            if key not in {"summary", "evolution_text"}
        }
        if decision["decision"] in {"reject", "member_only", "noop", "conflict"}:
            proposal["status"] = decision["decision"]
            if decision["decision"] == "member_only" and current is not None:
                current.source.metadata["artifact_members"] = merge_artifact_members(
                    current.source.metadata.get("artifact_members", []),
                    decision.get("artifact_members", []),
                )
                current.updated_at = now_iso()
                self.store.write_json(resource_path(self.paths.team_resources, current.resource_id), current)
            job.status = "proposed" if decision["decision"] == "conflict" else "completed"
            job.payload = {
                **job.payload,
                "result": decision["decision"],
                "reason": decision.get("reason", ""),
                "canonical_resource_id": proposal.get("canonical_resource_id", ""),
                "executed_at": now_iso(),
            }
            job.updated_at = now_iso()
            with self.store.lock():
                if decision["decision"] == "conflict":
                    self.store.write_json(path, proposal)
                else:
                    self._finalize_design_proposal(path, proposal)
                self._write_maintenance_job(job)
                if decision["decision"] == "member_only":
                    self.rebuild_indexes()
            return {
                **result,
                "proposal_id": proposal_id,
                "canonical_resource_id": proposal.get("canonical_resource_id", ""),
                "status": job.status,
                "decision": decision["decision"],
            }

        canonical = build_canonical_design_resource(
            proposal_resource=resource_payload,
            current=current,
            actor=actor,
            canonical_id=canonical_id,
            decision=decision,
        )
        content = render_canonical_design_content(
            decision["canonical_name"],
            decision["summary"],
            decision["evolution_text"],
        )
        content_hash = sha256_text(content)
        canonical.source.last_known_hash = content_hash
        canonical.source.metadata.update(
            {
                "canonical_state": True,
                "submission_mode": "central_canonical_revision",
                "last_proposal_id": proposal_id,
                "artifact_members": merge_artifact_members(
                    current.source.metadata.get("artifact_members", []) if current else [],
                    decision.get("artifact_members", []),
                ),
            }
        )
        if current_revision is not None and content_hash == current_revision.content_hash:
            canonical.source.metadata.update(
                {
                    "revision": current_revision.revision,
                    "parent_revision": current_revision.parent_revision,
                    "base_content_hash": current_revision.base_content_hash,
                    "latest_content_ref": generated_content_ref(canonical_id, "latest.md"),
                    "persistence_status": "centrally_persisted",
                    "central_publish_action": "noop",
                }
            )
            proposal["status"] = "noop"
            proposal["central_decision"]["decision"] = "noop"
            proposal["canonical_resource_id"] = canonical_id
            proposal["canonical_revision"] = current_revision.revision
            proposal["canonical_content_hash"] = current_revision.content_hash
            job.status = "completed"
            job.payload = {
                **job.payload,
                "result": "noop",
                "canonical_resource_id": canonical_id,
                "canonical_revision": current_revision.revision,
                "executed_at": now_iso(),
            }
            job.updated_at = now_iso()
            with self.store.lock():
                self.store.write_json(resource_path(self.paths.team_resources, canonical.resource_id), canonical)
                self._sync_capability_record(canonical)
                self._write_authorized_summary_snapshot(canonical)
                self.rebuild_indexes()
                self._finalize_design_proposal(path, proposal)
                self._write_maintenance_job(job)
            return {
                **result,
                "proposal_id": proposal_id,
                "canonical_resource_id": canonical_id,
                "canonical_revision": current_revision.revision,
                "status": "completed",
                "decision": "noop",
                "publish_action": "noop",
            }
        revision = GeneratedContentRevision(
            resource_id=canonical_id,
            revision=(current_revision.revision + 1) if current_revision else 1,
            parent_revision=current_revision.revision if current_revision else 0,
            base_content_hash=current_revision.content_hash if current_revision else "",
            content=content,
            content_hash=content_hash,
            governance_run_id=stable_id("governance", f"canonical:{proposal_id}:{content_hash}"),
            source_hashes=list(proposal.get("source_hashes", [])),
            artifact_refs=[item["relative_path"] for item in decision.get("artifact_members", [])],
            coverage={**dict(proposal.get("coverage", {})), "proposal_id": proposal_id, "central_canonicalized": True},
        )
        internal_actor = Identity(user_id=canonical.owner_user_id, local_device_id="central-design-governance")
        publish_result = self.upsert_generated_resource(canonical, revision, internal_actor)
        proposal["status"] = "completed"
        proposal["canonical_resource_id"] = canonical_id
        proposal["canonical_revision"] = revision.revision
        proposal["canonical_content_hash"] = content_hash
        job.status = "completed"
        job.payload = {
            **job.payload,
            "result": decision["decision"],
            "canonical_resource_id": canonical_id,
            "canonical_revision": revision.revision,
            "executed_at": now_iso(),
        }
        job.updated_at = now_iso()
        with self.store.lock():
            self._finalize_design_proposal(path, proposal)
            self._write_maintenance_job(job)
        return {
            **result,
            "proposal_id": proposal_id,
            "canonical_resource_id": canonical_id,
            "canonical_revision": revision.revision,
            "status": "completed",
            "decision": decision["decision"],
            "publish_action": publish_result.get("publish_action", ""),
        }

    def _related_canonical_design_resources(
        self,
        proposal_metadata: dict[str, Any],
        *,
        owner_user_id: str,
        shared: bool,
        exclude_resource_id: str = "",
    ) -> list[ResourceManifest]:
        scope_type = str(proposal_metadata.get("governed_scope_type", ""))
        scope_id = str(proposal_metadata.get("governed_scope_id", ""))
        domain = str(proposal_metadata.get("design_domain", ""))
        proposal_uses_shared_scope = bool(shared and scope_type == "project")
        proposal_terms = search_terms(
            " ".join(
                [
                    str(proposal_metadata.get("canonical_name", "")),
                    " ".join(string_list(proposal_metadata.get("object_aliases"))),
                    " ".join(string_list(proposal_metadata.get("module_terms"))),
                    str(proposal_metadata.get("design_object_key", "")),
                ]
            )
        )
        scored: list[tuple[int, ResourceManifest]] = []
        for resource in self.list_resources(include_revoked=False):
            metadata = resource.source.metadata
            candidate_principals = set(resource.access.discover + resource.access.read)
            candidate_uses_shared_scope = bool(
                scope_type == "project"
                and resource.workspace_id
                and f"workspace:{resource.workspace_id}" in candidate_principals
            )
            if (
                resource.resource_id == exclude_resource_id
                or resource.resource_type != "design_evolution"
                or metadata.get("canonical_state") is not True
                or metadata.get("governed_scope_type") != scope_type
                or metadata.get("governed_scope_id") != scope_id
                or metadata.get("design_domain") != domain
                or candidate_uses_shared_scope != proposal_uses_shared_scope
                or (not proposal_uses_shared_scope and resource.owner_user_id != owner_user_id)
            ):
                continue
            candidate_terms = search_terms(
                " ".join(
                    [
                        resource.title,
                        str(metadata.get("canonical_name", "")),
                        " ".join(string_list(metadata.get("object_aliases"))),
                        " ".join(string_list(metadata.get("module_terms"))),
                        str(metadata.get("design_object_key", "")),
                        " ".join(string_list(metadata.get("proposal_object_keys"))),
                    ]
                )
            )
            overlap = len(proposal_terms.intersection(candidate_terms))
            if overlap:
                scored.append((overlap, resource))
        scored.sort(key=lambda item: (item[0], item[1].updated_at), reverse=True)
        return [item[1] for item in scored[:8]]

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
            self.paths.team_search_docs,
            self.paths.team_index_by_project,
            self.paths.team_index_by_user,
            self.paths.team_index_by_tag,
            self.paths.team_index_by_intent,
            self.paths.team_index_by_type,
            self.paths.team_search_by_question_type,
            self.paths.team_search_by_design_object,
            self.paths.team_search_by_artifact_member,
            self.paths.team_search_terms,
            self.paths.team_search_entities,
        ]:
            clear_index_files(directory)
        remove_index_tree(self.paths.team_search_index / "by_entity")
        remove_index_tree(self.paths.team_search_index / "by_term")

        docs: list[dict[str, Any]] = []
        by_project: dict[str, list[dict[str, Any]]] = {}
        by_user: dict[str, list[dict[str, Any]]] = {}
        by_tag: dict[str, list[dict[str, Any]]] = {}
        by_intent: dict[str, list[dict[str, Any]]] = {}
        by_type: dict[str, list[dict[str, Any]]] = {}
        by_question_type: dict[str, list[dict[str, Any]]] = {}
        by_design_object: dict[str, list[dict[str, Any]]] = {}
        by_artifact_member: dict[str, list[dict[str, Any]]] = {}
        entity_index: dict[str, list[dict[str, Any]]] = {}
        term_index: dict[str, list[dict[str, Any]]] = {}

        for resource in resources:
            if (
                resource.resource_type == "design_evolution"
                and resource.source.metadata.get("binding_status") != "bound"
            ):
                continue
            project = project_for_resource_from_projects(resource, projects)
            project_id = project.project_id if project else ""
            project_id = project_id or official_resource_to_project_id.get(resource.resource_id, "")
            doc = search_doc(resource, projects, official_resource_to_project_id)
            docs.append(doc)
            by_user.setdefault(resource.owner_user_id, []).append(doc)
            if project_id:
                by_project.setdefault(project_id, []).append(doc)
            for project_id_item in doc.get("project_ids", []):
                if project_id_item and project_id_item != project_id:
                    by_project.setdefault(project_id_item, []).append(doc)
            for tag in doc["tags"]:
                by_tag.setdefault(tag, []).append(doc)
            for intent in doc["intents"]:
                by_intent.setdefault(intent, []).append(doc)
            by_type.setdefault(doc["resource_type"], []).append(doc)
            for question_type in doc["question_types"]:
                by_question_type.setdefault(question_type, []).append(doc)
            for object_key in design_object_index_keys(doc):
                by_design_object.setdefault(object_key, []).append(doc)
            for member in doc.get("artifact_members", []):
                if not isinstance(member, dict):
                    continue
                member_values = [
                    member.get("relative_path", ""),
                    member.get("title", ""),
                    *member.get("module_terms", []),
                ]
                for member_term in search_terms(" ".join(str(value) for value in member_values if value)):
                    by_artifact_member.setdefault(member_term, []).append(doc)
            for entity in doc["entities"]:
                entity_index.setdefault(entity, []).append(doc)
            for term in doc["terms"]:
                term_index.setdefault(term, []).append(doc)

        write_search_docs(self.store, self.paths.team_search_docs, docs)
        write_thin_index_group(self.store, self.paths.team_index_by_project, by_project)
        write_thin_index_group(self.store, self.paths.team_index_by_user, by_user)
        write_thin_index_group(self.store, self.paths.team_index_by_tag, by_tag)
        write_thin_index_group(self.store, self.paths.team_index_by_intent, by_intent)
        write_thin_index_group(self.store, self.paths.team_index_by_type, by_type)
        write_thin_index_group(self.store, self.paths.team_search_by_question_type, by_question_type)
        design_object_shards = write_compact_inverted_index(
            self.store,
            self.paths.team_search_by_design_object,
            by_design_object,
            "design_objects",
        )
        artifact_member_shards = write_compact_inverted_index(
            self.store,
            self.paths.team_search_by_artifact_member,
            by_artifact_member,
            "artifact_members",
        )
        term_shards = write_compact_inverted_index(self.store, self.paths.team_search_terms, term_index, "terms")
        entity_shards = write_compact_inverted_index(self.store, self.paths.team_search_entities, entity_index, "entities")
        self.store.write_json(
            self.paths.team_search_lexical_stats,
            {
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "generated_at": now_iso(),
                "terms": {"key_count": len(term_index), "shards": term_shards},
                "entities": {"key_count": len(entity_index), "shards": entity_shards},
                "max_shards_per_index": CENTRAL_SEARCH_LEXICAL_SHARDS,
                "does_not_store_raw_text": True,
            },
        )
        catalog_version = self.catalog_version(resources)
        permission_version = self.permission_version(resources)
        generation_id = f"{catalog_version}-{permission_version}"
        self.store.write_json(
            self.paths.team_search_index / "version.json",
            {
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "generated_at": now_iso(),
                "resource_count": len(docs),
                "catalog_version": catalog_version,
                "permission_version": permission_version,
                "generation_id": generation_id,
                "shards": ["shard_00.jsonl"] if docs else [],
                "index_groups": [
                    "by_project",
                    "by_user",
                    "by_type",
                    "by_tag",
                    "by_intent",
                    "by_question_type",
                    "by_design_object",
                    "by_artifact_member",
                    "lexical_terms",
                    "lexical_entities",
                ],
                "design_object_shards": design_object_shards,
                "artifact_member_shards": artifact_member_shards,
            },
        )
        self._publish_search_generation(generation_id)
        self._search_docs_cache = {str(item["resource_id"]): item for item in docs}
        self._search_docs_cache_generation = generation_id
        self.rebuild_overview(resources)

    def _publish_search_generation(self, generation_id: str) -> None:
        safe_generation = safe_name(generation_id, "generation")
        generations = self.paths.team_search_generations
        final_root = generations / safe_generation
        staging_root = generations / f".building-{safe_generation}"
        if staging_root.exists():
            shutil.rmtree(staging_root)
        staging_root.mkdir(parents=True, exist_ok=True)
        for name in [
            "docs",
            "by_project",
            "by_user",
            "by_type",
            "by_tag",
            "by_intent",
            "by_question_type",
            "by_design_object",
            "by_artifact_member",
            "lexical",
        ]:
            source = self.paths.team_search_index / name
            if source.exists():
                shutil.copytree(source, staging_root / name)
        for name in ["version.json", "aliases.json", "stats.json"]:
            source = self.paths.team_search_index / name
            if source.is_file():
                shutil.copy2(source, staging_root / name)
        if final_root.exists():
            shutil.rmtree(staging_root)
        else:
            staging_root.replace(final_root)
        self.store.write_json(
            self.paths.team_search_current,
            {
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "generation_id": generation_id,
                "generation_dir": safe_generation,
                "activated_at": now_iso(),
                "build_complete": True,
            },
        )
        self._prune_search_generations(keep=3)

    def _prune_search_generations(self, keep: int = 3) -> None:
        current = self.store.read_json(self.paths.team_search_current, {})
        active = str(current.get("generation_dir", ""))
        candidates = sorted(
            [item for item in self.paths.team_search_generations.iterdir() if item.is_dir() and not item.name.startswith(".building-")],
            key=lambda item: item.stat().st_mtime_ns,
            reverse=True,
        )
        for path in candidates[max(1, keep):]:
            if path.name != active:
                shutil.rmtree(path)

    def _active_search_root(self) -> Path:
        current = self.store.read_json(self.paths.team_search_current, {})
        generation_dir = str(current.get("generation_dir", ""))
        if generation_dir and current.get("build_complete") is True:
            candidate = self.paths.team_search_generations / safe_name(generation_dir, "generation")
            if candidate.is_dir() and (candidate / "version.json").is_file():
                return candidate
        return self.paths.team_search_index

    def _search_docs_snapshot(self) -> dict[str, dict[str, Any]]:
        root = self._active_search_root()
        version = self.store.read_json(root / "version.json", {})
        generation_id = str(version.get("generation_id") or version.get("catalog_version") or root)
        if self._search_docs_cache_generation != generation_id:
            self._search_docs_cache = {
                str(item["resource_id"]): item
                for item in read_search_docs(root / "docs")
                if item.get("resource_id")
            }
            self._search_docs_cache_generation = generation_id
        return self._search_docs_cache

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

    def search_resources(
        self,
        identity: Identity,
        workspace: WorkspaceRecord | None = None,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        rerank: str = "auto",
    ) -> dict[str, Any]:
        projects = self.list_projects()
        docs = self._search_docs_snapshot()
        query_plan = build_search_query_plan(query, workspace, projects, self._user_aliases())
        candidate_ids, hit_counts = self._candidate_ids_for_query(query_plan, workspace, scope)
        if not candidate_ids and not query.strip():
            candidate_ids = set(project_default_candidate_ids_for_root(self._active_search_root(), query_plan))
            hit_counts["project_defaults"] = len(candidate_ids)
        candidate_ids, object_expansion_count = self._expand_design_object_candidates(candidate_ids, docs, query_plan, workspace)
        if object_expansion_count:
            hit_counts["design_object"] = object_expansion_count
        doc_scores: list[tuple[float, dict[str, Any]]] = []
        for resource_id in candidate_ids:
            doc = docs.get(resource_id)
            if doc is None or not compact_doc_discoverable(doc, identity, workspace):
                continue
            score = score_search_doc(doc, query_plan, workspace)
            if score <= 0 and query.strip():
                continue
            doc_scores.append((score, doc))
        doc_scores.sort(key=lambda item: (item[0], str(item[1].get("updated_at", ""))), reverse=True)
        scored: list[tuple[float, dict[str, Any], ResourceManifest]] = []
        hydrate_limit = min(
            CENTRAL_SEARCH_MANIFEST_HYDRATE_LIMIT,
            max(40, max(1, int(limit or 10)) * 12),
        )
        for score, doc in doc_scores[:hydrate_limit]:
            resource = self.find_resource(str(doc.get("resource_id", "")))
            if resource is None or resource.status == "revoked":
                continue
            if not can_discover(identity, resource, workspace):
                continue
            if not resource_matches_search_scope(resource, doc, scope, workspace):
                continue
            scored.append((score, doc, resource))
        scored.sort(key=lambda item: (item[0], item[2].updated_at), reverse=True)
        rerank_status: dict[str, Any] = {"status": "not_used", "reason": "not_needed"}
        design_query = bool(set(query_plan.get("question_types", [])).intersection(DESIGN_SEARCH_QUESTION_TYPES))
        if design_query:
            rerank_status = {"status": "skipped", "reason": "design_query_uses_specialized_judgment"}
        elif should_use_search_rerank(scored, rerank):
            reranked, rerank_status = rerank_search_results(query, query_plan, scored[:CENTRAL_SEARCH_RERANK_CANDIDATE_LIMIT])
            if reranked:
                order = {resource_id: index for index, resource_id in enumerate(reranked)}
                scored.sort(key=lambda item: (-(order.get(item[2].resource_id, len(order) + 1)), item[0], item[2].updated_at), reverse=True)
        design_judgment = self._design_search_judgment(query, query_plan, scored, rerank, identity, workspace)
        if design_judgment.get("status") == "used":
            design_order = {resource_id: index for index, resource_id in enumerate(design_judgment.get("resource_ids", []))}
            scored.sort(
                key=lambda item: (
                    -(design_order.get(item[2].resource_id, len(design_order) + 1)),
                    item[0],
                    item[2].updated_at,
                ),
                reverse=True,
            )
        candidates = [
            central_candidate_payload(resource, doc, score, identity, workspace, query_plan)
            for score, doc, resource in scored[: max(0, limit)]
        ]
        version = self.store.read_json(self._active_search_root() / "version.json", {})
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
            "manifest_hydrated_count": min(len(doc_scores), hydrate_limit),
            "candidate_first_hydration": True,
            "index_hit_counts": hit_counts,
            "rerank": rerank_status,
            "design_evolution_judgment": design_judgment,
        }

    def _expand_design_object_candidates(
        self,
        candidate_ids: set[str],
        docs: dict[str, dict[str, Any]],
        query_plan: dict[str, Any],
        workspace: WorkspaceRecord | None,
    ) -> tuple[set[str], int]:
        question_types = set(query_plan.get("question_types", []))
        if not question_types.intersection(DESIGN_SEARCH_QUESTION_TYPES) or not candidate_ids:
            return candidate_ids, 0
        preliminary = [
            (score_search_doc(doc, query_plan, workspace), doc)
            for resource_id in candidate_ids
            if (doc := docs.get(resource_id)) is not None
            and doc.get("resource_type") in {"design_artifact", "design_evolution"}
        ]
        preliminary.sort(key=lambda item: (item[0], str(item[1].get("updated_at", ""))), reverse=True)
        expanded = set(candidate_ids)
        root = self._active_search_root() / "by_design_object"
        for _score, doc in preliminary[:12]:
            for key in design_object_index_keys(doc):
                expanded.update(read_compact_index_resource_ids(root, key))
        return expanded, max(0, len(expanded) - len(candidate_ids))

    def _design_search_judgment(
        self,
        query: str,
        query_plan: dict[str, Any],
        scored: list[tuple[float, dict[str, Any], ResourceManifest]],
        rerank: str,
        identity: Identity,
        workspace: WorkspaceRecord | None,
    ) -> dict[str, Any]:
        question_types = set(query_plan.get("question_types", []))
        if not question_types.intersection(DESIGN_SEARCH_QUESTION_TYPES):
            return {"status": "not_used", "reason": "not_design_query"}
        fast_reason = design_engineering_fast_path_reason(query_plan, scored, rerank)
        if fast_reason:
            return {
                "status": "skipped",
                "reason": fast_reason,
                "fallback": "engineering_exact_candidates",
                "semantic_judgment_completed": False,
                "engineering_exact_match": True,
                "candidate_count": min(8, len(scored)),
            }
        preferred_types = (
            ["design_artifact", "design_evolution"]
            if "current_solution" in question_types
            else ["design_evolution", "design_artifact"]
        )
        selected: list[tuple[float, dict[str, Any], ResourceManifest]] = []
        for resource_type in preferred_types:
            selected.extend(item for item in scored if item[2].resource_type == resource_type)
        selected = selected[:8]
        if not selected:
            return {"status": "not_used", "reason": "no_design_candidates"}
        candidates: list[dict[str, Any]] = []
        query_terms = [str(item) for item in query_plan.get("terms", []) if str(item).strip()][:12]
        for score, doc, resource in selected:
            content_readable = (
                resource.resource_type == "design_evolution"
                and can_read(identity, resource, workspace)
                and not blocks_full_read_for_risks(central_risk_flags(resource))
            )
            saved = self.read_generated_revision(resource.resource_id) if content_readable else None
            snippets = bounded_evolution_snippets(saved.content if saved else "", query_terms, limit=4)
            candidates.append(
                {
                    "resource_id": resource.resource_id,
                    "resource_type": resource.resource_type,
                    "subject": doc.get("subject", resource.title),
                    "summary": doc.get("summary_short", ""),
                    "evolution_excerpt": doc.get("evolution_excerpt", ""),
                    "module_terms": doc.get("module_terms", []),
                    "design_domain": doc.get("design_domain", ""),
                    "object_kind": doc.get("object_kind", ""),
                    "design_object_key": doc.get("design_object_key", ""),
                    "canonical_name": doc.get("canonical_name", ""),
                    "object_aliases": doc.get("object_aliases", []),
                    "governed_scope_type": doc.get("governed_scope_type", ""),
                    "governed_scope_id": doc.get("governed_scope_id", ""),
                    "revision": doc.get("revision", 0),
                    "updated_at": doc.get("updated_at", ""),
                    "document_role": doc.get("document_role", ""),
                    "lifecycle_state": doc.get("lifecycle_state", ""),
                    "relative_path_display": doc.get("relative_path_display", ""),
                    "artifact_members": doc.get("artifact_members", [])[:20],
                    "score": score,
                    "evolution_snippets": snippets,
                    "content_readable": content_readable,
                }
            )
        if rerank in {"off", "false", "disabled"}:
            return {
                "status": "skipped",
                "reason": "llm_rerank_disabled",
                "fallback": "engineering_candidates",
                "candidate_count": len(candidates),
            }
        semantic_cache_path = design_semantic_cache_path(
            self.paths.team_search_index / "semantic-cache",
            identity,
            workspace,
            query_plan,
            candidates,
        )
        cached_judgment = self.store.read_json(semantic_cache_path, {})
        if (
            cached_judgment
            and float(cached_judgment.get("expires_at_epoch", 0) or 0) > time.time()
            and isinstance(cached_judgment.get("result"), dict)
        ):
            return {
                **dict(cached_judgment["result"]),
                "semantic_cache": "hit",
                "candidate_count": len(candidates),
            }
        try:
            result = central_design_search_json(query, query_plan, candidates)
        except CentralStewardLLMError as exc:
            return {
                "status": "skipped",
                "reason": str(exc),
                "fallback": "engineering_candidates",
                "semantic_judgment_completed": False,
                "candidate_count": len(candidates),
            }
        allowed_ids = {item["resource_id"] for item in candidates}
        ids = [item for item in string_list(result.get("resource_ids")) if item in allowed_ids]
        if not ids:
            return {"status": "skipped", "reason": "llm_returned_no_valid_resource_ids", "fallback": "engineering_candidates"}
        ids = enforce_design_fact_source_order(ids, candidates, question_types)
        raw_reasons = result.get("candidate_reasons", {})
        candidate_reasons = {
            key: compact_search_text(str(value), 240)
            for key, value in raw_reasons.items()
            if isinstance(raw_reasons, dict) and key in allowed_ids
        } if isinstance(raw_reasons, dict) else {}
        judgment = {
            "status": "used",
            "resource_ids": ids,
            "reason": compact_search_text(str(result.get("reason", "")), 360),
            "candidate_reasons": candidate_reasons,
            "semantic_judgment_completed": True,
            "candidate_count": len(candidates),
            "snippets_bounded": True,
            "semantic_cache": "miss",
        }
        self.store.write_json(
            semantic_cache_path,
            {
                "schema_version": "design_semantic_search_cache.v1",
                "created_at": now_iso(),
                "expires_at_epoch": time.time() + 86400,
                "result": judgment,
                "does_not_store_raw_text": True,
            },
        )
        return judgment

    def search_meta(self, identity: Identity, workspace: WorkspaceRecord | None = None) -> dict[str, Any]:
        docs = self._search_docs_snapshot()
        visible_count = sum(compact_doc_discoverable(item, identity, workspace) for item in docs.values())
        version = self.store.read_json(self._active_search_root() / "version.json", {})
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
        profile = self.store.read_json(self.paths.team_users / f"{safe_name(target_user_id, 'user')}.json", {})
        resources = [item for item in self.list_resources(include_revoked=False) if item.owner_user_id == target_user_id]
        visible_resources = [item for item in resources if can_discover(requester, item, workspace)]
        projects = self.list_projects()
        official_resource_to_project_id = {
            resource_id: project.project_id
            for project in projects
            for resource_id in project.official_resource_ids
            if resource_id
        }
        project_by_id = {project.project_id: project for project in projects}
        project_summaries: dict[str, dict[str, Any]] = {}

        def ensure_project(project_id: str, relation: str, project: ProjectRecord | None = None) -> dict[str, Any]:
            actual_project = project or project_by_id.get(project_id)
            summary = project_summaries.get(project_id)
            if summary is None:
                summary = {
                    "project_id": project_id,
                    "display_name": actual_project.display_name if actual_project else project_id,
                    "visibility": actual_project.visibility if actual_project else "inferred_from_resource",
                    "workspace_ids": actual_project.workspace_ids if actual_project else ([project_id] if project_id else []),
                    "relations": [],
                    "visible_resource_count": 0,
                    "visible_capability_count": 0,
                    "resource_type_counts": {},
                    "sample_resources": [],
                    "updated_at": actual_project.updated_at if actual_project else "",
                }
                project_summaries[project_id] = summary
            if relation and relation not in summary["relations"]:
                summary["relations"].append(relation)
            return summary

        for project in projects:
            maintainer_ids = {item.user_id for item in project.maintainers}
            if target_user_id != project.created_by and target_user_id not in maintainer_ids:
                continue
            if project.visibility != "public" and requester.user_id != target_user_id:
                continue
            ensure_project(project.project_id, "project_maintainer" if target_user_id in maintainer_ids else "project_creator", project)

        for resource in visible_resources:
            project_ids = project_ids_for_resource(resource, projects, official_resource_to_project_id)
            if not project_ids and resource.workspace_id:
                project_ids = [resource.workspace_id]
            if not project_ids:
                project_ids = ["unassigned"]
            for project_id in project_ids:
                summary = ensure_project(project_id, "resource_owner")
                summary["visible_resource_count"] += 1
                if resource.source.metadata.get("central_view_route") == "capabilities":
                    summary["visible_capability_count"] += 1
                resource_type_counts = dict(summary["resource_type_counts"])
                resource_type_counts[resource.resource_type] = resource_type_counts.get(resource.resource_type, 0) + 1
                summary["resource_type_counts"] = resource_type_counts
                if len(summary["sample_resources"]) < 5:
                    summary["sample_resources"].append(compact_user_resource_entry(resource))
                if resource.updated_at > str(summary.get("updated_at", "")):
                    summary["updated_at"] = resource.updated_at

        endpoints = self.store.read_json(self.paths.owner_endpoints, {"endpoints": {}}).get("endpoints", {})
        owner_endpoints = [
            {
                "endpoint_id": str(endpoint.get("endpoint_id", "")),
                "status": str(endpoint.get("status", "")),
                "url_registered": bool(str(endpoint.get("url", "")).strip()),
                "updated_at": str(endpoint.get("updated_at", "")),
            }
            for endpoint in endpoints.values()
            if endpoint.get("owner_user_id") == target_user_id
        ]
        visible_capabilities = [
            item
            for item in visible_resources
            if item.source.metadata.get("central_view_route") == "capabilities"
        ]
        status = "ok"
        if not profile and not resources and not owner_endpoints:
            status = "not_found"
        return {
            "status": status,
            "target_user": {
                "user_id": target_user_id,
                "exists": bool(profile or resources or owner_endpoints),
                "display_name": str(profile.get("display_name", "")),
                "team_id": str(profile.get("team_id", "")),
                "updated_at": str(profile.get("updated_at", "")),
            },
            "owner_endpoints": owner_endpoints,
            "projects": sorted(
                project_summaries.values(),
                key=lambda item: (int(item.get("visible_resource_count", 0)), str(item.get("updated_at", ""))),
                reverse=True,
            )[:limit],
            "resources": [catalog_entry(item) for item in visible_resources[:limit]],
            "capabilities": [compact_user_resource_entry(item) for item in visible_capabilities[:limit]],
            "counts": {
                "visible_projects": len(project_summaries),
                "visible_resources": len(visible_resources),
                "visible_capabilities": len(visible_capabilities),
                "not_visible_resource_count": max(0, len(resources) - len(visible_resources)),
                "known_owned_resource_count": len(resources) if requester.user_id == target_user_id else len(visible_resources),
            },
            "permission_note": "资源明细只包含当前请求者可发现的资源；不可见资源只返回聚合计数，不返回标题、摘要或路径。",
            "does_not_return_raw_text": True,
        }

    def _candidate_ids_for_query(self, query_plan: dict[str, Any], workspace: WorkspaceRecord | None, scope: str) -> tuple[set[str], dict[str, int]]:
        candidate_ids: set[str] = set()
        hit_counts: dict[str, int] = {}
        root = self._active_search_root()

        def add_from_index(directory: Path, key: str, label: str) -> None:
            if not key:
                return
            ids = read_index_resource_ids(directory, key)
            if ids:
                candidate_ids.update(ids)
                hit_counts[label] = hit_counts.get(label, 0) + len(ids)

        def add_from_compact_index(directory: Path, key: str, label: str) -> None:
            if not key:
                return
            ids = read_compact_index_resource_ids(directory, key)
            if ids:
                candidate_ids.update(ids)
                hit_counts[label] = hit_counts.get(label, 0) + len(ids)

        for question_type in query_plan["question_types"]:
            add_from_index(root / "by_question_type", question_type, "question_type")
        for project_id in query_plan["project_hints"]:
            add_from_index(root / "by_project", project_id, "project")
        for user_id in query_plan["user_hints"]:
            add_from_index(root / "by_user", user_id, "user")
        for resource_type in query_plan["type_hints"]:
            add_from_index(root / "by_type", resource_type, "type")
        for term in query_plan["terms"]:
            add_from_index(root / "by_tag", term, "tag")
            add_from_index(root / "by_intent", term, "intent")
            add_from_compact_index(root / "lexical" / "entities", term, "entity")
            add_from_compact_index(root / "lexical" / "terms", term, "term")
            add_from_compact_index(root / "by_artifact_member", term, "artifact_member")
        if scope in {"project", "workspace"} and workspace:
            add_from_index(root / "by_project", workspace.workspace_id, "scope_project")
        return candidate_ids, hit_counts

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

        self._apply_raw_resource_steward_decision(resource, raw_decision, before, project)

    def _apply_raw_resource_steward_decision(
        self,
        resource: ResourceManifest,
        raw_decision: dict[str, Any],
        before: dict[str, Any],
        project: ProjectRecord | None,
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
        pending_items: list[tuple[MaintenanceJob, ResourceManifest, dict[str, Any], ProjectRecord | None]],
    ) -> dict[str, Any]:
        resources = [resource for _, resource, _, _ in pending_items]
        projects = [project_entry(item) for item in self.list_projects()]
        related_resources = [
            steward_related_entry(item)
            for item in self._related_resources_for_steward_batch([(resource, project) for _, resource, _, project in pending_items])
        ]
        return {
            "schema_version": CENTRAL_STEWARD_SCHEMA_VERSION,
            "resources": [
                {
                    **self._steward_resource_payload(resource),
                    "matched_project": project_entry(project) if project else None,
                    "engineering_route_preference": engineering_view_route_preference(resource, "users"),
                }
                for _, resource, _, project in pending_items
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
        fallback_route = engineering_pending_view_route(resource)
        if fallback_route == "projects" and self._ensure_private_project_for_resource(resource) is None:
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


def proposal_manifest_payload(resource: ResourceManifest) -> dict[str, Any]:
    metadata = dict(resource.source.metadata)
    return {
        "resource_id": resource.resource_id,
        "resource_type": resource.resource_type,
        "title": resource.title,
        "owner_user_id": resource.owner_user_id,
        "workspace_id": resource.workspace_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "status": resource.status,
        "summary": resource.content_index.summary,
        "tags": resource.content_index.tags,
        "intents": resource.content_index.intents,
        "examples": resource.content_index.examples,
        "quality_confidence": resource.quality.confidence,
        "access": {
            "discover": resource.access.discover,
            "read": resource.access.read,
            "publish_state": resource.access.publish_state,
            "permission_hint": resource.access.permission_hint,
        },
        "workspace_shared": bool(
            resource.workspace_id
            and f"workspace:{resource.workspace_id}" in set(resource.access.read + resource.access.discover)
        ),
        "source_metadata": metadata,
        "raw_source_text_included": False,
        "absolute_path_included": False,
    }


def stable_canonical_design_resource_id(
    *,
    owner_user_id: str,
    governed_scope_type: str,
    governed_scope_id: str,
    design_domain: str,
    object_key: str,
    shared: bool,
) -> str:
    normalized = re.sub(r"[^\w\u4e00-\u9fff]+", "-", str(object_key).casefold()).strip("-_")
    owner_dimension = "shared-scope" if shared and governed_scope_type == "project" else f"owner:{owner_user_id}"
    return stable_id(
        "res",
        f"design_evolution:canonical:{owner_dimension}:{governed_scope_type}:{governed_scope_id}:{design_domain}:{normalized}",
    )


def canonical_design_payload(
    resource: ResourceManifest | None,
    revision: GeneratedContentRevision | None,
) -> dict[str, Any] | None:
    if resource is None:
        return None
    summary, evolution = split_canonical_design_content(revision.content if revision else "")
    metadata = resource.source.metadata
    return {
        "resource_id": resource.resource_id,
        "revision": revision.revision if revision else int(metadata.get("revision", 0) or 0),
        "content_hash": revision.content_hash if revision else resource.source.last_known_hash,
        "canonical_name": metadata.get("canonical_name", resource.title),
        "object_key": metadata.get("design_object_key", ""),
        "object_level": metadata.get("object_level", ""),
        "summary": summary or resource.content_index.summary,
        "evolution_text": evolution,
        "artifact_members": metadata.get("artifact_members", []),
        "updated_at": resource.updated_at,
    }


def compact_related_canonical_payload(value: dict[str, Any] | None) -> dict[str, Any] | None:
    if value is None:
        return None
    return {
        **value,
        "summary": str(value.get("summary", ""))[:1500],
        "evolution_text": str(value.get("evolution_text", ""))[:6000],
        "artifact_members": list(value.get("artifact_members", []))[:20],
    }


def validate_canonical_design_decision(
    raw: dict[str, Any],
    *,
    proposal: dict[str, Any],
    current: ResourceManifest | None,
    related_canonicals: list[ResourceManifest],
    allowed_members: list[dict[str, Any]],
) -> dict[str, Any]:
    decision = str(raw.get("decision", "")).strip()
    if decision not in {"create", "merge", "member_only", "reject", "noop", "conflict"}:
        raise ValueError("canonical_design_decision_invalid")
    related_by_id = {item.resource_id: item for item in related_canonicals}
    matched_canonical_resource_id = str(raw.get("matched_canonical_resource_id", "")).strip()
    if matched_canonical_resource_id and matched_canonical_resource_id not in related_by_id:
        raise ValueError("canonical_design_match_not_allowed")
    if current is not None and matched_canonical_resource_id:
        raise ValueError("canonical_design_exact_identity_must_be_used")
    effective_current = current or related_by_id.get(matched_canonical_resource_id)
    if effective_current is None and decision == "merge":
        raise ValueError("canonical_design_merge_requires_current")
    if effective_current is None and decision == "noop":
        raise ValueError("canonical_design_noop_requires_current")
    if effective_current is not None and decision == "create":
        raise ValueError("canonical_design_create_conflicts_with_current")
    expected_key = str(
        effective_current.source.metadata.get("design_object_key", "")
        if effective_current
        else proposal.get("object_key", "")
    )
    object_key = str(raw.get("object_key", expected_key)).strip()
    if object_key != expected_key:
        raise ValueError("canonical_design_object_identity_changed")
    object_level = str(raw.get("object_level", proposal.get("object_level", ""))).strip()
    if decision in {"create", "merge"} and object_level not in {
        "product",
        "capability",
        "system",
        "framework",
        "cross_cutting_contract",
        "visual_system",
    }:
        raise ValueError("canonical_design_object_level_invalid")
    canonical_name = " ".join(str(raw.get("canonical_name", proposal.get("canonical_name", ""))).split())[:300]
    summary = str(raw.get("summary", "")).strip()[:12000]
    evolution = str(raw.get("evolution_text", "")).strip()[:30000]
    if decision in {"create", "merge"} and (not canonical_name or not summary or not evolution):
        raise ValueError("canonical_design_content_required")
    allowed_by_path = {item["relative_path"]: item for item in allowed_members}
    members: list[dict[str, Any]] = []
    for item in raw.get("artifact_members", []) if isinstance(raw.get("artifact_members"), list) else []:
        if not isinstance(item, dict):
            continue
        relative = str(item.get("relative_path", "")).replace("\\", "/")
        if relative not in allowed_by_path:
            raise ValueError("canonical_design_artifact_member_not_allowed")
        base = dict(allowed_by_path[relative])
        base["module_terms"] = merge_unique(base.get("module_terms", []), string_list(item.get("module_terms")))[:30]
        members.append(base)
    return {
        "decision": decision,
        "matched_canonical_resource_id": matched_canonical_resource_id,
        "reason": " ".join(str(raw.get("reason", "")).split())[:500],
        "confidence": max(0.0, min(1.0, float(raw.get("confidence", 0.0) or 0.0))),
        "canonical_name": canonical_name,
        "object_key": object_key,
        "object_level": object_level,
        "summary": summary,
        "evolution_text": evolution,
        "artifact_members": merge_artifact_members([], members),
        "conflict_summary": str(raw.get("conflict_summary", "")).strip()[:2000],
    }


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


def build_canonical_design_resource(
    *,
    proposal_resource: dict[str, Any],
    current: ResourceManifest | None,
    actor: Identity,
    canonical_id: str,
    decision: dict[str, Any],
) -> ResourceManifest:
    metadata = dict(proposal_resource.get("source_metadata", {}))
    canonical_metadata = current.source.metadata if current else metadata
    access_payload = dict(proposal_resource.get("access", {}))
    access = current.access if current else AccessPolicy(
        discover=list(access_payload.get("discover", [])),
        read=list(access_payload.get("read", [])),
        publish_state=str(access_payload.get("publish_state", "private")),
        permission_hint=str(access_payload.get("permission_hint", "")),
    )
    owner_user_id = current.owner_user_id if current else actor.user_id
    tags = merge_unique(
        current.content_index.tags if current else [],
        [*proposal_resource.get("tags", []), "design-evolution"],
    )[:20]
    intents = merge_unique(
        current.content_index.intents if current else [],
        [*proposal_resource.get("intents", []), "当前方案", "设计原因", "模块改动原因"],
    )[:12]
    object_aliases = merge_unique(
        current.source.metadata.get("object_aliases", []) if current else [],
        metadata.get("object_aliases", []),
    )[:20]
    source_workspace_ids = merge_unique(
        current.source.metadata.get("source_workspace_ids", []) if current else [],
        metadata.get("source_workspace_ids", []),
    )[:50]
    proposal_ids = merge_unique(
        current.source.metadata.get("proposal_ids", []) if current else [],
        [metadata.get("proposal_id", "")],
    )[:100]
    proposal_object_keys = merge_unique(
        current.source.metadata.get("proposal_object_keys", []) if current else [],
        [str(metadata.get("design_object_key", ""))],
    )[:30]
    return ResourceManifest(
        resource_id=canonical_id,
        resource_type="design_evolution",
        title=decision["canonical_name"],
        description=decision["summary"][:280],
        owner_user_id=owner_user_id,
        space=current.space if current else str(proposal_resource.get("space", "personal")),
        workspace_id=current.workspace_id if current else str(proposal_resource.get("workspace_id", "")),
        visibility=current.visibility if current else str(proposal_resource.get("visibility", "private")),
        source=ResourceSource(
            source_type="generated_route_asset",
            locator="",
            path_display="Canonical Design Evolution Note",
            repo_fingerprint="",
            relative_path="",
            last_known_hash="",
            metadata={
                **({key: value for key, value in current.source.metadata.items() if key.startswith("central_")} if current else {}),
                "route_scope": "design_thinking",
                "canonical_state": True,
                "design_domain": canonical_metadata.get("design_domain", ""),
                "object_kind": canonical_metadata.get("object_kind", ""),
                "object_level": decision["object_level"],
                "standalone_value": "high",
                "design_object_key": decision["object_key"],
                "canonical_name": decision["canonical_name"],
                "object_aliases": object_aliases,
                "governed_scope_type": canonical_metadata.get("governed_scope_type", ""),
                "governed_scope_id": canonical_metadata.get("governed_scope_id", ""),
                "scope_relation": canonical_metadata.get("scope_relation", "current_scope"),
                "binding_basis": merge_unique(canonical_metadata.get("binding_basis", []), metadata.get("binding_basis", []))[:8],
                "binding_status": "bound",
                "binding_evidence_hashes": merge_unique(
                    canonical_metadata.get("binding_evidence_hashes", []),
                    metadata.get("binding_evidence_hashes", []),
                )[:50],
                "source_workspace_ids": source_workspace_ids,
                "proposal_ids": proposal_ids,
                "proposal_object_keys": proposal_object_keys,
                "module_terms": merge_unique(
                    current.source.metadata.get("module_terms", []) if current else [],
                    [
                        *string_list(metadata.get("module_terms")),
                        *[
                            term
                            for item in decision.get("artifact_members", [])
                            for term in string_list(item.get("module_terms"))
                        ],
                    ],
                )[:30],
                "evolution_excerpt": decision["evolution_text"][:480],
                "raw_transcript_included": False,
                "reasoning_included": False,
            },
        ),
        content_strategy=ContentStrategy(
            mode="snapshot_authorized",
            snapshot_policy="full_snapshot",
            max_bytes=262144,
            allowed_load_modes=["summary", "search", "line_range", "full_text"],
        ),
        access=access,
        content_index=ContentIndex(
            summary=decision["summary"],
            tags=tags,
            intents=intents,
            examples=list(proposal_resource.get("examples", []))[:4],
        ),
        quality=ResourceQuality(
            confidence=float(decision.get("confidence", proposal_resource.get("quality_confidence", 0.0)) or 0.0),
            review_state="auto",
        ),
        status=current.status if current else str(proposal_resource.get("status", "private")),
        created_at=current.created_at if current else now_iso(),
        updated_at=now_iso(),
    )


def render_canonical_design_content(subject: str, summary: str, evolution_text: str) -> str:
    return f"# {subject.strip()}\n\n## 当前摘要\n\n{summary.strip()}\n\n## 演进过程\n\n{evolution_text.strip()}\n"


def split_canonical_design_content(content: str) -> tuple[str, str]:
    summary_match = re.search(r"##\s*当前摘要\s*\n+(.*?)(?=\n##\s*演进过程|\Z)", content, re.S)
    evolution_match = re.search(r"##\s*演进过程\s*\n+(.*)\Z", content, re.S)
    return (
        summary_match.group(1).strip() if summary_match else "",
        evolution_match.group(1).strip() if evolution_match else "",
    )


def generated_resource_root(directory: Path, resource_id: str) -> Path:
    return directory / safe_name(resource_id, "resource")


def generated_content_ref(resource_id: str, name: str) -> str:
    return f"generated/{safe_name(resource_id, 'resource')}/{safe_name(name, 'content')}"


def validate_generated_resource_request(
    resource: ResourceManifest,
    revision: GeneratedContentRevision,
    actor: Identity,
) -> None:
    if resource.owner_user_id != actor.user_id:
        raise PermissionError("generated_resource_owner_required")
    if resource.resource_id != revision.resource_id:
        raise ValueError("generated_resource_id_mismatch")
    if resource.resource_type != "design_evolution":
        raise ValueError("generated_resource_type_not_supported")
    if resource.source.source_type != "generated_route_asset" or resource.source.relative_path:
        raise ValueError("generated_resource_source_invalid")
    metadata = resource.source.metadata
    if metadata.get("route_scope") != "design_thinking" or metadata.get("binding_status") != "bound":
        raise ValueError("generated_design_object_must_be_bound")
    if metadata.get("design_domain") not in {"product", "technology", "art"}:
        raise ValueError("generated_design_domain_invalid")
    if not str(metadata.get("design_object_key", "")).strip() or not str(metadata.get("canonical_name", "")).strip():
        raise ValueError("generated_design_object_identity_required")
    governed_scope_type = str(metadata.get("governed_scope_type", ""))
    governed_scope_id = str(metadata.get("governed_scope_id", ""))
    if governed_scope_type not in {"project", "product"} or not governed_scope_id:
        raise ValueError("generated_governed_scope_required")
    if governed_scope_type == "project" and resource.workspace_id != governed_scope_id:
        raise ValueError("generated_project_scope_mismatch")
    if governed_scope_type == "product" and resource.workspace_id:
        raise ValueError("generated_product_scope_must_not_claim_workspace")
    if not string_list(metadata.get("binding_evidence_hashes")):
        raise ValueError("generated_binding_evidence_required")
    if not string_list(metadata.get("source_workspace_ids")):
        raise ValueError("generated_source_workspace_required")
    if resource.content_strategy.mode != "snapshot_authorized" or resource.content_strategy.snapshot_policy != "full_snapshot":
        raise ValueError("generated_resource_content_strategy_invalid")
    if revision.revision < 1:
        raise ValueError("generated_revision_must_be_positive")
    if not revision.content.strip():
        raise ValueError("generated_content_required")
    max_bytes = max(1024, min(1024 * 1024, int(resource.content_strategy.max_bytes or 262144)))
    if len(revision.content.encode("utf-8")) > max_bytes:
        raise ValueError("generated_content_too_large")


def generated_publish_result(
    resource: ResourceManifest,
    revision: GeneratedContentRevision,
    action: str,
) -> dict[str, Any]:
    return {
        "status": "ok",
        "resource": resource,
        "resource_id": resource.resource_id,
        "revision": revision.revision,
        "content_hash": revision.content_hash,
        "publish_action": action,
        "persistence_status": "centrally_persisted",
    }


def project_path(directory: Path, project_id: str) -> Path:
    return directory / f"{safe_name(project_id, 'project')}.json"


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


def write_thin_index_group(store: JsonStore, directory: Path, grouped: dict[str, list[dict[str, Any]]]) -> None:
    for key, docs in grouped.items():
        entries = [thin_index_entry(item) for item in sorted_unique_docs(docs)]
        store.write_json(
            directory / f"{safe_name(key, 'index')}.json",
            {
                "index_key": key,
                "generated_at": now_iso(),
                "resource_ids": [item["resource_id"] for item in entries],
                "entries": entries,
            },
        )


def write_compact_inverted_index(store: JsonStore, directory: Path, grouped: dict[str, list[dict[str, Any]]], index_name: str) -> list[str]:
    buckets: dict[str, dict[str, dict[str, Any]]] = {}
    for key, docs in grouped.items():
        normalized_key = str(key).strip()
        if not normalized_key:
            continue
        entries = [thin_index_entry(item) for item in sorted_unique_docs(docs)]
        if not entries:
            continue
        bucket = compact_index_bucket(normalized_key)
        buckets.setdefault(bucket, {})[normalized_key] = {
            "resource_ids": [item["resource_id"] for item in entries],
            "entries": entries,
        }
    written: list[str] = []
    for bucket, keys in sorted(buckets.items()):
        file_name = f"shard_{bucket}.json"
        store.write_json(
            directory / file_name,
            {
                "schema_version": CENTRAL_SEARCH_SCHEMA_VERSION,
                "index_name": index_name,
                "bucket": bucket,
                "generated_at": now_iso(),
                "key_count": len(keys),
                "keys": dict(sorted(keys.items())),
            },
        )
        written.append(file_name)
    return written


def compact_index_bucket(key: str) -> str:
    digest = sha256_text(key).removeprefix("sha256:")
    value = int(digest[:2], 16) % CENTRAL_SEARCH_LEXICAL_SHARDS
    return format(value, "x")


def sorted_unique_docs(docs: list[dict[str, Any]]) -> list[dict[str, Any]]:
    unique: dict[str, dict[str, Any]] = {}
    for doc in docs:
        unique[str(doc.get("resource_id", ""))] = doc
    return sorted(unique.values(), key=lambda item: (float(item.get("quality", 0)), str(item.get("updated_at", ""))), reverse=True)


def thin_index_entry(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "resource_id": doc["resource_id"],
        "title": doc.get("title", ""),
        "resource_type": doc.get("resource_type", ""),
        "view_route": doc.get("view_route", ""),
        "quality": doc.get("quality", 0.0),
        "updated_at": doc.get("updated_at", ""),
    }


def read_index_resource_ids(directory: Path, key: str) -> list[str]:
    path = directory / f"{safe_name(key, 'index')}.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    return [str(item) for item in data.get("resource_ids", []) if str(item)]


def read_compact_index_resource_ids(directory: Path, key: str) -> list[str]:
    normalized_key = str(key).strip()
    if not normalized_key:
        return []
    path = directory / f"shard_{compact_index_bucket(normalized_key)}.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return []
    entry = data.get("keys", {}).get(normalized_key, {})
    return [str(item) for item in entry.get("resource_ids", []) if str(item)]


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
    tags = normalized_search_values(resource.content_index.tags)
    intents = normalized_search_values(resource.content_index.intents)
    examples = [compact_search_text(item, 120) for item in resource.content_index.examples[:3] if item]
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
    fields_for_terms = [
        resource.title,
        resource.description,
        summary,
        " ".join(tags),
        " ".join(intents),
        " ".join(examples),
        evolution_excerpt,
        " ".join(module_terms),
        design_domain,
        object_kind,
        design_object_key,
        canonical_name,
        " ".join(object_aliases),
        " ".join(covered_object_keys),
        " ".join(proposal_object_keys),
        document_role,
        lifecycle_state,
        artifact_member_text,
        resource.resource_type,
        resource.source.relative_path,
        str(resource.source.metadata.get("project_context_role", "")),
    ]
    term_set = search_terms(" ".join(fields_for_terms))
    terms = sorted(term_set)
    entities = sorted(search_entities(resource, term_set))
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


def bounded_evolution_snippets(content: str, query_terms: list[str], limit: int = 4) -> list[dict[str, Any]]:
    if not content:
        return []
    lines = content.splitlines()
    terms = [item.casefold() for item in query_terms if len(item.strip()) >= 2]
    matches: list[dict[str, Any]] = []
    for index, line in enumerate(lines, start=1):
        if line.lstrip().startswith("#"):
            continue
        if terms and not any(term in line.casefold() for term in terms):
            continue
        matches.append(
            {
                "line_number": index,
                "text": compact_search_text(line, 360),
                "before": compact_search_text(lines[index - 2], 180) if index > 1 else "",
                "after": compact_search_text(lines[index], 180) if index < len(lines) else "",
            }
        )
        if len(matches) >= max(1, min(8, limit)):
            break
    if not matches and not terms:
        for index, line in enumerate(lines, start=1):
            if line.strip() and not line.lstrip().startswith("#"):
                matches.append({"line_number": index, "text": compact_search_text(line, 360)})
                if len(matches) >= max(1, min(8, limit)):
                    break
    return matches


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
    normalized = query.strip().lower()
    terms = search_terms(normalized)
    type_hints: set[str] = set()
    question_types: set[str] = set()
    for alias_name, alias in SEARCH_ALIASES.items():
        if any(phrase in normalized for phrase in alias["phrases"]):
            terms.add(alias_name)
            terms.update(alias["phrases"])
            type_hints.update(alias["types"])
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


def project_default_candidate_ids(paths: Any, query_plan: dict[str, Any]) -> list[str]:
    return project_default_candidate_ids_for_root(paths.team_search_index, query_plan)


def project_default_candidate_ids_for_root(root: Path, query_plan: dict[str, Any]) -> list[str]:
    ids: list[str] = []
    for project_id in query_plan.get("project_hints", []):
        ids.extend(read_index_resource_ids(root / "by_project", project_id))
    if not ids:
        for resource_type in ["project_rule", "cursor_rule", "workflow", "cursor_skill", "codex_skill"]:
            ids.extend(read_index_resource_ids(root / "by_type", resource_type))
    return ids


def design_object_index_keys(doc: dict[str, Any]) -> list[str]:
    scope_type = str(doc.get("governed_scope_type") or "project").strip().casefold()
    scope_id = str(doc.get("governed_scope_id") or "").strip().casefold()
    if not scope_id:
        project_ids = string_list(doc.get("project_ids"))
        scope_id = project_ids[0].strip().casefold() if project_ids else ""
    domain = str(doc.get("design_domain") or "").strip().casefold()
    object_keys = [str(doc.get("design_object_key") or ""), *string_list(doc.get("covered_object_keys"))]
    result: list[str] = []
    for object_key in object_keys:
        normalized = " ".join(object_key.strip().casefold().split())
        if scope_id and domain and normalized:
            value = f"{scope_type}:{scope_id}:{domain}:{normalized}"[:700]
            if value not in result:
                result.append(value)
    return result


def compact_doc_discoverable(doc: dict[str, Any], identity: Identity, workspace: WorkspaceRecord | None) -> bool:
    if str(doc.get("owner_user_id", "")) == identity.user_id:
        return True
    principals = string_list(doc.get("discover_principals"))
    allowed = {"public", "*", f"user:{identity.user_id}", f"team:{identity.team_id}"}
    if workspace:
        allowed.update({f"workspace:{workspace.workspace_id}", f"project:{workspace.workspace_id}"})
    return bool(set(principals).intersection(allowed))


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
    resource_type = str(doc.get("resource_type", ""))
    lifecycle_state = str(doc.get("lifecycle_state", ""))
    document_role = str(doc.get("document_role", ""))
    if "current_solution" in question_types:
        if resource_type == "design_artifact":
            score += 0.65
            if document_role in {"current_spec", "subsystem_spec"}:
                score += 0.15
        elif resource_type == "design_evolution":
            score += 0.18
    if question_types.intersection({"design_rationale", "module_change_reason"}):
        if resource_type == "design_evolution":
            score += 0.55
        elif resource_type == "design_artifact":
            score += 0.08
    if lifecycle_state == "current":
        score += 0.12
    elif lifecycle_state == "candidate":
        score -= 0.1
    elif lifecycle_state == "superseded":
        score -= 0.8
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
    if scope in {"workspace", "project"} and workspace:
        workspace_id = workspace.workspace_id
        if workspace_id and (doc.get("workspace_id") == workspace_id or workspace_id in set(string_list(doc.get("project_ids")))):
            return True
        if scope == "workspace":
            return False
    return resource.space == scope or resource.visibility == scope


def design_engineering_fast_path_reason(
    query_plan: dict[str, Any],
    scored: list[tuple[float, dict[str, Any], ResourceManifest]],
    rerank: str,
) -> str:
    question_types = set(query_plan.get("question_types", []))
    if rerank in {"force", "on", "true", "enabled"}:
        return ""
    if "current_solution" not in question_types or question_types.intersection({"design_rationale", "module_change_reason"}):
        return ""
    if not scored:
        return ""
    meaningful_terms = {
        str(item).strip().casefold()
        for item in query_plan.get("terms", [])
        if len(str(item).strip()) >= 2
        and str(item).strip() not in QUERY_STOP_TERMS
        and str(item).strip() not in {"plan", "方案", "设计", "当前", "现在", "实际", "规划", "计划"}
    }
    if not meaningful_terms:
        return ""

    def hit_terms(doc: dict[str, Any]) -> set[str]:
        members = doc.get("artifact_members", []) if isinstance(doc.get("artifact_members"), list) else []
        searchable = " ".join(
            [
                str(doc.get("title", "")),
                str(doc.get("canonical_name", "")),
                " ".join(doc.get("object_aliases", [])),
                " ".join(doc.get("module_terms", [])),
                *[
                    " ".join(
                        [
                            str(item.get("relative_path", "")),
                            str(item.get("title", "")),
                            " ".join(item.get("module_terms", [])),
                        ]
                    )
                    for item in members
                    if isinstance(item, dict)
                ],
            ]
        ).casefold()
        return {term for term in meaningful_terms if term in searchable}

    top_score, top_doc, top_resource = scored[0]
    if top_resource.resource_type not in {"design_artifact", "design_evolution"}:
        return ""
    top_hits = hit_terms(top_doc)
    if not top_hits:
        return ""
    if len(scored) == 1:
        return "engineering_exact_design_object_match"
    second_score, second_doc, _ = scored[1]
    second_hits = hit_terms(second_doc)
    unique_hits = top_hits - second_hits
    if unique_hits or len(top_hits) > len(second_hits) or top_score - second_score >= 1.25:
        return "engineering_exact_design_object_or_member_match"
    return ""


def design_semantic_cache_path(
    directory: Path,
    identity: Identity,
    workspace: WorkspaceRecord | None,
    query_plan: dict[str, Any],
    candidates: list[dict[str, Any]],
) -> Path:
    normalized = {
        "user_id": identity.user_id,
        "team_id": identity.team_id,
        "workspace_id": workspace.workspace_id if workspace else "",
        "question_types": sorted(query_plan.get("question_types", [])),
        "terms": sorted(str(item).strip().casefold() for item in query_plan.get("terms", []) if str(item).strip()),
        "candidates": [
            {
                "resource_id": item.get("resource_id", ""),
                "resource_type": item.get("resource_type", ""),
                "revision": item.get("revision", 0),
                "updated_at": item.get("updated_at", ""),
                "summary_hash": sha256_text(str(item.get("summary", ""))),
                "member_hash": sha256_text(json.dumps(item.get("artifact_members", []), ensure_ascii=False, sort_keys=True)),
                "content_readable": item.get("content_readable", False),
            }
            for item in candidates
        ],
    }
    digest = sha256_text(json.dumps(normalized, ensure_ascii=False, sort_keys=True))[:40]
    return directory / f"{safe_name(digest, 'design_search')}.json"


def should_use_search_rerank(scored: list[tuple[float, dict[str, Any], ResourceManifest]], rerank: str) -> bool:
    if rerank in {"off", "false", "disabled"}:
        return False
    if rerank in {"on", "true", "force"}:
        return len(scored) >= 2
    if len(scored) < 4:
        return False
    top = scored[0][0]
    fourth = scored[min(3, len(scored) - 1)][0]
    return top - fourth < 0.25


def enforce_design_fact_source_order(
    selected_ids: list[str],
    candidates: list[dict[str, Any]],
    question_types: set[str],
) -> list[str]:
    by_id = {str(item.get("resource_id", "")): item for item in candidates}
    by_object: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
    for item in candidates:
        key = (
            str(item.get("governed_scope_id", "")),
            str(item.get("design_domain", "")),
            str(item.get("design_object_key", "")),
        )
        if all(key):
            by_object.setdefault(key, []).append(item)
    preferred_type = "design_artifact" if "current_solution" in question_types else "design_evolution"
    result: list[str] = []
    for resource_id in selected_ids:
        item = by_id.get(resource_id, {})
        key = (
            str(item.get("governed_scope_id", "")),
            str(item.get("design_domain", "")),
            str(item.get("design_object_key", "")),
        )
        related = by_object.get(key, []) if all(key) else []
        preferred = [
            str(candidate.get("resource_id", ""))
            for candidate in related
            if candidate.get("resource_type") == preferred_type
            and candidate.get("lifecycle_state") != "superseded"
        ]
        for value in [*preferred, resource_id]:
            if value and value not in result:
                result.append(value)
    return result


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
            "summary": doc.get("summary_short", ""),
            "tags": doc.get("tags", []),
            "intents": doc.get("intents", []),
            "examples": doc.get("examples", []),
            "score": score,
            "risk_flags": doc.get("risk_flags", []),
        }
        for score, doc, resource in scored
    ]
    try:
        result = central_search_rerank_json(query, query_plan, candidates)
    except CentralStewardLLMError as exc:
        return [], {"status": "skipped", "reason": str(exc)}
    ids = [item for item in string_list(result.get("resource_ids")) if any(candidate["resource_id"] == item for candidate in candidates)]
    if not ids:
        return [], {"status": "skipped", "reason": "llm_returned_no_valid_resource_ids"}
    return ids, {"status": "used", "resource_ids": ids, "reason": str(result.get("reason", ""))}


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
        "id": resource.resource_id,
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
        if project.visibility != "public":
            continue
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
