from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from ..contracts.audit import AuditLog
from ..contracts.http_client import post_json
from ..contracts.identity import validate_user_id
from ..contracts.models import (
    ContextEvent,
    GeneratedContentRevision,
    Identity,
    LocalPolicies,
    MaintenanceJob,
    ProjectRecord,
    ReadResult,
    ResourceManifest,
)
from ..contracts.paths import ContextPaths
from ..contracts.policy import PolicyError, PolicyGate, can_discover
from ..contracts.risk import blocks_full_read_for_risks, blocks_snapshot_for_risks, central_risk_flags, risk_reason
from ..contracts.serde import read_result_from_dict
from ..contracts.storage import JsonStore
from ..contracts.utils import make_id, now_iso, to_plain
from .registry import CentralRegistry, split_ids, string_list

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
        ctx_home: Path,
        status: str = "online",
        url: str = "",
        token: str = "",
    ) -> None:
        data = self.store.read_json(self.paths.owner_endpoints, {"endpoints": {}})
        endpoints = data.get("endpoints", {})
        endpoints[endpoint_id] = {
            "endpoint_id": endpoint_id,
            "owner_user_id": owner_user_id,
            "ctx_home": str(ctx_home.resolve()),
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
        canonical_resource_id = str(result.get("canonical_resource_id") or result.get("resource_id") or resource.resource_id)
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

    def publish_generated_resource(
        self,
        resource: ResourceManifest,
        revision: GeneratedContentRevision,
        actor: Identity,
    ) -> dict[str, Any]:
        """Submit a local Design Change Proposal without widening its ACL."""
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "persist_generated_content",
                    "team_broker",
                    resource_id=resource.resource_id,
                ),
                identity=actor,
                resource=resource,
            )
            if resource.source.metadata.get("submission_mode") != "design_change_proposal":
                raise ValueError("design_change_proposal_mode_required")
            result = self.registry.submit_design_change_proposal(resource, revision, actor)
        except (PolicyError, PermissionError) as exc:
            self._audit(
                "persist_generated_content",
                actor.user_id,
                resource.resource_id,
                "deny",
                str(exc),
                {"revision": revision.revision},
            )
            return {"status": "forbidden", "resource_id": resource.resource_id, "reason": str(exc)}
        except ValueError as exc:
            reason = str(exc)
            self._audit(
                "persist_generated_content",
                actor.user_id,
                resource.resource_id,
                "deny",
                reason,
                {"revision": revision.revision},
            )
            return {"status": "conflict", "resource_id": resource.resource_id, "reason": reason}
        self._audit(
            "persist_generated_content",
            actor.user_id,
            resource.resource_id,
            "allow",
            str(result.get("publish_action", "proposal_queued")),
            {"revision": revision.revision, "content_hash": revision.content_hash},
        )
        return to_plain(result)

    def read_generated_content(
        self,
        resource_id: str,
        requester: Identity,
        load_mode: str = "full_text",
        revision: int = 0,
        workspace=None,
    ) -> ReadResult:
        resource, denied_result = self._authorize_generated_read(
            resource_id, requester, workspace, operation=load_mode
        )
        if denied_result is not None:
            return ReadResult(
                denied_result.get("status", "needs_permission"),  # type: ignore[arg-type]
                resource_id,
                reason=str(denied_result.get("reason", "needs_permission")),
                loaded_mode=load_mode,
            )
        assert resource is not None
        if load_mode == "summary":
            result = ReadResult(
                "readable_now",
                resource_id,
                content=resource.content_index.summary,
                content_hash=resource.source.last_known_hash,
                loaded_mode="summary",
                source_boundary="central_generated_content",
            )
        elif load_mode != "full_text":
            result = ReadResult("forbidden", resource_id, reason="unsupported_load_mode", loaded_mode=load_mode)
        else:
            saved = self.registry.read_generated_revision(resource_id, revision=revision)
            if saved is None:
                result = ReadResult("missing", resource_id, reason="generated_revision_not_found", loaded_mode=load_mode)
            else:
                result = ReadResult(
                    "readable_now",
                    resource_id,
                    content=saved.content,
                    content_hash=saved.content_hash,
                    loaded_mode="full_text",
                    source_boundary="central_generated_content",
                )
        self._audit(
            "read_generated_content",
            requester.user_id,
            resource_id,
            "allow" if result.status == "readable_now" else "deny",
            result.reason or result.status,
            {"revision": revision, "load_mode": load_mode},
        )
        return result

    def read_generated_content_slice(
        self,
        resource_id: str,
        requester: Identity,
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        revision: int = 0,
        workspace=None,
    ) -> dict[str, Any]:
        operation = (operation or "summary").strip().lower()
        if operation not in {"summary", "search", "line_range", "full_text"}:
            return {"status": "forbidden", "resource_id": resource_id, "operation": operation, "reason": "unsupported_operation"}
        resource, denied_result = self._authorize_generated_read(resource_id, requester, workspace, operation=operation)
        if denied_result is not None:
            return denied_result
        assert resource is not None
        if operation == "summary":
            result = {
                "status": "readable_now",
                "resource_id": resource_id,
                "operation": operation,
                "loaded_mode": "summary",
                "content": resource.content_index.summary,
                "content_hash": resource.source.last_known_hash,
                "revision": int(resource.source.metadata.get("revision", 0) or 0),
                "source_boundary": "central_generated_content",
                "does_not_expose_path": True,
            }
        else:
            saved = self.registry.read_generated_revision(resource_id, revision=revision)
            if saved is None:
                result = {"status": "missing", "resource_id": resource_id, "operation": operation, "reason": "generated_revision_not_found"}
            else:
                result = generated_content_slice(saved, operation, query, start_line, line_count, max_results)
        self._audit(
            "read_generated_content_slice",
            requester.user_id,
            resource_id,
            "allow" if result.get("status") == "readable_now" else "deny",
            str(result.get("reason") or result.get("status") or ""),
            {"operation": operation, "revision": revision},
        )
        return result

    def list_generated_revisions(self, resource_id: str, requester: Identity, workspace=None) -> dict[str, Any]:
        resource, denied_result = self._authorize_generated_read(resource_id, requester, workspace, operation="revisions")
        if denied_result is not None:
            return denied_result
        assert resource is not None
        revisions = self.registry.list_generated_revisions(resource_id)
        return {
            "status": "ok",
            "resource_id": resource_id,
            "latest_revision": int(resource.source.metadata.get("revision", 0) or 0),
            "revisions": revisions,
            "snapshot_retention": "latest_and_previous",
            "full_historical_bodies_stored": False,
        }

    def _authorize_generated_read(
        self,
        resource_id: str,
        requester: Identity,
        workspace,
        operation: str,
    ) -> tuple[ResourceManifest | None, dict[str, Any] | None]:
        resource = self.find_resource(resource_id)
        if resource is None:
            return None, {"status": "missing", "resource_id": resource_id, "operation": operation, "reason": "resource_not_found"}
        if resource.resource_type != "design_evolution" or resource.source.source_type != "generated_route_asset":
            return None, {"status": "forbidden", "resource_id": resource_id, "operation": operation, "reason": "not_generated_route_asset"}
        if resource.source.metadata.get("binding_status") != "bound":
            return None, {"status": "forbidden", "resource_id": resource_id, "operation": operation, "reason": "design_object_not_bound"}
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(requester.user_id, "read_pack", "team_broker", resource_id=resource_id),
                identity=requester,
                resource=resource,
                workspace=workspace,
            )
        except PolicyError as exc:
            self._audit("read_generated_content", requester.user_id, resource_id, "deny", str(exc), {"operation": operation})
            return None, {"status": "needs_permission", "resource_id": resource_id, "operation": operation, "reason": str(exc)}
        risks = central_risk_flags(resource)
        if operation not in {"summary", "revisions"} and blocks_full_read_for_risks(risks):
            reason = risk_reason("central_risk_requires_owner_confirmation", risks)
            return None, {"status": "needs_permission", "resource_id": resource_id, "operation": operation, "reason": reason}
        allowed_modes = set(resource.content_strategy.allowed_load_modes)
        if operation != "revisions" and operation not in allowed_modes:
            return None, {"status": "forbidden", "resource_id": resource_id, "operation": operation, "reason": "operation_not_allowed"}
        return resource, None

    def revoke_resource(self, resource_id: str, actor: Identity) -> dict[str, Any]:
        resources = self.list_resources()
        found = None
        for resource in resources:
            if resource.resource_id == resource_id:
                found = resource
                break
        if found is None:
            return {"status": "not_found", "resource_id": resource_id}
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
        resource = self.registry.find_resource(resource_id)
        if resource is None or resource.status == "revoked":
            return {"status": "not_found", "resource_id": resource_id}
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

    def read_through(
        self,
        resource_id: str,
        requester: Identity,
        load_mode: str = "full_text",
        workspace=None,
        nonce: str | None = None,
    ) -> ReadResult:
        resource = self.find_resource(resource_id)
        if resource is None:
            return ReadResult("missing", resource_id, reason="resource_not_found", loaded_mode=load_mode)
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
        endpoint_id = resource.source.owner_endpoint_id
        endpoint = self._endpoint(endpoint_id)
        if endpoint is None or endpoint.get("status") != "online":
            self._audit("read_through", requester.user_id, resource_id, "deny", "owner_offline", {"nonce": nonce})
            return snapshot_fallback(resource, "owner_offline", load_mode)
        if endpoint.get("url"):
            result = self._read_through_http(endpoint, resource_id, requester.user_id, load_mode, nonce or make_id("nonce"))
            self._audit(
                "read_through",
                requester.user_id,
                resource_id,
                "allow" if result.status == "readable_now" else "deny",
                result.reason or result.status,
                {"nonce": nonce, "loaded_mode": result.loaded_mode, "transport": "http"},
            )
            if result.status == "owner_offline":
                return snapshot_fallback(resource, result.reason or "owner_offline", load_mode)
            return self._verify_hash(resource, result)
        self._audit(
            "read_through",
            requester.user_id,
            resource_id,
            "deny",
            "owner_endpoint_url_missing",
            {"nonce": nonce},
        )
        return snapshot_fallback(resource, "owner_endpoint_url_missing", load_mode)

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
        resource = self.find_resource(resource_id)
        if resource is None:
            return {"status": "missing", "resource_id": resource_id, "reason": "resource_not_found"}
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
        endpoint_id = resource.source.owner_endpoint_id
        endpoint = self._endpoint(endpoint_id)
        if endpoint is None or endpoint.get("status") != "online":
            self._audit("read_through_slice", requester.user_id, resource_id, "deny", "owner_offline", {"nonce": nonce, "operation": operation})
            return snapshot_slice_fallback(resource, "owner_offline", operation)
        if endpoint.get("url"):
            result = self._read_through_slice_http(
                endpoint,
                resource_id,
                requester.user_id,
                operation,
                query,
                start_line,
                line_count,
                max_results,
                nonce or make_id("nonce"),
            )
            self._audit(
                "read_through_slice",
                requester.user_id,
                resource_id,
                "allow" if result.get("status") == "readable_now" else "deny",
                str(result.get("reason") or result.get("status") or ""),
                {"nonce": nonce, "operation": operation, "loaded_mode": result.get("loaded_mode", ""), "transport": "http"},
            )
            expected = resource.source.last_known_hash
            if result.get("status") == "readable_now" and expected and result.get("content_hash") and expected != result.get("content_hash"):
                result["reason"] = "hash_changed_since_manifest"
            return result
        self._audit("read_through_slice", requester.user_id, resource_id, "deny", "owner_endpoint_url_missing", {"nonce": nonce, "operation": operation})
        return snapshot_slice_fallback(resource, "owner_endpoint_url_missing", operation)

    def _read_through_http(self, endpoint: dict[str, Any], resource_id: str, requester_user_id: str, load_mode: str, nonce: str) -> ReadResult:
        try:
            payload = post_json(
                endpoint["url"].rstrip("/") + "/owner/read",
                {
                    "resource_id": resource_id,
                    "requester_user_id": requester_user_id,
                    "load_mode": load_mode,
                    "nonce": nonce,
                },
                token=endpoint.get("token", ""),
                timeout=10.0,
            )
        except Exception as exc:
            return ReadResult("owner_offline", resource_id, reason=f"owner_http_unavailable:{type(exc).__name__}", loaded_mode=load_mode)
        return read_result_from_dict(payload, fallback_resource_id=resource_id)

    def _read_through_slice_http(
        self,
        endpoint: dict[str, Any],
        resource_id: str,
        requester_user_id: str,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
        nonce: str,
    ) -> dict[str, Any]:
        try:
            return post_json(
                endpoint["url"].rstrip("/") + "/owner/read-slice",
                {
                    "resource_id": resource_id,
                    "requester_user_id": requester_user_id,
                    "operation": operation,
                    "query": query,
                    "start_line": start_line,
                    "line_count": line_count,
                    "max_results": max_results,
                    "nonce": nonce,
                },
                token=endpoint.get("token", ""),
                timeout=10.0,
            )
        except Exception as exc:
            return {"status": "owner_offline", "resource_id": resource_id, "reason": f"owner_http_unavailable:{type(exc).__name__}"}

    def _verify_hash(self, resource: ResourceManifest, result: ReadResult) -> ReadResult:
        if result.status != "readable_now":
            return result
        expected = resource.source.last_known_hash
        if expected and result.content_hash and expected != result.content_hash:
            result.reason = "hash_changed_since_manifest"
        return result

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


def generated_content_slice(
    revision: GeneratedContentRevision,
    operation: str,
    query: str,
    start_line: int,
    line_count: int,
    max_results: int,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "readable_now",
        "resource_id": revision.resource_id,
        "operation": operation,
        "content_hash": revision.content_hash,
        "revision": revision.revision,
        "source_boundary": "central_generated_content",
        "does_not_expose_path": True,
    }
    if operation == "full_text":
        return {**base, "loaded_mode": "full_text", "content": revision.content}
    lines = revision.content.splitlines()
    if operation == "line_range":
        start = max(1, int(start_line or 1))
        count = min(500, max(1, int(line_count or 80)))
        end = min(len(lines), start + count - 1)
        selected = [{"line_number": number, "text": lines[number - 1]} for number in range(start, end + 1)]
        return {
            **base,
            "loaded_mode": "line_range",
            "start_line": start,
            "end_line": end,
            "line_count": len(selected),
            "lines": selected,
            "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in selected),
        }
    needle = query.strip()
    if not needle:
        return {**base, "status": "forbidden", "reason": "query_required"}
    max_hits = min(50, max(1, int(max_results or 20)))
    lowered = needle.casefold()
    matches: list[dict[str, Any]] = []
    for index, line in enumerate(lines, start=1):
        if lowered in line.casefold():
            before = lines[index - 2] if index > 1 else ""
            after = lines[index] if index < len(lines) else ""
            matches.append({"line_number": index, "text": line, "before": before, "after": after})
            if len(matches) >= max_hits:
                break
    return {
        **base,
        "loaded_mode": "search",
        "query": needle,
        "matches": matches,
        "match_count": len(matches),
        "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in matches),
    }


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
