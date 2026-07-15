from __future__ import annotations

import hashlib
import hmac
import json
import os
from pathlib import Path
import time
from typing import Any

from ..contracts.audit import AuditLog
from ..contracts.http_client import post_json
from ..contracts.identity import validate_user_id
from ..contracts.models import (
    ContextEvent,
    Identity,
    LocalPolicies,
    MaintenanceJob,
    ProjectRecord,
    ReadResult,
    ResourceManifest,
)
from ..contracts.paths import ContextPaths
from ..contracts.policy import PolicyError, PolicyGate, can_discover, can_read
from ..contracts.resource_planes import (
    ARTIFACT_REGISTRY_REQUIRED_REASON,
    GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
    GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
    GENERATED_ASSET_PROPOSAL_REQUIRED_REASON,
    is_artifact_registry_projection,
    is_forbidden_generic_file_projection,
    is_generated_asset_projection,
    is_generated_asset_resource_id,
)
from ..contracts.risk import blocks_full_read_for_risks, blocks_snapshot_for_risks, central_risk_flags, risk_reason
from ..contracts.storage import JsonStore
from ..contracts.utils import make_id, now_iso, to_plain
from .registry import CentralRegistry, split_ids, string_list


OWNER_READ_CAPABILITY_SCHEMA = "owner_read_capability.v3"
OWNER_READ_CAPABILITY_TTL_SECONDS = 30
OWNER_READ_OPERATIONS = {"summary", "search", "line_range", "full_text"}
ARTIFACT_CANONICAL_RESOURCE_PREFIXES = ("cart_", "cview_")


def is_artifact_registry_resource_id(resource_id: str) -> bool:
    return str(resource_id).strip().casefold().startswith(
        ARTIFACT_CANONICAL_RESOURCE_PREFIXES
    )


def is_artifact_registry_resource(resource: ResourceManifest) -> bool:
    return is_artifact_registry_projection(resource)


class TeamBroker:
    def __init__(self, team_home: Path | None = None):
        local_root = team_home.parent if team_home else None
        self.paths = ContextPaths(local_root, team_home)
        self.paths.ensure()
        self.store = JsonStore(self.paths)
        self.registry = CentralRegistry(self.store)
        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        self.registry.ensure_defaults()

    def register_owner_endpoint(
        self,
        endpoint_id: str,
        owner_user_id: str,
        status: str = "online",
        url: str = "",
        token: str = "",
    ) -> None:
        data = self.store.read_json(self.paths.owner_endpoints, {"endpoints": {}})
        endpoints = data.get("endpoints", {})
        endpoints[endpoint_id] = {
            "endpoint_id": endpoint_id,
            "owner_user_id": owner_user_id,
            "url": url.rstrip("/"),
            "token": token,
            "status": status,
            "updated_at": now_iso(),
        }
        self.store.write_json(self.paths.owner_endpoints, {"endpoints": endpoints})

    def set_owner_endpoint_status(self, endpoint_id: str, status: str) -> None:
        data = self.store.read_json(self.paths.owner_endpoints, {"endpoints": {}})
        endpoints = data.get("endpoints", {})
        if endpoint_id in endpoints:
            endpoints[endpoint_id]["status"] = status
            endpoints[endpoint_id]["updated_at"] = now_iso()
        self.store.write_json(self.paths.owner_endpoints, {"endpoints": endpoints})

    def publish_resource(self, resource: ResourceManifest, actor: Identity) -> dict[str, Any]:
        if is_artifact_registry_resource(resource):
            self._audit(
                "publish",
                actor.user_id,
                resource.resource_id,
                "deny",
                ARTIFACT_REGISTRY_REQUIRED_REASON,
            )
            return {
                "status": "rejected",
                "resource_id": resource.resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_forbidden_generic_file_projection(resource):
            self._audit(
                "publish",
                actor.user_id,
                resource.resource_id,
                "deny",
                ARTIFACT_REGISTRY_REQUIRED_REASON,
            )
            return {
                "status": "rejected",
                "resource_id": resource.resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_projection(resource):
            self._audit(
                "publish",
                actor.user_id,
                resource.resource_id,
                "deny",
                GENERATED_ASSET_PROPOSAL_REQUIRED_REASON,
            )
            return {
                "status": "rejected",
                "resource_id": resource.resource_id,
                "reason": GENERATED_ASSET_PROPOSAL_REQUIRED_REASON,
            }
        gate = PolicyGate(LocalPolicies())
        gate.require(
            ContextEvent(
                actor.user_id,
                "publish",
                "team_broker",
                resource_id=resource.resource_id,
                payload={"confirmed_by_user": True},
            ),
            identity=actor,
            resource=resource,
        )
        resources = {item.resource_id: item for item in self.list_resources()}
        if resource.resource_id in resources and resources[resource.resource_id].status == "revoked":
            resource.created_at = resources[resource.resource_id].created_at
        resource.updated_at = now_iso()
        result = self.registry.upsert_resource(resource, actor)
        canonical_resource_id = result.get("canonical_resource_id")
        returned_resource_id = result.get("resource_id")
        saved_resource = result.get("resource")
        if (
            not isinstance(canonical_resource_id, str)
            or not canonical_resource_id
            or returned_resource_id != canonical_resource_id
            or not isinstance(saved_resource, ResourceManifest)
            or saved_resource.resource_id != canonical_resource_id
        ):
            raise RuntimeError("central_registry_canonical_receipt_invalid")
        publish_action = str(result.get("publish_action") or "upsert")
        self._audit(
            "publish",
            actor.user_id,
            canonical_resource_id,
            "allow",
            f"resource_published:{publish_action}",
            {"incoming_resource_id": resource.resource_id, "publish_action": publish_action},
        )
        return {
            "status": "ok",
            "resource_id": canonical_resource_id,
            "incoming_resource_id": resource.resource_id,
            "publish_action": publish_action,
            "requires_steward": bool(result.get("requires_steward", False)),
            "asset_identity": result.get("asset_identity", {}),
            "registry": "central_file_views",
            "resource_path": str(self.paths.team_resources),
        }

    def revoke_resource(self, resource_id: str, actor: Identity) -> dict[str, Any]:
        if is_artifact_registry_resource_id(resource_id):
            self._audit(
                "revoke",
                actor.user_id,
                resource_id,
                "deny",
                ARTIFACT_REGISTRY_REQUIRED_REASON,
            )
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_resource_id(resource_id):
            self._audit(
                "revoke",
                actor.user_id,
                resource_id,
                "deny",
                GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
            )
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
            }
        resources = self.list_resources()
        found = None
        for resource in resources:
            if resource.resource_id == resource_id:
                found = resource
                break
        if found is None:
            return {"status": "not_found", "resource_id": resource_id}
        if is_artifact_registry_resource(found):
            self._audit(
                "revoke",
                actor.user_id,
                resource_id,
                "deny",
                ARTIFACT_REGISTRY_REQUIRED_REASON,
            )
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_projection(found):
            self._audit(
                "revoke",
                actor.user_id,
                resource_id,
                "deny",
                GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
            )
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
            }
        if is_forbidden_generic_file_projection(found):
            self._audit(
                "revoke",
                actor.user_id,
                resource_id,
                "deny",
                ARTIFACT_REGISTRY_REQUIRED_REASON,
            )
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if found.owner_user_id != actor.user_id:
            self._audit("revoke", actor.user_id, resource_id, "deny", "owner_required")
            return {"status": "forbidden", "resource_id": resource_id, "reason": "owner_required"}
        self.registry.revoke_resource(resource_id)
        self._audit("revoke", actor.user_id, resource_id, "allow", "resource_revoked")
        return {"status": "ok", "resource_id": resource_id}

    def list_resources(self) -> list[ResourceManifest]:
        return self.registry.list_resources()

    def find_resource(self, resource_id: str) -> ResourceManifest | None:
        return self.registry.find_resource(resource_id)

    def get_visible_resource(self, resource_id: str, identity: Identity, workspace=None) -> dict[str, Any]:
        if is_artifact_registry_resource_id(resource_id):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_resource_id(resource_id):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
            }
        resource = self.registry.find_resource(resource_id)
        if resource is None or resource.status == "revoked":
            return {"status": "not_found", "resource_id": resource_id}
        if is_artifact_registry_resource(resource):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_projection(resource):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "reason": GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
            }
        if not can_discover(identity, resource, workspace):
            return {"status": "not_found", "resource_id": resource_id}
        return {"status": "ok", "resource": to_plain(resource)}

    def search_resources(
        self,
        identity: Identity,
        workspace=None,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        rerank: str = "auto",
    ) -> dict[str, Any]:
        result = self.registry.search_resources(identity, workspace, query=query, scope=scope, limit=limit, rerank=rerank)
        visible_generic: list[dict[str, Any]] = []
        removed_generated = 0
        for item in result.get("resources", []):
            resource_id = str(item.get("resource_id", ""))
            stored = self.registry.find_resource(resource_id)
            if is_generated_asset_resource_id(resource_id) or (
                stored is not None and is_generated_asset_projection(stored)
            ):
                removed_generated += 1
                continue
            visible_generic.append(item)
        result["resources"] = visible_generic
        result["candidate_pool_size"] = max(
            0,
            int(result.get("candidate_pool_size", 0) or 0)
            - removed_generated,
        )
        self._audit(
            "search_resources",
            identity.user_id,
            "central_search",
            "allow",
            "central_search_completed",
            {"query": query, "scope": scope, "count": len(result.get("resources", [])), "rerank": result.get("rerank", {})},
        )
        return result

    def search_meta(self, identity: Identity, workspace=None) -> dict[str, Any]:
        result = self.registry.search_meta(identity, workspace)
        self._audit(
            "search_meta",
            identity.user_id,
            "central_search",
            "allow",
            "central_search_meta_returned",
            {"resource_count": result.get("resource_count", 0)},
        )
        return result

    def inspect_user_context(
        self,
        target_user_id: str,
        identity: Identity,
        workspace=None,
        limit: int = 20,
    ) -> dict[str, Any]:
        try:
            normalized_target = validate_user_id(target_user_id)
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc), "target_user_id": target_user_id}
        result = self.registry.inspect_user_context(normalized_target, identity, workspace, limit=limit)
        self._audit(
            "inspect_user_context",
            identity.user_id,
            normalized_target,
            "allow",
            "user_context_returned",
            {
                "visible_projects": result.get("counts", {}).get("visible_projects", 0),
                "visible_resources": result.get("counts", {}).get("visible_resources", 0),
            },
        )
        return result

    def upsert_project(self, project: ProjectRecord, actor: Identity) -> dict[str, Any]:
        existing = self.registry.find_project(project.project_id)
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_view",
                    "team_broker",
                    payload={
                        "confirmed_by_user": True,
                        "maintainer_user_ids": [item.user_id for item in project.maintainers],
                    },
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            self._audit("upsert_project", actor.user_id, project.project_id, "deny", str(exc))
            return {"status": "forbidden", "project_id": project.project_id, "reason": str(exc)}
        self.registry.upsert_user(actor)
        saved = self.registry.upsert_project(project)
        self._audit("upsert_project", actor.user_id, saved.project_id, "allow", "project_upserted")
        return {"status": "ok", "project": to_plain(saved)}

    def list_projects(self) -> list[ProjectRecord]:
        return self.registry.list_projects()

    def set_project_maintainers(
        self,
        project_id: str,
        maintainer_user_ids: list[str],
        actor: Identity,
        display_name: str = "",
        create_if_missing: bool = False,
    ) -> dict[str, Any]:
        if not project_id:
            return {"status": "forbidden", "reason": "project_id_required"}
        try:
            normalized_ids = [validate_user_id(item) for item in maintainer_user_ids]
        except ValueError as exc:
            return {"status": "forbidden", "project_id": project_id, "reason": str(exc)}
        if not normalized_ids:
            return {"status": "forbidden", "project_id": project_id, "reason": "maintainer_required"}
        existing = self.registry.find_project(project_id)
        admin_ids = self.team_admin_user_ids()
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_maintainers",
                    "team_broker",
                    payload={
                        "team_admin_user_ids": admin_ids,
                        "maintainer_user_ids": normalized_ids,
                        "allow_bootstrap_without_admins": existing is None and create_if_missing and not admin_ids,
                    },
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            self._audit(
                "set_project_maintainers",
                actor.user_id,
                project_id,
                "deny",
                str(exc),
                {"maintainer_user_ids": normalized_ids, "create_if_missing": create_if_missing},
            )
            return {"status": "forbidden", "project_id": project_id, "reason": str(exc)}
        try:
            project = self.registry.set_project_maintainers(
                project_id,
                normalized_ids,
                actor_user_id=actor.user_id,
                display_name=display_name,
                create_if_missing=create_if_missing,
            )
        except KeyError as exc:
            return {"status": "not_found", "project_id": project_id, "reason": str(exc)}
        self._audit(
            "set_project_maintainers",
            actor.user_id,
            project_id,
            "allow",
            "project_maintainers_set",
            {"maintainer_user_ids": normalized_ids, "create_if_missing": create_if_missing},
        )
        return {"status": "ok", "project": to_plain(project)}

    def set_project_members(
        self,
        project_id: str,
        member_user_ids: list[str],
        actor: Identity,
    ) -> dict[str, Any]:
        if not project_id:
            return {"status": "forbidden", "reason": "project_id_required"}
        try:
            normalized_ids = sorted({validate_user_id(item) for item in member_user_ids})
        except ValueError as exc:
            return {"status": "forbidden", "project_id": project_id, "reason": str(exc)}
        project = self.registry.find_project(project_id)
        if project is None:
            return {"status": "not_found", "project_id": project_id, "reason": "project_not_found"}
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_members",
                    "team_broker",
                    payload={"team_admin_user_ids": self.team_admin_user_ids()},
                ),
                identity=actor,
                project=project,
            )
        except PolicyError as exc:
            self._audit(
                "set_project_members",
                actor.user_id,
                project_id,
                "deny",
                str(exc),
                {"member_user_ids": normalized_ids},
            )
            return {"status": "forbidden", "project_id": project_id, "reason": str(exc)}
        saved = self.registry.set_project_members(project_id, normalized_ids)
        self._audit(
            "set_project_members",
            actor.user_id,
            project_id,
            "allow",
            "project_members_set",
            {"member_user_ids": normalized_ids},
        )
        return {"status": "ok", "project": to_plain(saved)}

    def team_admin_user_ids(self) -> list[str]:
        raw_ids: list[str] = []
        raw_ids.extend(split_ids(os.environ.get("SHARED_CONTEXT_TEAM_ADMINS", "")))
        payload = self.store.read_json(self.paths.team_admins, {})
        raw_ids.extend(string_list(payload.get("team_admin_user_ids")))
        raw_ids.extend(string_list(payload.get("admins")))
        normalized: list[str] = []
        for user_id in raw_ids:
            try:
                normalized.append(validate_user_id(user_id))
            except ValueError:
                continue
        return sorted(set(normalized))

    def add_project_official_resource(self, project_id: str, resource_id: str, actor: Identity) -> dict[str, Any]:
        if self.find_resource(resource_id) is None:
            return {"status": "not_found", "resource_id": resource_id, "project_id": project_id}
        project_record = self.registry.find_project(project_id)
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(actor.user_id, "manage_official_resource", "team_broker", resource_id=resource_id),
                identity=actor,
                project=project_record,
            )
        except PolicyError as exc:
            self._audit("add_official_resource", actor.user_id, resource_id, "deny", str(exc), {"project_id": project_id})
            return {"status": "forbidden", "resource_id": resource_id, "project_id": project_id, "reason": str(exc)}
        project = self.registry.add_official_resource(project_id, resource_id, actor)
        self._audit("add_official_resource", actor.user_id, resource_id, "allow", "project_official_resource_added", {"project_id": project_id})
        return {"status": "ok", "project": to_plain(project)}

    def enqueue_maintenance_job(self, job: MaintenanceJob, actor_user_id: str = "") -> dict[str, Any]:
        actor = actor_user_id or job.created_by or "central_steward"
        identity = Identity(user_id=actor, local_device_id="maintenance") if actor != "central_steward" else None
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(actor, "enqueue_maintenance_job", "team_broker", payload={"job_type": job.job_type}),
                identity=identity,
            )
        except PolicyError as exc:
            self._audit("enqueue_maintenance_job", actor, job.job_id, "deny", str(exc), {"job_type": job.job_type})
            return {"status": "forbidden", "job_id": job.job_id, "reason": str(exc)}
        saved = self.registry.enqueue_maintenance_job(job)
        self._audit("enqueue_maintenance_job", actor, saved.job_id, "allow", "maintenance_job_queued", {"job_type": saved.job_type})
        return {"status": "ok", "job": to_plain(saved)}

    def run_maintenance_jobs(self, limit: int = 20, actor_user_id: str = "central_steward") -> dict[str, Any]:
        actor = actor_user_id or "central_steward"
        identity = Identity(user_id=actor, local_device_id="maintenance") if actor != "central_steward" else None
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(actor, "enqueue_maintenance_job", "team_broker", payload={"job_type": "run_maintenance_jobs"}),
                identity=identity,
            )
        except PolicyError as exc:
            self._audit("run_maintenance_jobs", actor, "maintenance", "deny", str(exc), {"limit": limit})
            return {"status": "forbidden", "reason": str(exc)}
        result = self.registry.run_maintenance_jobs(limit=limit)
        self._audit("run_maintenance_jobs", actor, "maintenance", "allow", "maintenance_jobs_processed", {"limit": limit, "processed": len(result.get("processed", []))})
        return result

    def read_authorized_artifact_binding(
        self,
        binding: dict[str, Any],
        requester: Identity,
        *,
        operation: str,
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        nonce: str = "",
    ) -> dict[str, Any]:
        if not binding.get("allowed"):
            return {
                "status": "needs_permission",
                "resource_id": str(binding.get("canonical_resource_id", "")),
                "reason": str(binding.get("reason", "artifact_read_denied")),
            }
        if operation not in OWNER_READ_OPERATIONS:
            return {"status": "forbidden", "reason": "unsupported_operation"}
        endpoint_id = str(binding.get("owner_endpoint_id", ""))
        endpoint = self._endpoint(endpoint_id)
        canonical_id = str(binding.get("canonical_resource_id", ""))
        if endpoint is None or endpoint.get("status") != "online" or not endpoint.get("url"):
            return {
                "status": "owner_offline",
                "resource_id": canonical_id,
                "operation": operation,
                "reason": "owner_endpoint_unavailable",
            }
        if str(endpoint.get("owner_user_id", "")) != str(binding.get("owner_user_id", "")):
            return {
                "status": "forbidden",
                "resource_id": canonical_id,
                "reason": "owner_endpoint_binding_mismatch",
            }
        if not str(endpoint.get("token", "")):
            return {
                "status": "forbidden",
                "resource_id": canonical_id,
                "reason": "owner_endpoint_token_missing",
            }
        request = (
            {"load_mode": operation}
            if operation in {"summary", "full_text"} and not query
            else {
                "operation": operation,
                "query": query,
                "start_line": int(start_line),
                "line_count": int(line_count),
                "max_results": int(max_results),
            }
        )
        issued_at = int(time.time())
        capability = {
            "schema_version": OWNER_READ_CAPABILITY_SCHEMA,
            "issuer": "team_broker",
            "issuer_endpoint_id": endpoint_id,
            "audience_endpoint_id": endpoint_id,
            "canonical_resource_id": canonical_id,
            "canonical_view_id": str(binding.get("canonical_view_id", "")),
            "canonical_view_revision": int(
                binding.get("canonical_view_revision", 0) or 0
            ),
            "artifact_view_id": str(binding.get("artifact_view_id", "")),
            "artifact_view_revision": int(
                binding.get("artifact_view_revision", 0) or 0
            ),
            "route_scope": str(binding.get("route_scope", "")),
            "local_artifact_id": str(binding.get("local_artifact_id", "")),
            "artifact_record_revision": int(binding.get("local_record_revision", 0) or 0),
            "binding_id": str(binding.get("local_binding_id", "")),
            "full_content_digest": str(binding.get("full_content_digest", "")),
            "requester_user_id": requester.user_id,
            "requester_endpoint_id": requester.local_device_id,
            "requester_team_id": requester.team_id,
            "operation": operation,
            "governed_scope_ref": str(binding.get("governed_scope_ref", "")),
            "grant_scope_ref": str(binding.get("grant_scope_ref", "")),
            "acl_version": int(binding.get("acl_version", 0) or 0),
            "scope_lifecycle_epoch": int(
                binding.get("scope_lifecycle_epoch", 0) or 0
            ),
            "artifact_grant_id": str(binding.get("grant_id", "")),
            "artifact_grant_revision": int(
                binding.get("grant_revision", 0) or 0
            ),
            "nonce": nonce or make_id("nonce"),
            "issued_at_epoch": issued_at,
            "expires_at_epoch": issued_at + OWNER_READ_CAPABILITY_TTL_SECONDS,
            "request_hash": owner_read_payload_hash(request),
        }
        required = {
            "canonical_resource_id",
            "canonical_view_id",
            "canonical_view_revision",
            "artifact_view_id",
            "artifact_view_revision",
            "route_scope",
            "local_artifact_id",
            "binding_id",
            "full_content_digest",
            "governed_scope_ref",
            "grant_scope_ref",
            "acl_version",
            "scope_lifecycle_epoch",
            "artifact_grant_id",
            "artifact_grant_revision",
            "requester_user_id",
            "requester_endpoint_id",
            "requester_team_id",
        }
        if (
            any(not capability[key] for key in required)
            or not capability["canonical_resource_id"].startswith("cart_")
            or not capability["canonical_view_id"].startswith("cview_")
            or not capability["artifact_view_id"].startswith("aview_")
            or not capability["full_content_digest"].startswith("sha256:")
            or capability["canonical_view_revision"] <= 0
            or capability["artifact_view_revision"] <= 0
            or capability["artifact_record_revision"] <= 0
        ):
            return {
                "status": "forbidden",
                "resource_id": canonical_id,
                "reason": "artifact_exact_binding_incomplete",
            }
        capability["signature"] = sign_owner_read_capability(
            capability,
            str(endpoint.get("token", "")),
        )
        url_path = "/owner/read" if set(request) == {"load_mode"} else "/owner/read-slice"
        try:
            result = post_json(
                str(endpoint["url"]).rstrip("/") + url_path,
                {"capability": capability, "request": request},
                token=str(endpoint.get("token", "")),
                timeout=10.0,
            )
        except Exception as exc:
            return {
                "status": "owner_offline",
                "resource_id": canonical_id,
                "operation": operation,
                "reason": f"owner_http_unavailable:{type(exc).__name__}",
            }
        if result.get("status") == "readable_now" and result.get("content_hash") != capability["full_content_digest"]:
            return {
                "status": "forbidden",
                "resource_id": canonical_id,
                "operation": operation,
                "reason": "artifact_read_digest_mismatch",
            }
        return result

    def read_through(
        self,
        resource_id: str,
        requester: Identity,
        load_mode: str = "full_text",
        workspace=None,
        nonce: str | None = None,
    ) -> ReadResult:
        load_mode = str(load_mode or "").strip().lower()
        if load_mode not in {"summary", "full_text"}:
            return ReadResult("forbidden", resource_id, reason="unsupported_load_mode", loaded_mode=load_mode)
        if is_artifact_registry_resource_id(resource_id):
            return ReadResult(
                "forbidden",
                resource_id,
                reason=ARTIFACT_REGISTRY_REQUIRED_REASON,
                loaded_mode=load_mode,
            )
        if is_generated_asset_resource_id(resource_id):
            return ReadResult(
                "forbidden",
                resource_id,
                reason=GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
                loaded_mode=load_mode,
            )
        resource = self.find_resource(resource_id)
        if resource is None:
            return ReadResult("missing", resource_id, reason="resource_not_found", loaded_mode=load_mode)
        if is_artifact_registry_resource(resource):
            return ReadResult(
                "forbidden",
                resource_id,
                reason=ARTIFACT_REGISTRY_REQUIRED_REASON,
                loaded_mode=load_mode,
            )
        if is_generated_asset_projection(resource):
            return ReadResult(
                "forbidden",
                resource_id,
                reason=GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
                loaded_mode=load_mode,
            )
        if is_forbidden_generic_file_projection(resource):
            return ReadResult(
                "needs_permission",
                resource_id,
                reason=ARTIFACT_REGISTRY_REQUIRED_REASON,
                loaded_mode=load_mode,
            )
        if resource.content_strategy.mode == "reference_only":
            if (
                resource.status == "revoked"
                or resource.access.publish_state == "revoked"
                or not can_read(requester, resource, workspace)
            ):
                return ReadResult(
                    "needs_permission",
                    resource_id,
                    reason="needs_permission",
                    loaded_mode=load_mode,
                )
            return snapshot_fallback(resource, "reference_only", load_mode)
        gate = PolicyGate(LocalPolicies())
        try:
            gate.require(
                ContextEvent(requester.user_id, "read_through", "team_broker", resource_id=resource_id),
                identity=requester,
                resource=resource,
                workspace=workspace,
            )
        except PolicyError as exc:
            self._audit("read_through", requester.user_id, resource_id, "deny", str(exc), {"nonce": nonce})
            return ReadResult("needs_permission", resource_id, reason=str(exc), loaded_mode=load_mode)
        risks = central_risk_flags(resource)
        if load_mode != "summary" and blocks_full_read_for_risks(risks):
            reason = risk_reason("central_risk_requires_owner_confirmation", risks)
            self._audit("read_through", requester.user_id, resource_id, "deny", reason, {"nonce": nonce, "risk_flags": risks})
            return ReadResult("needs_permission", resource_id, reason=reason, loaded_mode=load_mode)
        return snapshot_fallback(resource, "reference_only", load_mode)

    def read_through_slice(
        self,
        resource_id: str,
        requester: Identity,
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        workspace=None,
        nonce: str | None = None,
    ) -> dict[str, Any]:
        operation = str(operation or "").strip().lower()
        if operation not in OWNER_READ_OPERATIONS:
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "operation": operation,
                "reason": "unsupported_operation",
            }
        if is_artifact_registry_resource_id(resource_id):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "operation": operation,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_resource_id(resource_id):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "operation": operation,
                "reason": GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
            }
        resource = self.find_resource(resource_id)
        if resource is None:
            return {"status": "missing", "resource_id": resource_id, "reason": "resource_not_found"}
        if is_artifact_registry_resource(resource):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "operation": operation,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_projection(resource):
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "operation": operation,
                "reason": GENERATED_ASSET_EXACT_READ_REQUIRED_REASON,
            }
        if is_forbidden_generic_file_projection(resource):
            return {
                "status": "needs_permission",
                "resource_id": resource_id,
                "operation": operation,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if resource.content_strategy.mode == "reference_only":
            if (
                resource.status == "revoked"
                or resource.access.publish_state == "revoked"
                or not can_read(requester, resource, workspace)
            ):
                return {
                    "status": "needs_permission",
                    "resource_id": resource_id,
                    "operation": operation,
                    "reason": "needs_permission",
                }
            return snapshot_slice_fallback(
                resource,
                "reference_only",
                operation,
            )
        gate = PolicyGate(LocalPolicies())
        try:
            gate.require(
                ContextEvent(requester.user_id, "read_through", "team_broker", resource_id=resource_id),
                identity=requester,
                resource=resource,
                workspace=workspace,
            )
        except PolicyError as exc:
            self._audit("read_through_slice", requester.user_id, resource_id, "deny", str(exc), {"nonce": nonce, "operation": operation})
            return {"status": "needs_permission", "resource_id": resource_id, "reason": str(exc)}
        risks = central_risk_flags(resource)
        if operation != "summary" and blocks_full_read_for_risks(risks):
            reason = risk_reason("central_risk_requires_owner_confirmation", risks)
            self._audit("read_through_slice", requester.user_id, resource_id, "deny", reason, {"nonce": nonce, "operation": operation, "risk_flags": risks})
            return {"status": "needs_permission", "resource_id": resource_id, "operation": operation, "reason": reason}
        return snapshot_slice_fallback(resource, "reference_only", operation)

    def _artifact_owner_read_capability(
        self,
        endpoint: dict[str, Any],
        resource: ResourceManifest,
        requester: Identity,
        operation: str,
        request: dict[str, Any],
        nonce: str,
    ) -> dict[str, Any]:
        metadata = resource.source.metadata
        endpoint_id = str(endpoint.get("endpoint_id", ""))
        endpoint_token = str(endpoint.get("token", ""))
        canonical_resource_id = str(
            metadata.get("canonical_resource_id", "")
        )
        canonical_view_id = str(metadata.get("canonical_view_id", ""))
        canonical_view_revision = int(
            metadata.get("canonical_view_revision", 0) or 0
        )
        artifact_view_id = str(metadata.get("artifact_view_id", ""))
        artifact_view_revision = int(
            metadata.get("artifact_view_revision", 0) or 0
        )
        route_scope = str(metadata.get("route_scope", ""))
        local_artifact_id = str(metadata.get("local_artifact_id", ""))
        binding_id = str(metadata.get("binding_id", ""))
        full_content_digest = str(metadata.get("full_version_digest", ""))
        governed_scope_ref = str(
            metadata.get("governed_view_scope_ref", "")
        )
        grant_scope_ref = str(metadata.get("grant_scope_ref", ""))
        acl_version = str(metadata.get("grant_acl_version", ""))
        scope_lifecycle_epoch = int(
            metadata.get("grant_scope_lifecycle_epoch", 0) or 0
        )
        artifact_grant_id = str(metadata.get("artifact_grant_id", ""))
        artifact_grant_revision = int(
            metadata.get("artifact_grant_revision", 0) or 0
        )
        try:
            record_revision = int(metadata.get("artifact_record_revision", 0) or 0)
        except (TypeError, ValueError) as exc:
            raise ValueError("owner_read_capability_artifact_revision_required") from exc
        if (
            metadata.get("identity_kind") != "local_artifact"
            or not canonical_resource_id.startswith("cart_")
            or not canonical_view_id.startswith("cview_")
            or canonical_view_revision < 1
            or not artifact_view_id.startswith("aview_")
            or artifact_view_revision < 1
            or not route_scope
            or resource.resource_id != canonical_view_id
            or not local_artifact_id
            or record_revision <= 0
            or not binding_id
            or not full_content_digest.startswith("sha256:")
            or resource.source.last_known_hash != full_content_digest
        ):
            raise ValueError("owner_read_capability_exact_artifact_binding_required")
        if (
            not endpoint_id
            or not endpoint_token
            or endpoint_id != resource.source.owner_endpoint_id
            or str(endpoint.get("owner_user_id", "")) != resource.owner_user_id
        ):
            raise ValueError("owner_read_capability_owner_endpoint_mismatch")
        if (
            not requester.user_id
            or not requester.local_device_id
            or not requester.team_id
        ):
            raise ValueError("owner_read_capability_requester_principal_required")
        if (
            operation not in OWNER_READ_OPERATIONS
            or not governed_scope_ref
            or not grant_scope_ref
            or not acl_version
            or scope_lifecycle_epoch < 1
            or not artifact_grant_id
            or artifact_grant_revision < 1
            or not nonce
        ):
            raise ValueError("owner_read_capability_governed_scope_required")
        issued_at = int(time.time())
        capability: dict[str, Any] = {
            "schema_version": OWNER_READ_CAPABILITY_SCHEMA,
            "issuer": "team_broker",
            "issuer_endpoint_id": endpoint_id,
            "audience_endpoint_id": endpoint_id,
            "canonical_resource_id": canonical_resource_id,
            "canonical_view_id": canonical_view_id,
            "canonical_view_revision": canonical_view_revision,
            "artifact_view_id": artifact_view_id,
            "artifact_view_revision": artifact_view_revision,
            "route_scope": route_scope,
            "local_artifact_id": local_artifact_id,
            "artifact_record_revision": record_revision,
            "binding_id": binding_id,
            "full_content_digest": full_content_digest,
            "requester_user_id": requester.user_id,
            "requester_endpoint_id": requester.local_device_id,
            "requester_team_id": requester.team_id,
            "operation": operation,
            "governed_scope_ref": governed_scope_ref,
            "grant_scope_ref": grant_scope_ref,
            "acl_version": int(acl_version),
            "scope_lifecycle_epoch": scope_lifecycle_epoch,
            "artifact_grant_id": artifact_grant_id,
            "artifact_grant_revision": artifact_grant_revision,
            "nonce": nonce,
            "issued_at_epoch": issued_at,
            "expires_at_epoch": issued_at + OWNER_READ_CAPABILITY_TTL_SECONDS,
            "request_hash": owner_read_payload_hash(request),
        }
        capability["signature"] = sign_owner_read_capability(capability, endpoint_token)
        return capability

    def owner_endpoint_availability(
        self,
        endpoint_id: str,
        owner_user_id: str,
    ) -> dict[str, Any]:
        endpoint = self._endpoint(endpoint_id)
        if endpoint is None:
            return {"available": False, "reason": "owner_endpoint_missing"}
        if str(endpoint.get("owner_user_id", "")) != owner_user_id:
            return {"available": False, "reason": "owner_endpoint_owner_mismatch"}
        if endpoint.get("status") != "online" or not endpoint.get("url"):
            return {"available": False, "reason": "owner_endpoint_offline"}
        if not endpoint.get("token"):
            return {"available": False, "reason": "owner_endpoint_credential_missing"}
        return {"available": True, "reason": "owner_endpoint_online"}

    def _endpoint(self, endpoint_id: str) -> dict[str, Any] | None:
        data = self.store.read_json(self.paths.owner_endpoints, {"endpoints": {}})
        return data.get("endpoints", {}).get(endpoint_id)

    def _audit(self, action: str, actor: str, resource_id: str, decision: str, reason: str, payload: dict[str, Any] | None = None) -> None:
        AuditLog(self.paths).record(
            "team_broker",
            actor_user_id=actor,
            action=action,
            decision=decision,
            reason=reason,
            resource_id=resource_id,
            payload=payload or {},
            target=self.paths.team_audit,
        )


def owner_read_payload_hash(payload: dict[str, Any]) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "sha256:" + hashlib.sha256(encoded).hexdigest()


def sign_owner_read_capability(capability: dict[str, Any], token: str) -> str:
    unsigned = {key: value for key, value in capability.items() if key != "signature"}
    encoded = json.dumps(
        unsigned,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return "hmac-sha256:" + hmac.new(token.encode("utf-8"), encoded, hashlib.sha256).hexdigest()



def snapshot_fallback(resource: ResourceManifest, reason: str, load_mode: str) -> ReadResult:
    policy = resource.content_strategy.snapshot_policy
    risks = central_risk_flags(resource)
    if blocks_snapshot_for_risks(risks):
        return ReadResult(
            "owner_offline",
            resource.resource_id,
            reason=risk_reason(f"{reason};snapshot_disabled_by_central_risk", risks),
            loaded_mode=load_mode,
        )
    if policy in {"summary_only", "approved_excerpt", "full_snapshot"} and resource.content_index.summary:
        return ReadResult(
            "summary_only",
            resource.resource_id,
            content=resource.content_index.summary,
            content_hash=resource.source.last_known_hash,
            loaded_mode="summary_snapshot",
            reason=f"{reason};snapshot_fallback",
            source_boundary="central_resources_authorized_summary_snapshot",
        )
    return ReadResult("owner_offline", resource.resource_id, reason=reason, loaded_mode=load_mode)


def snapshot_slice_fallback(resource: ResourceManifest, reason: str, operation: str) -> dict[str, Any]:
    policy = resource.content_strategy.snapshot_policy
    risks = central_risk_flags(resource)
    if blocks_snapshot_for_risks(risks):
        return {
            "status": "owner_offline",
            "resource_id": resource.resource_id,
            "operation": operation,
            "reason": risk_reason(f"{reason};snapshot_disabled_by_central_risk", risks),
        }
    if policy in {"summary_only", "approved_excerpt", "full_snapshot"} and resource.content_index.summary:
        return {
            "status": "summary_only",
            "resource_id": resource.resource_id,
            "operation": operation,
            "content": resource.content_index.summary,
            "content_hash": resource.source.last_known_hash,
            "loaded_mode": "summary_snapshot",
            "reason": f"{reason};snapshot_fallback;requested_{operation}_unavailable",
            "source_boundary": "central_resources_authorized_summary_snapshot",
        }
    return {"status": "owner_offline", "resource_id": resource.resource_id, "operation": operation, "reason": reason}
