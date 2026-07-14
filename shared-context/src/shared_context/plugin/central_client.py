from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contracts.http_client import get_json, post_json
from ..contracts.models import GeneratedContentRevision, Identity, MaintenanceJob, ProjectRecord, ReadResult, ResourceManifest
from ..contracts.serde import manifest_from_dict, project_from_dict, read_result_from_dict
from ..contracts.utils import make_id, to_plain

class HttpTeamBrokerClient:
    def __init__(self, base_url: str, token: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token

    def health(self, timeout: float = 1.5) -> dict[str, Any]:
        try:
            return get_json(self.base_url + "/health", token=self.token, timeout=timeout)
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "url": self.base_url}

    def register_owner_endpoint(
        self,
        endpoint_id: str,
        owner_user_id: str,
        ctx_home: Path,
        status: str = "online",
        url: str = "",
        token: str = "",
    ) -> None:
        try:
            post_json(
                self.base_url + "/owner-endpoints/register",
                {
                    "endpoint_id": endpoint_id,
                    "owner_user_id": owner_user_id,
                    "ctx_home": str(ctx_home.resolve()),
                    "status": status,
                    "url": url,
                    "token": token,
                },
                token=self.token,
            )
        except Exception:
            return None

    def set_owner_endpoint_status(self, endpoint_id: str, status: str) -> None:
        try:
            post_json(
                self.base_url + "/owner-endpoints/status",
                {"endpoint_id": endpoint_id, "status": status},
                token=self.token,
            )
        except Exception:
            return None

    def publish_resource(self, resource: ResourceManifest, actor: Identity) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/resources/publish",
                {"resource": to_plain(resource), "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "resource_id": resource.resource_id}

    def publish_generated_resource(
        self,
        resource: ResourceManifest,
        revision: GeneratedContentRevision,
        actor: Identity,
    ) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/generated-resources/publish",
                {"resource": to_plain(resource), "revision": to_plain(revision), "actor": to_plain(actor)},
                token=self.token,
                timeout=max(30.0, maintenance_run_timeout_seconds(1)),
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "resource_id": resource.resource_id}

    def read_generated_content(
        self,
        resource_id: str,
        requester: Identity,
        load_mode: str = "full_text",
        revision: int = 0,
        workspace=None,
    ) -> ReadResult:
        try:
            payload = post_json(
                self.base_url + "/generated-resources/read",
                {
                    "resource_id": resource_id,
                    "requester": to_plain(requester),
                    "workspace": to_plain(workspace) if workspace else None,
                    "load_mode": load_mode,
                    "revision": revision,
                },
                token=self.token,
            )
        except Exception as exc:
            return ReadResult("owner_offline", resource_id, reason=f"broker_http_unavailable:{type(exc).__name__}", loaded_mode=load_mode)
        return read_result_from_dict(payload, fallback_resource_id=resource_id)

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
        try:
            return post_json(
                self.base_url + "/generated-resources/read-slice",
                {
                    "resource_id": resource_id,
                    "requester": to_plain(requester),
                    "workspace": to_plain(workspace) if workspace else None,
                    "operation": operation,
                    "query": query,
                    "start_line": start_line,
                    "line_count": line_count,
                    "max_results": max_results,
                    "revision": revision,
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "owner_offline", "resource_id": resource_id, "operation": operation, "reason": f"broker_http_unavailable:{type(exc).__name__}"}

    def list_generated_revisions(self, resource_id: str, requester: Identity, workspace=None) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/generated-resources/revisions",
                {
                    "resource_id": resource_id,
                    "requester": to_plain(requester),
                    "workspace": to_plain(workspace) if workspace else None,
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "owner_offline", "resource_id": resource_id, "reason": f"broker_http_unavailable:{type(exc).__name__}"}

    def revoke_resource(self, resource_id: str, actor: Identity) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/resources/revoke",
                {"resource_id": resource_id, "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "resource_id": resource_id}

    def search_resources(
        self,
        identity: Identity,
        workspace=None,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        rerank: str = "auto",
    ) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/resources/search",
                {
                    "identity": to_plain(identity),
                    "workspace": to_plain(workspace) if workspace else None,
                    "query": query,
                    "scope": scope,
                    "limit": limit,
                    "rerank": rerank,
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "resources": []}

    def get_resource(self, resource_id: str, identity: Identity, workspace=None) -> ResourceManifest | None:
        try:
            payload = post_json(
                self.base_url + "/resources/get",
                {"resource_id": resource_id, "identity": to_plain(identity), "workspace": to_plain(workspace) if workspace else None},
                token=self.token,
            )
        except Exception:
            return None
        if payload.get("status") != "ok":
            return None
        return manifest_from_dict(payload.get("resource", {}))

    def search_meta(self, identity: Identity, workspace=None) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/resources/search-meta",
                {"identity": to_plain(identity), "workspace": to_plain(workspace) if workspace else None},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}"}

    def inspect_user_context(self, target_user_id: str, identity: Identity, workspace=None, limit: int = 20) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/users/inspect",
                {
                    "target_user_id": target_user_id,
                    "identity": to_plain(identity),
                    "workspace": to_plain(workspace) if workspace else None,
                    "limit": limit,
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "target_user_id": target_user_id}

    def upsert_project(self, project: ProjectRecord, actor: Identity) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/projects/upsert",
                {"project": to_plain(project), "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "project_id": project.project_id}

    def list_projects(self) -> list[ProjectRecord]:
        try:
            payload = post_json(self.base_url + "/projects/list", {}, token=self.token)
        except Exception:
            return []
        return [project_from_dict(item) for item in payload.get("projects", [])]

    def set_project_maintainers(
        self,
        project_id: str,
        maintainer_user_ids: list[str],
        actor: Identity,
        display_name: str = "",
        create_if_missing: bool = False,
    ) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/projects/maintainers/set",
                {
                    "project_id": project_id,
                    "maintainer_user_ids": maintainer_user_ids,
                    "actor": to_plain(actor),
                    "display_name": display_name,
                    "create_if_missing": create_if_missing,
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "project_id": project_id}

    def add_project_official_resource(self, project_id: str, resource_id: str, actor: Identity) -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/projects/official-resources/add",
                {"project_id": project_id, "resource_id": resource_id, "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "project_id": project_id, "resource_id": resource_id}

    def enqueue_maintenance_job(self, job: MaintenanceJob, actor_user_id: str = "") -> dict[str, Any]:
        try:
            return post_json(
                self.base_url + "/maintenance/enqueue",
                {"job": to_plain(job), "actor_user_id": actor_user_id},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "job_id": job.job_id}

    def run_maintenance_jobs(self, limit: int = 20, actor_user_id: str = "central_steward") -> dict[str, Any]:
        try:
            request_timeout = maintenance_run_timeout_seconds(limit)
            return post_json(
                self.base_url + "/maintenance/run",
                {"limit": limit, "actor_user_id": actor_user_id},
                token=self.token,
                timeout=request_timeout,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}"}

    def read_through(
        self,
        resource_id: str,
        requester: Identity,
        load_mode: str = "full_text",
        workspace=None,
        nonce: str | None = None,
    ) -> ReadResult:
        try:
            payload = post_json(
                self.base_url + "/read-through",
                {
                    "resource_id": resource_id,
                    "requester": to_plain(requester),
                    "workspace": to_plain(workspace) if workspace else None,
                    "load_mode": load_mode,
                    "nonce": nonce or make_id("nonce"),
                },
                token=self.token,
            )
        except Exception as exc:
            return ReadResult("owner_offline", resource_id, reason=f"broker_http_unavailable:{type(exc).__name__}", loaded_mode=load_mode)
        return read_result_from_dict(payload, fallback_resource_id=resource_id)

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
        try:
            return post_json(
                self.base_url + "/read-through-slice",
                {
                    "resource_id": resource_id,
                    "requester": to_plain(requester),
                    "workspace": to_plain(workspace) if workspace else None,
                    "operation": operation,
                    "query": query,
                    "start_line": start_line,
                    "line_count": line_count,
                    "max_results": max_results,
                    "nonce": nonce or make_id("nonce"),
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "owner_offline", "resource_id": resource_id, "reason": f"broker_http_unavailable:{type(exc).__name__}"}



class DisabledTeamClient:
    """Plugin-side null adapter used when no central broker URL is configured."""

    def health(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def register_owner_endpoint(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def set_owner_endpoint_status(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def publish_resource(self, resource: ResourceManifest, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resource_id": resource.resource_id}

    def publish_generated_resource(self, resource: ResourceManifest, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resource_id": resource.resource_id}

    def read_generated_content(self, resource_id: str, _requester: Identity, load_mode: str = "full_text", **_kwargs: Any) -> ReadResult:
        return ReadResult("owner_offline", resource_id, reason="central_broker_url_required", loaded_mode=load_mode)

    def read_generated_content_slice(self, resource_id: str, *_args: Any, operation: str = "summary", **_kwargs: Any) -> dict[str, Any]:
        return {"status": "owner_offline", "resource_id": resource_id, "operation": operation, "reason": "central_broker_url_required"}

    def list_generated_revisions(self, resource_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "owner_offline", "resource_id": resource_id, "reason": "central_broker_url_required"}

    def revoke_resource(self, resource_id: str, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resource_id": resource_id}

    def search_resources(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resources": []}

    def get_resource(self, *_args: Any, **_kwargs: Any) -> ResourceManifest | None:
        return None

    def search_meta(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def inspect_user_context(self, target_user_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "target_user_id": target_user_id}

    def upsert_project(self, project: ProjectRecord, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project.project_id}

    def list_projects(self) -> list[ProjectRecord]:
        return []

    def set_project_maintainers(self, project_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project_id}

    def add_project_official_resource(self, project_id: str, resource_id: str, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project_id, "resource_id": resource_id}

    def enqueue_maintenance_job(self, job: MaintenanceJob, _actor_user_id: str = "") -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "job_id": job.job_id}

    def run_maintenance_jobs(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def read_through(self, resource_id: str, _requester: Identity, load_mode: str = "full_text", workspace=None, nonce: str | None = None) -> ReadResult:
        return ReadResult("owner_offline", resource_id, reason="central_broker_url_required", loaded_mode=load_mode)

    def read_through_slice(self, resource_id: str, *_args: Any, operation: str = "summary", **_kwargs: Any) -> dict[str, Any]:
        return {"status": "owner_offline", "resource_id": resource_id, "operation": operation, "reason": "central_broker_url_required"}


def maintenance_run_timeout_seconds(limit: int) -> float:
    return max(60.0, min(1800.0, 60.0 * max(1, int(limit or 1))))
