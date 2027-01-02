from __future__ import annotations

import json
import time
from http.client import HTTPConnection, HTTPSConnection
from pathlib import Path
from typing import Any, Mapping
from urllib.error import HTTPError
from urllib.parse import urlsplit

from ..contracts.auth import bearer_header
from ..contracts.broker_runtime import (
    BROKER_HEALTH_HTTP_TIMEOUT_SECONDS,
    BROKER_LLM_DOCTOR_LIVE_HTTP_TIMEOUT_SECONDS,
    BROKER_LLM_DOCTOR_STATIC_HTTP_TIMEOUT_SECONDS,
)
from ..contracts.design_subject_resolution import (
    DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA,
    validate_design_subject_resolution_response,
)
from ..contracts.governance import AuthenticatedPrincipal
from ..contracts.http_client import (
    ServiceHTTPConnection,
    ServiceHTTPSConnection,
    current_request_budget,
    get_json,
    post_json,
)
from ..contracts.models import Identity, ProjectRecord, ReadResult, ResourceManifest
from ..contracts.serde import manifest_from_dict, project_from_dict, read_result_from_dict
from ..contracts.utils import make_id, to_plain
from ..contracts.work_media import MEDIA_CHUNK_BYTES, MEDIA_DOWNLOAD_PATH, MEDIA_HANDOFF_PATH, receive_media
from ..contracts.conflict_review import (
    CONFLICT_CHECK_PATH,
    CONFLICT_PRESENCE_CLEAR_PATH,
    CONFLICT_PRESENCE_HEARTBEAT_PATH,
    CONFLICT_PRESENCE_SYNC_PATH,
    CONFLICT_REVIEWS_CREATE_PATH,
    CONFLICT_REVIEWS_PENDING_PATH,
    CONFLICT_REVIEWS_RESPOND_PATH,
    CONFLICT_REVIEWS_STATUS_PATH,
)

class BrokerHttpError(RuntimeError):
    def __init__(self, status_code: int, reason: str, payload: dict[str, Any] | None = None):
        super().__init__(reason or f"broker_http_{status_code}")
        self.status_code = int(status_code)
        self.reason = str(reason or f"broker_http_{status_code}")
        self.payload = dict(payload or {})


class HttpTeamBrokerClient:
    def __init__(self, base_url: str, token: str = ""):
        self.base_url = base_url.rstrip("/")
        self.token = token
        self.endpoint_id = ""
        self.endpoint_secret = ""
        self.authenticated_user_id = ""
        self.authenticated_team_id = ""

    def bind_endpoint_principal(
        self,
        endpoint_id: str,
        endpoint_secret: str,
        user_id: str,
        team_id: str,
    ) -> None:
        if not endpoint_id or not endpoint_secret or not user_id or not team_id:
            raise ValueError("central_endpoint_principal_incomplete")
        self.endpoint_id = endpoint_id
        self.endpoint_secret = endpoint_secret
        self.authenticated_user_id = user_id
        self.authenticated_team_id = team_id

    def _principal_headers(self) -> dict[str, str]:
        if not self.endpoint_id or not self.endpoint_secret:
            return {}
        return {
            "X-Shared-Context-Endpoint": self.endpoint_id,
            "X-Shared-Context-Endpoint-Token": self.endpoint_secret,
        }

    def _authenticated_post(
        self,
        url: str,
        payload: dict[str, Any],
        token: str = "",
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        return post_json(
            url,
            payload,
            token=token or self.token,
            timeout=timeout,
            extra_headers=self._principal_headers(),
        )

    def post_route(
        self,
        route: str,
        payload: Mapping[str, Any],
        *,
        timeout: float = 10.0,
    ) -> dict[str, Any]:
        clean_route = "/" + str(route or "").lstrip("/")
        try:
            return self._authenticated_post(
                self.base_url + clean_route,
                dict(payload),
                timeout=timeout,
            )
        except HTTPError as exc:
            body_payload: dict[str, Any] = {}
            reason = ""
            try:
                raw = exc.read(16384)
                parsed = json.loads(raw.decode("utf-8", errors="replace")) if raw else {}
                if isinstance(parsed, dict):
                    body_payload = parsed
                    reason = str(parsed.get("error") or parsed.get("reason") or "")
            except Exception:
                pass
            raise BrokerHttpError(
                getattr(exc, "code", 502),
                reason or f"broker_http_{getattr(exc, 'code', 502)}",
                body_payload,
            ) from exc

    def health(
        self,
        timeout: float = BROKER_HEALTH_HTTP_TIMEOUT_SECONDS,
    ) -> dict[str, Any]:
        try:
            return get_json(self.base_url + "/health", token=self.token, timeout=timeout)
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "url": self.base_url}

    def llm_doctor(
        self,
        *,
        check_connection: bool = False,
        timeout: float | None = None,
    ) -> dict[str, Any]:
        timeout_limit = (
            BROKER_LLM_DOCTOR_LIVE_HTTP_TIMEOUT_SECONDS
            if check_connection
            else BROKER_LLM_DOCTOR_STATIC_HTTP_TIMEOUT_SECONDS
        )
        request_timeout = (
            timeout_limit
            if timeout is None
            else max(0.1, min(float(timeout), timeout_limit))
        )
        try:
            return self._authenticated_post(
                self.base_url + "/doctor/llm",
                {"check_connection": bool(check_connection)},
                timeout=request_timeout,
            )
        except HTTPError as exc:
            return {
                "status": "broker_request_failed",
                "reason": http_error_reason(exc),
                "url": self.base_url,
            }
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "url": self.base_url,
            }

    def register_owner_endpoint(
        self,
        endpoint_id: str,
        owner_user_id: str,
        team_id: str,
        status: str = "online",
        url: str = "",
        token: str = "",
        *,
        confirm_shared_user_id: bool = False,
    ) -> dict[str, Any]:
        self.bind_endpoint_principal(
            endpoint_id,
            token,
            owner_user_id,
            team_id,
        )
        try:
            refreshed = self._authenticated_post(
                self.base_url + "/owner-endpoints/status",
                {
                    "status": status,
                    "url": url,
                    "token": token,
                },
                token=self.token,
            )
            expected_fields = {
                "status",
                "endpoint_id",
                "owner_user_id",
                "team_id",
            }
            if set(refreshed) not in (expected_fields, expected_fields | {"previous_user_id"}):
                return {
                    "status": "endpoint_registration_failed",
                    "reason": "endpoint_status_binding_contract_invalid",
                    "endpoint_id": endpoint_id,
                }
            if (
                refreshed.get("status") != "ok"
                or refreshed.get("endpoint_id") != endpoint_id
                or refreshed.get("team_id") != team_id
            ):
                return {
                    "status": "endpoint_registration_failed",
                    "reason": "endpoint_registration_conflict",
                    "endpoint_id": endpoint_id,
                }
            if refreshed.get("owner_user_id") != owner_user_id:
                canonical = str(refreshed.get("owner_user_id") or "").strip()
                if canonical and str(refreshed.get("previous_user_id") or "").strip() == owner_user_id:
                    self.bind_endpoint_principal(endpoint_id, token, canonical, team_id)
                    return {**refreshed, "canonical_user_id": canonical}
                return {
                    "status": "endpoint_registration_failed",
                    "reason": "endpoint_registration_conflict",
                    "endpoint_id": endpoint_id,
                }
            return refreshed
        except HTTPError as exc:
            reason = http_error_reason(exc)
            if reason != "endpoint_not_registered_or_inactive":
                return {
                    "status": "endpoint_registration_failed",
                    "reason": reason,
                    "endpoint_id": endpoint_id,
                }
        except Exception as exc:
            return {
                "status": "endpoint_registration_failed",
                "reason": f"{type(exc).__name__}:{exc}",
                "endpoint_id": endpoint_id,
            }
        try:
            body: dict[str, Any] = {
                "endpoint_id": endpoint_id,
                "owner_user_id": owner_user_id,
                "team_id": team_id,
                "status": status,
                "url": url,
                "token": token,
            }
            if confirm_shared_user_id:
                body["confirm_shared_user_id"] = True
            result = self._authenticated_post(
                self.base_url + "/owner-endpoints/register",
                body,
                token=self.token,
            )
            return result
        except HTTPError as exc:
            return {
                "status": "endpoint_registration_failed",
                "reason": http_error_reason(exc),
                "endpoint_id": endpoint_id,
            }
        except Exception as exc:
            return {
                "status": "endpoint_registration_failed",
                "reason": f"{type(exc).__name__}:{exc}",
                "endpoint_id": endpoint_id,
            }

    def set_owner_endpoint_status(self, endpoint_id: str, status: str) -> None:
        try:
            self._authenticated_post(
                self.base_url + "/owner-endpoints/status",
                {"status": status},
                token=self.token,
            )
        except Exception:
            return None

    def set_user_distillation_route_permission(
        self,
        enabled: bool,
    ) -> dict[str, Any]:
        if not isinstance(enabled, bool):
            raise ValueError(
                "user_distillation_route_permission_boolean_required"
            )
        return self._authenticated_post(
            self.base_url + "/user-distillation/route-permission/set",
            {"enabled": enabled},
        )

    def user_distillation_route_permission_status(self) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/user-distillation/route-permission/status",
            {},
        )

    def publish_resource(self, resource: ResourceManifest, actor: Identity) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/resources/publish",
                {"resource": to_plain(resource), "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "resource_id": resource.resource_id}

    def revoke_resource(self, resource_id: str, actor: Identity) -> dict[str, Any]:
        try:
            return self._authenticated_post(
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
            return self._authenticated_post(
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

    def resolve_design_subjects(
        self,
        identity: Identity,
        workspace=None,
        *,
        subjects: tuple[str, ...],
    ) -> dict[str, Any]:
        try:
            result = self._authenticated_post(
                self.base_url + "/resources/design-subjects/resolve",
                {
                    "identity": to_plain(identity),
                    "workspace": to_plain(workspace) if workspace else None,
                    "request": {
                        "schema": DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA,
                        "subjects": list(subjects),
                    },
                },
                token=self.token,
            )
            return validate_design_subject_resolution_response(
                result,
                expected_subjects=subjects,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "retryable": True,
            }

    def get_resource(
        self,
        resource_id: str,
        identity: Identity,
        workspace=None,
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> ResourceManifest | None:
        payload = self.get_resource_result(
            resource_id,
            identity,
            workspace,
            exact_selector=exact_selector,
        )
        if payload.get("status") != "ok":
            return None
        return manifest_from_dict(payload.get("resource", {}))

    def get_resource_result(
        self,
        resource_id: str,
        identity: Identity,
        workspace=None,
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/resources/get",
                {
                    "resource_id": resource_id,
                    "identity": to_plain(identity),
                    "workspace": to_plain(workspace) if workspace else None,
                    "exact_selector": dict(exact_selector) if exact_selector else None,
                },
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "resource_id": resource_id,
                "reason": f"{type(exc).__name__}:{exc}",
            }

    def search_meta(self, identity: Identity, workspace=None) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/resources/search-meta",
                {"identity": to_plain(identity), "workspace": to_plain(workspace) if workspace else None},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}"}

    def inspect_user_context(self, target_user_id: str, identity: Identity, workspace=None, limit: int = 20) -> dict[str, Any]:
        try:
            return self._authenticated_post(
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
            return self._authenticated_post(
                self.base_url + "/projects/upsert",
                {"project": to_plain(project), "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "project_id": project.project_id}

    def ensure_workspace_project(
        self,
        *,
        workspace_id: str,
        display_name: str,
        aliases: list[str],
        repo_fingerprints: list[str],
        target_project_id: str = "",
        access_mode: str = "",
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "workspace_id": workspace_id,
            "display_name": display_name,
            "aliases": aliases,
            "repo_fingerprints": repo_fingerprints,
        }
        if target_project_id:
            body["target_project_id"] = target_project_id
        if access_mode:
            body["access_mode"] = access_mode
        try:
            return self._authenticated_post(
                self.base_url + "/projects/ensure-workspace",
                body,
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "project_id": workspace_id,
            }

    def list_managed_projects(self) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/projects/manage/list",
                {},
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "projects": [],
            }

    def update_project(
        self,
        project_id: str,
        *,
        display_name: str | None = None,
        aliases: list[str] | None = None,
        governance_state: str | None = None,
        access_mode: str | None = None,
        allowed_user_ids: list[str] | None = None,
        maintainer_user_ids: list[str] | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"project_id": project_id}
        if display_name is not None:
            body["display_name"] = display_name
        if aliases is not None:
            body["aliases"] = aliases
        if governance_state is not None:
            body["governance_state"] = governance_state
        if access_mode is not None:
            body["access_mode"] = access_mode
        if allowed_user_ids is not None:
            body["allowed_user_ids"] = allowed_user_ids
        if maintainer_user_ids is not None:
            body["maintainer_user_ids"] = maintainer_user_ids
        if status is not None:
            body["status"] = status
        try:
            return self._authenticated_post(
                self.base_url + "/projects/manage/update",
                body,
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "project_id": project_id,
            }

    def merge_projects(
        self,
        source_project_id: str,
        target_project_id: str,
    ) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/projects/manage/merge",
                {
                    "source_project_id": source_project_id,
                    "target_project_id": target_project_id,
                },
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "source_project_id": source_project_id,
                "target_project_id": target_project_id,
            }

    def bind_workspace_to_project(
        self,
        *,
        project_id: str,
        workspace_id: str,
        repo_fingerprints: list[str] | None = None,
        detach_from_project_id: str = "",
    ) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/projects/bind-workspace",
                {
                    "project_id": project_id,
                    "workspace_id": workspace_id,
                    "repo_fingerprints": list(repo_fingerprints or []),
                    "detach_from_project_id": detach_from_project_id,
                },
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "project_id": project_id,
                "workspace_id": workspace_id,
            }

    def list_central_users(self) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/identity/users",
                {},
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "users": [],
            }

    def rename_user_account(
        self,
        old_user_id: str,
        new_user_id: str,
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/identity/rename",
                {
                    "old_user_id": old_user_id,
                    "new_user_id": new_user_id,
                    "dry_run": bool(dry_run),
                },
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "old_user_id": old_user_id,
                "new_user_id": new_user_id,
            }

    def list_projects(self) -> list[ProjectRecord]:
        payload = self._authenticated_post(
            self.base_url + "/projects/list", {}, token=self.token
        )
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
            return self._authenticated_post(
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

    def set_project_members(
        self,
        project_id: str,
        member_user_ids: list[str],
        actor: Identity,
    ) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/projects/members/set",
                {
                    "project_id": project_id,
                    "member_user_ids": member_user_ids,
                    "actor": to_plain(actor),
                },
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "project_id": project_id,
            }

    def set_project_access(
        self,
        project_id: str,
        *,
        access_mode: str,
        allowed_user_ids: list[str],
        actor: Identity,
    ) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/projects/access/set",
                {
                    "project_id": project_id,
                    "access_mode": access_mode,
                    "allowed_user_ids": allowed_user_ids,
                    "actor": to_plain(actor),
                },
                token=self.token,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "project_id": project_id,
            }

    def add_project_official_resource(self, project_id: str, resource_id: str, actor: Identity) -> dict[str, Any]:
        try:
            return self._authenticated_post(
                self.base_url + "/projects/official-resources/add",
                {"project_id": project_id, "resource_id": resource_id, "actor": to_plain(actor)},
                token=self.token,
            )
        except Exception as exc:
            return {"status": "broker_unavailable", "reason": f"{type(exc).__name__}:{exc}", "project_id": project_id, "resource_id": resource_id}

    def read_through(
        self,
        resource_id: str,
        requester: Identity,
        load_mode: str = "full_text",
        workspace=None,
        nonce: str | None = None,
        *,
        expected_canonical_record_revision: int = 0,
        expected_full_content_digest: str = "",
        expected_canonical_view_revision: int = 0,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> ReadResult:
        exact_artifact_version: dict[str, Any] = {}
        if str(resource_id).startswith("cview_"):
            if (
                expected_canonical_record_revision < 1
                or expected_canonical_view_revision < 1
                or not expected_full_content_digest.startswith("sha256:")
            ):
                raise ValueError("artifact_exact_read_version_required")
            exact_artifact_version = {
                "expected_canonical_record_revision": int(
                    expected_canonical_record_revision
                ),
                "expected_full_content_digest": expected_full_content_digest,
                "expected_canonical_view_revision": int(
                    expected_canonical_view_revision
                ),
            }
        try:
            payload = self._authenticated_post(
                self.base_url + "/read-through",
                {
                    "resource_id": resource_id,
                    "requester": to_plain(requester),
                    "workspace": to_plain(workspace) if workspace else None,
                    "load_mode": load_mode,
                    "nonce": nonce or make_id("nonce"),
                    "exact_selector": dict(exact_selector) if exact_selector else None,
                    **exact_artifact_version,
                },
                token=self.token,
            )
        except Exception as exc:
            return ReadResult("owner_offline", resource_id, reason=f"broker_http_unavailable:{type(exc).__name__}", loaded_mode=load_mode)
        if (
            set(payload)
            == {
                "status",
                "resource_id",
                "operation",
                "reason",
                "retryable",
                "retry_after_seconds",
                "indexed_summary_available",
                "next_action",
            }
            and payload.get("status") == "stale"
            and payload.get("resource_id") == resource_id
            and payload.get("operation") == load_mode
            and payload.get("reason")
            == "artifact_source_version_synchronizing"
            and payload.get("retryable") is True
            and isinstance(payload.get("retry_after_seconds"), int)
            and not isinstance(payload.get("retry_after_seconds"), bool)
            and 0 < int(payload["retry_after_seconds"]) <= 60
            and payload.get("indexed_summary_available") is True
            and payload.get("next_action") == "refresh_resource_search"
        ):
            return ReadResult(
                "stale",
                resource_id,
                reason="artifact_source_version_synchronizing",
                loaded_mode=load_mode,
                source_boundary="indexed_summary_while_source_syncs",
            )
        try:
            return read_result_from_dict(
                payload,
                expected_resource_id=resource_id,
            )
        except ValueError as exc:
            return ReadResult(
                "forbidden",
                resource_id,
                reason=f"invalid_broker_read_response:{exc}",
                loaded_mode=load_mode,
            )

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
        *,
        expected_canonical_record_revision: int = 0,
        expected_full_content_digest: str = "",
        expected_canonical_view_revision: int = 0,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        exact_artifact_version: dict[str, Any] = {}
        if str(resource_id).startswith("cview_"):
            if (
                expected_canonical_record_revision < 1
                or expected_canonical_view_revision < 1
                or not expected_full_content_digest.startswith("sha256:")
            ):
                raise ValueError("artifact_exact_read_version_required")
            exact_artifact_version = {
                "expected_canonical_record_revision": int(
                    expected_canonical_record_revision
                ),
                "expected_full_content_digest": expected_full_content_digest,
                "expected_canonical_view_revision": int(
                    expected_canonical_view_revision
                ),
            }
        try:
            return self._authenticated_post(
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
                    "exact_selector": dict(exact_selector) if exact_selector else None,
                    **exact_artifact_version,
                },
                token=self.token,
            )
        except Exception as exc:
            return {"status": "owner_offline", "resource_id": resource_id, "reason": f"broker_http_unavailable:{type(exc).__name__}"}

    def submit_work_handoff(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/handoff", {"snapshot": snapshot}, timeout=3.0
        )

    def _work_media_http(self) -> tuple[HTTPConnection, str, dict[str, str]]:
        endpoint = urlsplit(self.base_url)
        if endpoint.scheme not in {"http", "https"} or not endpoint.hostname:
            raise ValueError("work_handoff_media_endpoint_invalid")
        connection_type = ServiceHTTPSConnection if endpoint.scheme == "https" else ServiceHTTPConnection
        connection = connection_type(endpoint.hostname, endpoint.port, timeout=30)
        return connection, endpoint.path.rstrip("/"), {
            **bearer_header(self.token), **self._principal_headers(),
        }

    def submit_work_handoff_media(self, snapshot: dict[str, Any], media_root: Path) -> dict[str, Any]:
        metadata = json.dumps(snapshot, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        media = snapshot["intent"]["media"]
        deadline = time.monotonic() + 120

        def chunks():
            yield len(metadata).to_bytes(4, "big") + metadata
            for item in media:
                remaining = item["size_bytes"]
                with (media_root / item["media_id"]).open("rb") as source:
                    while remaining:
                        if time.monotonic() >= deadline:
                            raise TimeoutError("work_handoff_media_timeout")
                        chunk = source.read(min(MEDIA_CHUNK_BYTES, remaining))
                        if not chunk:
                            raise OSError("work_handoff_media_source_incomplete")
                        yield chunk
                        remaining -= len(chunk)

        connection, path_prefix, headers = self._work_media_http()
        try:
            connection.request("POST", path_prefix + MEDIA_HANDOFF_PATH, body=chunks(), headers={
                **headers,
                "Content-Type": "application/octet-stream",
                "Content-Length": str(len(metadata) + 4 + sum(item["size_bytes"] for item in media)),
            })
            with connection.getresponse() as response:
                result = json.loads(response.read(64 * 1024))
                if response.status in {400, 401, 403, 409, 413}:
                    return {"status": "rejected", "reason": result.get("error") or result.get("reason") or "work_handoff_media_rejected"}
                return result
        finally:
            connection.close()

    def download_work_handoff_media(self, handoff_id: str, item: dict[str, Any], root: Path) -> dict[str, Any]:
        connection, path_prefix, headers = self._work_media_http()
        try:
            connection.request(
                "POST", path_prefix + MEDIA_DOWNLOAD_PATH,
                body=json.dumps({"handoff_id": handoff_id, "media_id": item["media_id"]}).encode(),
                headers={**headers, "Content-Type": "application/json"},
            )
            with connection.getresponse() as response:
                if response.headers.get_content_type() != "application/octet-stream":
                    return json.loads(response.read(64 * 1024))
                if response.status != 200 or int(response.headers.get("Content-Length", "0")) != item["size_bytes"]:
                    raise ValueError("work_handoff_media_response_invalid")
                _, path = receive_media(
                    response, root, item["size_bytes"], item["media_id"],
                    suffix=Path(item["file_name"]).suffix.casefold(),
                    deadline=time.monotonic() + 120,
                )
                return {"status": "ok", "local_path": str(path), **item}
        finally:
            connection.close()

    def register_work_handoff_name(self, display_name: str) -> dict[str, Any]:
        return self.register_member_profile(display_name=display_name)

    def register_member_profile(self, **profile: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/profile", profile, timeout=1.0
        )

    def resolve_work_handoff_recipients(
        self, workspace_id: str, names: list[str]
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/recipients",
            {"workspace_id": workspace_id, "names": names},
            timeout=3.0,
        )

    def list_work_handoff_members(
        self, workspace_id: str, *, include_self: bool = False
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/members",
            {"workspace_id": workspace_id, "include_self": bool(include_self)},
            timeout=3.0,
        )

    def list_work_handoffs(self, limit: int) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/inbox", {"limit": limit}, timeout=3.0
        )

    def read_work_handoff(self, handoff_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/read", {"handoff_id": handoff_id}, timeout=3.0
        )

    def update_work_handoff_status(self, handoff_id: str, status: str, note: str = "") -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/status",
            {"handoff_id": handoff_id, "status": status, "note": note},
            timeout=3.0,
        )

    def submit_work_handoff_reply(self, reply: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/reply",
            {"reply": reply},
            timeout=3.0,
        )

    def list_work_handoff_replies(self, limit: int = 20) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/replies",
            {"limit": limit},
            timeout=3.0,
        )

    def read_work_handoff_thread(self, thread_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/work-intents/thread",
            {"thread_id": thread_id},
            timeout=3.0,
        )

    def sync_conflict_presence(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_PRESENCE_SYNC_PATH,
            dict(payload),
            timeout=5.0,
        )

    def heartbeat_conflict_presence(self, repo_keys: list[str] | None = None) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_PRESENCE_HEARTBEAT_PATH,
            {"repo_keys": list(repo_keys or [])},
            timeout=3.0,
        )

    def clear_conflict_presence(self, repo_key: str = "") -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_PRESENCE_CLEAR_PATH,
            {"repo_key": str(repo_key or "")},
            timeout=3.0,
        )

    def check_conflicts(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_CHECK_PATH,
            dict(payload),
            timeout=5.0,
        )

    def create_conflict_review(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_REVIEWS_CREATE_PATH,
            dict(payload),
            timeout=5.0,
        )

    def list_pending_conflict_reviews(self, limit: int = 20) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_REVIEWS_PENDING_PATH,
            {"limit": int(limit or 20)},
            timeout=3.0,
        )

    def respond_conflict_review(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_REVIEWS_RESPOND_PATH,
            dict(payload),
            timeout=10.0,
        )

    def get_conflict_review_status(
        self,
        review_id: str,
        *,
        consume_payloads: bool = True,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + CONFLICT_REVIEWS_STATUS_PATH,
            {"review_id": str(review_id), "consume_payloads": bool(consume_payloads)},
            timeout=5.0,
        )

    def submit_generated_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/generated/proposals/submit",
            {"proposal": proposal},
            timeout=30.0,
        )

    def generated_proposal_status(
        self,
        route_scope: str,
        proposal_id: str,
        proposal_payload_hash: str,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/generated/proposals/status",
            {
                "route_scope": route_scope,
                "proposal_id": proposal_id,
                "proposal_payload_hash": proposal_payload_hash,
            },
        )

    def generated_proposal_receipt(
        self,
        proposal_id: str,
        proposal_payload_hash: str,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/generated/proposals/receipt",
            {
                "proposal_id": proposal_id,
                "proposal_payload_hash": proposal_payload_hash,
            },
        )

    def generated_catalog(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/generated/catalog", request_payload)

    def governed_scope_catalog(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/governed-scopes/catalog",
            request_payload,
        )

    def generated_changes(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/generated/changes", request_payload)

    def read_generated_asset(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/generated/read", request_payload)

    def resolve_design_artifact_member(
        self,
        request_payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/generated/design-member/resolve",
            request_payload,
        )

    def list_generated_reviews(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/generated/reviews/list", request_payload)

    def resolve_generated_review(self, command: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/generated/reviews/resolve",
            {"command": command},
        )

    def submit_owner_command(
        self,
        principal: AuthenticatedPrincipal,
        intent: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Submit an Owner Knowledge command through the bound endpoint identity.

        The HTTP body deliberately contains no caller-controlled principal.  The
        broker authenticates the endpoint headers and injects the principal on
        the server side.
        """

        if not isinstance(principal, AuthenticatedPrincipal):
            raise PermissionError("authenticated_principal_required")
        if not self.endpoint_id or not self.endpoint_secret:
            raise PermissionError("authenticated_endpoint_binding_required")
        if (
            principal.endpoint_id != self.endpoint_id
            or principal.user_id != self.authenticated_user_id
            or principal.team_id != self.authenticated_team_id
        ):
            raise PermissionError("authenticated_principal_binding_mismatch")
        command = dict(intent)
        forbidden_identity_fields = {
            "_authenticated_principal",
            "actor",
            "endpoint_id",
            "identity",
            "owner_user_id",
            "principal",
            "requester",
            "team_id",
        }
        supplied_identity_fields = sorted(forbidden_identity_fields.intersection(command))
        if supplied_identity_fields:
            raise ValueError(
                "owner_command_body_identity_forbidden:"
                + ",".join(supplied_identity_fields)
            )
        if str(command.get("operation", "")) in {"teach", "correct"}:
            raise ValueError("owner_draft_operation_is_local_only")
        return self._authenticated_post(
            self.base_url + "/owner-commands/submit",
            {"command": command},
        )

    def owner_command_status(self, command_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/owner-commands/status",
            {"command_id": command_id},
        )

    def retry_owner_command(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
    ) -> dict[str, Any]:
        """Retry a stored command using only the bound transport principal."""

        if not isinstance(principal, AuthenticatedPrincipal):
            raise PermissionError("authenticated_principal_required")
        if not all(
            (
                self.endpoint_id,
                self.endpoint_secret,
                self.authenticated_user_id,
                self.authenticated_team_id,
            )
        ):
            raise PermissionError("authenticated_endpoint_binding_required")
        if (
            principal.endpoint_id != self.endpoint_id
            or principal.user_id != self.authenticated_user_id
            or principal.team_id != self.authenticated_team_id
        ):
            raise PermissionError("authenticated_principal_binding_mismatch")
        if not isinstance(command_id, str) or not command_id:
            raise ValueError("owner_command_id_required")
        return self._authenticated_post(
            self.base_url + "/owner-commands/retry",
            {"command_id": command_id},
        )

    def owner_deletion_status(self, command_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/owner-commands/deletion",
            {"command_id": command_id},
        )

    def pending_owner_purge_directives(self) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/owner-commands/purge-directives", {})

    def acknowledge_owner_purge(
        self,
        acknowledgement: Mapping[str, Any],
    ) -> dict[str, Any]:
        proof_fields = {
            "command_id",
            "endpoint_id",
            "endpoint_subject_hash",
            "directive_digest",
            "effect_digest",
            "acknowledgement_digest",
        }
        if set(acknowledgement) != proof_fields:
            raise ValueError("owner_purge_ack_proof_fields_invalid")
        proof = {key: str(acknowledgement[key]) for key in proof_fields}
        if not self.endpoint_id or not self.endpoint_secret:
            raise PermissionError("authenticated_endpoint_binding_required")
        if proof["endpoint_id"] != self.endpoint_id:
            raise PermissionError("owner_purge_ack_endpoint_binding_mismatch")
        return self._authenticated_post(
            self.base_url + "/owner-commands/purge-ack",
            {"acknowledgement": proof},
        )

    def submit_artifact_command(self, command: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/commands/submit",
            {"command": command},
        )

    def artifact_command_status(self, command_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/commands/status",
            {"command_id": command_id},
        )

    def list_pending_artifact_commands(
        self,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/commands/list",
            {"cursor": int(cursor), "limit": int(limit)},
        )

    def artifact_command_receipt(self, command_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/commands/receipt",
            {"command_id": command_id},
        )

    def list_artifact_reviews(
        self,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/reviews/list",
            {"cursor": int(cursor), "limit": int(limit)},
        )

    def resolve_artifact_review(
        self,
        command_id: str,
        decision: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        if decision not in {"accept", "reject"}:
            raise ValueError("artifact_review_decision_invalid")
        return self._authenticated_post(
            self.base_url + "/artifacts/reviews/resolve",
            {
                "command_id": command_id,
                "decision": decision,
                "expected_status_cursor": int(expected_status_cursor),
            },
        )

    def withdraw_artifact_command(
        self,
        command_id: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/commands/withdraw",
            {
                "command_id": command_id,
                "expected_status_cursor": int(expected_status_cursor),
            },
        )

    def cancel_artifact_command(
        self,
        command_id: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/commands/cancel",
            {
                "command_id": command_id,
                "expected_status_cursor": int(expected_status_cursor),
            },
        )

    def pending_artifact_grant_directives(self) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/grants/directives",
            {},
        )

    def acknowledge_artifact_grant_directive(
        self,
        acknowledgement: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/artifacts/grants/ack",
            {"acknowledgement": dict(acknowledgement)},
        )

    def artifact_catalog(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/artifacts/catalog", request_payload)

    def artifact_changes(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/artifacts/changes", request_payload)

    def resolve_artifact_read_binding(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/artifacts/read-binding", request_payload)

    def read_artifact_through(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/artifacts/read-through", request_payload)

    def public_project_work_context(
        self,
        request_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/context",
            dict(request_payload),
        )

    def query_public_project_work_assist_delta(
        self,
        request_payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/assist/delta",
            dict(request_payload),
        )

    def apply_public_project_work_catalog(
        self,
        transaction: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/catalog/apply",
            {"transaction": dict(transaction)},
        )

    def submit_public_project_work_contribution(
        self,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/contributions/submit",
            {"command": dict(command)},
        )

    def submit_public_project_work_verification(
        self,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/verifications/submit",
            {"command": dict(command)},
        )

    def set_public_project_work_participation(
        self,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/participation/set",
            {"command": dict(command)},
        )

    def fetch_public_project_work_background_snapshot(
        self,
        *,
        workspace_id: str,
        repo_fingerprint: str,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/background/snapshot",
            {
                "workspace_id": str(workspace_id),
                "repo_fingerprint": str(repo_fingerprint),
            },
        )

    def submit_public_project_work_catalog_proposal(
        self,
        proposal: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/background/catalog-proposals/submit",
            {"proposal": dict(proposal)},
        )

    def submit_public_project_work_package_contribution(
        self,
        observation: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/background/contributions/submit",
            {"observation": dict(observation)},
        )

    def public_project_work_submission_receipt(
        self,
        *,
        project_id: str,
        submission_id: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/public-project-work/submissions/receipt",
            {
                "project_id": str(project_id),
                "submission_id": str(submission_id),
                "payload_hash": str(payload_hash),
            },
        )

    def search_user_handbook(
        self,
        query: dict[str, Any],
        *,
        limit: int = 8,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "query": query,
            "limit": int(limit),
        }
        budget = current_request_budget()
        if budget is not None:
            remaining_ms = int(budget.remaining_seconds() * 1000)
            if remaining_ms > 0:
                # This is deliberately a relative budget.  Monotonic clocks
                # are process-local and cannot be sent as an absolute broker
                # deadline.
                payload["remaining_budget_ms"] = min(remaining_ms, 120_000)
        return self._authenticated_post(
            self.base_url + "/user-handbook/search",
            payload,
        )

    def read_user_handbook_card(self, request_payload: dict[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/user-handbook/read-exact",
            request_payload,
        )

    def resolve_user_handbook_step_components(
        self,
        request_payload: dict[str, Any],
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/user-handbook/resolve-step-components",
            request_payload,
        )

    # ------------------------------------------------------------------
    # v4 MD-First Playbooks, Designs & Admin Planes API
    # ------------------------------------------------------------------
    def upsert_playbook(self, playbook: Mapping[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/upsert",
            {"playbook": dict(playbook)},
        )

    def list_playbooks(
        self,
        *,
        project_id: str = "",
        owner_user_id: str = "",
        kind: str = "",
        status: str = "",
        include_archived: bool = False,
        include_body: bool = False,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/list",
            {
                "project_id": project_id,
                "owner_user_id": owner_user_id,
                "kind": kind,
                "status": status,
                "include_archived": include_archived,
                "include_body": include_body,
            },
        )

    def search_playbooks(
        self,
        *,
        query: str = "",
        project_id: str = "",
        owner_user_id: str = "",
        kind: str = "",
        include_draft: bool = True,
        limit: int = 6,
        include_body: bool = False,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/search",
            {
                "query": query,
                "project_id": project_id,
                "owner_user_id": owner_user_id,
                "kind": kind,
                "include_draft": include_draft,
                "limit": int(limit),
                "include_body": include_body,
            },
        )

    def read_playbook(self, playbook_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/read",
            {"playbook_id": str(playbook_id)},
        )

    def playbook_action(
        self,
        playbook_id: str,
        action: str,
        *,
        updates: Mapping[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "playbook_id": str(playbook_id),
            "action": str(action),
        }
        if updates:
            body["updates"] = dict(updates)
        if expected_revision is not None:
            body["expected_revision"] = int(expected_revision)
        return self._authenticated_post(self.base_url + "/playbooks/action", body)

    def delete_playbook(self, playbook_id: str) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/delete",
            {"playbook_id": str(playbook_id)},
        )

    def report_playbook_anchor_health(self, reports: list[dict[str, Any]]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/anchor-health",
            {"reports": list(reports or [])},
        )

    def playbook_stale_summary(
        self,
        *,
        project_id: str = "",
        limit: int = 10,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/playbooks/stale-summary",
            {"project_id": str(project_id or ""), "limit": int(limit or 10)},
        )

    def list_designs_v4(
        self,
        *,
        project_id: str = "",
        domain: str = "",
        include_archived: bool = False,
        include_body: bool = False,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/designs/list",
            {
                "project_id": project_id,
                "domain": domain,
                "include_archived": include_archived,
                "include_body": include_body,
            },
        )

    def search_designs_v4(
        self,
        query: str,
        *,
        limit: int = 10,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/designs/search",
            {"query": str(query or ""), "limit": max(1, min(int(limit or 10), 30))},
        )

    def read_design_v4(
        self,
        design_id: str,
        *,
        operation: str = "full_text",
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/designs/read",
            {"design_id": str(design_id or ""), "operation": str(operation or "full_text")},
        )

    def upsert_design(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/designs/upsert",
            dict(payload),
        )

    def design_action_v4(
        self,
        design_id: str,
        action: str,
        *,
        updates: Mapping[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {"design_id": str(design_id), "action": str(action)}
        if updates:
            body["updates"] = dict(updates)
        if expected_revision is not None:
            body["expected_revision"] = int(expected_revision)
        return self._authenticated_post(self.base_url + "/designs/action", body)

    def admin_planes_status(self) -> dict[str, Any]:
        return self._authenticated_post(self.base_url + "/admin/planes/status", {})

    def admin_planes_reindex(self, plane: str = "all") -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/admin/planes/reindex",
            {"plane": plane},
        )

    def admin_planes_reset(
        self,
        plane: str,
        *,
        project_id: str = "",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        return self._authenticated_post(
            self.base_url + "/admin/planes/reset",
            {"plane": plane, "project_id": project_id, "confirmed": bool(confirmed)},
        )



class DisabledTeamClient:
    """Plugin-side null adapter used when no central broker URL is configured."""

    def health(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def llm_doctor(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
        }

    def register_owner_endpoint(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def bind_endpoint_principal(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def set_owner_endpoint_status(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def set_user_distillation_route_permission(
        self,
        *_args: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
        }

    def user_distillation_route_permission_status(
        self,
        *_args: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
        }

    def publish_resource(self, resource: ResourceManifest, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resource_id": resource.resource_id}

    def revoke_resource(self, resource_id: str, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resource_id": resource_id}

    def search_resources(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "resources": []}

    def resolve_design_subjects(
        self,
        *_args: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "retryable": False,
        }

    def get_resource(self, *_args: Any, **_kwargs: Any) -> ResourceManifest | None:
        return None

    def get_resource_result(
        self,
        resource_id: str,
        *_args: Any,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "resource_id": resource_id,
        }

    def search_meta(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def inspect_user_context(self, target_user_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "target_user_id": target_user_id}

    def upsert_project(self, project: ProjectRecord, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project.project_id}

    def ensure_workspace_project(
        self,
        *,
        workspace_id: str,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "project_id": workspace_id,
        }

    def list_projects(self) -> list[ProjectRecord]:
        return []

    def list_managed_projects(self) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "projects": [],
        }

    def update_project(self, project_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project_id}

    def merge_projects(self, source_project_id: str, target_project_id: str) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "source_project_id": source_project_id,
            "target_project_id": target_project_id,
        }

    def bind_workspace_to_project(self, *, project_id: str, workspace_id: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "project_id": project_id,
            "workspace_id": workspace_id,
        }

    def list_central_users(self) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "users": []}

    def rename_user_account(self, old_user_id: str, new_user_id: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "status": "central_not_configured",
            "reason": "central_broker_url_required",
            "old_user_id": old_user_id,
            "new_user_id": new_user_id,
        }

    def set_project_maintainers(self, project_id: str, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project_id}

    set_project_members = set_project_maintainers
    set_project_access = set_project_maintainers

    def add_project_official_resource(self, project_id: str, resource_id: str, _actor: Identity) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required", "project_id": project_id, "resource_id": resource_id}

    def read_through(self, resource_id: str, _requester: Identity, load_mode: str = "full_text", workspace=None, nonce: str | None = None) -> ReadResult:
        return ReadResult("owner_offline", resource_id, reason="central_broker_url_required", loaded_mode=load_mode)

    def read_through_slice(self, resource_id: str, *_args: Any, operation: str = "summary", **_kwargs: Any) -> dict[str, Any]:
        return {"status": "owner_offline", "resource_id": resource_id, "operation": operation, "reason": "central_broker_url_required"}

    def _not_configured(self) -> dict[str, Any]:
        return {"status": "central_not_configured", "reason": "central_broker_url_required"}

    def submit_generated_proposal(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return self._not_configured()

    generated_proposal_status = submit_generated_proposal
    generated_proposal_receipt = submit_generated_proposal
    generated_catalog = submit_generated_proposal
    governed_scope_catalog = submit_generated_proposal
    generated_changes = submit_generated_proposal
    read_generated_asset = submit_generated_proposal
    resolve_design_artifact_member = submit_generated_proposal
    list_generated_reviews = submit_generated_proposal
    resolve_generated_review = submit_generated_proposal
    submit_owner_command = submit_generated_proposal
    retry_owner_command = submit_generated_proposal
    owner_command_status = submit_generated_proposal
    owner_deletion_status = submit_generated_proposal
    pending_owner_purge_directives = submit_generated_proposal
    acknowledge_owner_purge = submit_generated_proposal
    submit_artifact_command = submit_generated_proposal
    artifact_command_status = submit_generated_proposal
    list_pending_artifact_commands = submit_generated_proposal
    artifact_command_receipt = submit_generated_proposal
    list_artifact_reviews = submit_generated_proposal
    resolve_artifact_review = submit_generated_proposal
    withdraw_artifact_command = submit_generated_proposal
    cancel_artifact_command = submit_generated_proposal
    pending_artifact_grant_directives = submit_generated_proposal
    acknowledge_artifact_grant_directive = submit_generated_proposal
    artifact_catalog = submit_generated_proposal
    artifact_changes = submit_generated_proposal
    resolve_artifact_read_binding = submit_generated_proposal
    read_artifact_through = submit_generated_proposal
    def public_project_work_context(
        self, request_payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        del request_payload
        return self._not_configured()

    def query_public_project_work_assist_delta(
        self, request_payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        del request_payload
        return self._not_configured()

    def apply_public_project_work_catalog(
        self, transaction: Mapping[str, Any]
    ) -> dict[str, Any]:
        del transaction
        return self._not_configured()

    def submit_public_project_work_contribution(
        self, command: Mapping[str, Any]
    ) -> dict[str, Any]:
        del command
        return self._not_configured()

    def submit_public_project_work_verification(
        self, command: Mapping[str, Any]
    ) -> dict[str, Any]:
        del command
        return self._not_configured()

    def set_public_project_work_participation(
        self, command: Mapping[str, Any]
    ) -> dict[str, Any]:
        del command
        return self._not_configured()

    def fetch_public_project_work_background_snapshot(
        self,
        *,
        workspace_id: str,
        repo_fingerprint: str,
    ) -> dict[str, Any]:
        del workspace_id, repo_fingerprint
        return self._not_configured()

    def submit_public_project_work_catalog_proposal(
        self, proposal: Mapping[str, Any]
    ) -> dict[str, Any]:
        del proposal
        return self._not_configured()

    def submit_public_project_work_package_contribution(
        self, observation: Mapping[str, Any]
    ) -> dict[str, Any]:
        del observation
        return self._not_configured()

    def public_project_work_submission_receipt(
        self,
        *,
        project_id: str,
        submission_id: str,
        payload_hash: str,
    ) -> dict[str, Any]:
        del project_id, submission_id, payload_hash
        return self._not_configured()
    search_user_handbook = submit_generated_proposal
    read_user_handbook_card = submit_generated_proposal
    resolve_user_handbook_step_components = submit_generated_proposal
    sync_conflict_presence = submit_generated_proposal
    heartbeat_conflict_presence = submit_generated_proposal
    clear_conflict_presence = submit_generated_proposal
    check_conflicts = submit_generated_proposal
    create_conflict_review = submit_generated_proposal
    list_pending_conflict_reviews = submit_generated_proposal
    respond_conflict_review = submit_generated_proposal
    get_conflict_review_status = submit_generated_proposal
    upsert_playbook = submit_generated_proposal
    list_playbooks = submit_generated_proposal
    search_playbooks = submit_generated_proposal
    read_playbook = submit_generated_proposal
    playbook_action = submit_generated_proposal
    delete_playbook = submit_generated_proposal
    list_designs_v4 = submit_generated_proposal
    search_designs_v4 = submit_generated_proposal
    read_design_v4 = submit_generated_proposal
    upsert_design = submit_generated_proposal
    design_action_v4 = submit_generated_proposal
    admin_planes_status = submit_generated_proposal
    admin_planes_reindex = submit_generated_proposal
    admin_planes_reset = submit_generated_proposal


def http_error_details(exc: HTTPError) -> dict[str, str]:
    cached = getattr(exc, "_shared_context_error_details", None)
    if isinstance(cached, dict):
        return dict(cached)
    try:
        payload = json.loads(exc.read().decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        result = {
            "status": "",
            "reason": f"HTTPError:{exc.code}",
        }
    else:
        result = {
            "status": str(payload.get("status", "")),
            "reason": str(
                payload.get("error")
                or payload.get("reason")
                or f"HTTPError:{exc.code}"
            ),
        }
    setattr(exc, "_shared_context_error_details", result)
    return dict(result)


def http_error_reason(exc: HTTPError) -> str:
    return http_error_details(exc)["reason"]
