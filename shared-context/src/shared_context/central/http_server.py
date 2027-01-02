from __future__ import annotations

import argparse
import json
import os
import re
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts.auth import AuthManager
from ..contracts.broker_runtime import (
    BROKER_LLM_DOCTOR_CONTRACT,
    BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS,
    BROKER_SERVICE_NAME,
    broker_build_contract_payload,
)
from ..contracts.design_subject_resolution import (
    validate_design_subject_resolution_request,
)
from ..contracts.playbooks import (
    ADMIN_PLANES_REINDEX_PATH,
    ADMIN_PLANES_RESET_PATH,
    ADMIN_PLANES_STATUS_PATH,
    DESIGNS_ACTION_PATH,
    DESIGNS_LIST_PATH,
    DESIGNS_READ_PATH,
    DESIGNS_SEARCH_PATH,
    DESIGNS_UPSERT_PATH,
    PLAYBOOKS_ACTION_PATH,
    PLAYBOOKS_ANCHOR_HEALTH_PATH,
    PLAYBOOKS_DELETE_PATH,
    PLAYBOOKS_LIST_PATH,
    PLAYBOOKS_READ_PATH,
    PLAYBOOKS_SEARCH_PATH,
    PLAYBOOKS_STALE_SUMMARY_PATH,
    PLAYBOOKS_UPSERT_PATH,
    WEB_IMPACT_SUMMARY_PATH,
)
from ..contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialError,
    EndpointCredentialRegistry,
    GovernanceAuthorizationError,
    GovernanceConflictError,
    USER_OWNER_SYNC_CONTRACT,
)
from ..contracts.http_server import BinaryFileResponse, JsonHandler
from ..contracts.work_intent import WORK_INTENT_MAX_BYTES, format_human_readable_intent
from ..contracts.conflict_review import (
    CONFLICT_CHECK_PATH,
    CONFLICT_PRESENCE_CLEAR_PATH,
    CONFLICT_PRESENCE_HEARTBEAT_PATH,
    CONFLICT_PRESENCE_SYNC_PATH,
    CONFLICT_REVIEWS_CREATE_PATH,
    CONFLICT_REVIEWS_PENDING_PATH,
    CONFLICT_REVIEWS_RESPOND_PATH,
    CONFLICT_REVIEWS_STATUS_PATH,
    WEB_CONFLICT_FILES_MUTATE_PATH,
    WEB_CONFLICT_FILES_PATH,
)
from ..contracts.work_media import MEDIA_DOWNLOAD_PATH, MEDIA_HANDOFF_PATH, MEDIA_TOTAL_BYTES
from ..contracts.paths import ContextPaths
from ..contracts.models import Identity, WorkspaceRecord
from ..contracts.policy import GovernedWorkspaceContext, can_discover, can_read
from ..contracts.resource_planes import is_artifact_registry_projection, is_generated_asset_projection
from ..contracts.hybrid_search import hybrid_rerank_candidates
from ..contracts.query import validate_search_query
from ..contracts.serde import identity_from_dict, manifest_from_dict, project_from_dict, workspace_from_dict
from ..contracts.selectors import (
    exact_selector_matches_manifest,
    validate_exact_resource_selector,
)
from ..contracts.service_identity import service_instance_id_from_environment
from ..contracts.service_control import (
    CONTROL_SHUTDOWN_PATH,
    shutdown_response_payload,
    validate_shutdown_request,
    validate_shutdown_response,
)
from ..contracts.utils import now_iso, sha256_text, to_plain
from .account_migration import list_central_users, migrate_central_user_account
from .broker import TeamBroker, is_artifact_registry_resource_id
from .feedback_store import CentralFeedbackStore
from .web_mutations import (
    handle_web_design_action,
    handle_web_diagnostics,
    handle_web_feedback,
    handle_web_inbox_launch_cli,
    handle_web_inbox_status,
    handle_web_method_action,
)
from .control_plane import CentralGovernanceControlPlane
from .design_subject_resolution import resolve_design_subjects
from .designs_vault import (
    GeneratedAssetAuthorizationError,
    GeneratedAssetConflictError,
)
from .markdown_vault import VaultConflictError, VaultNotFoundError
from .playbooks import PlaybookAuthorizationError
from .release_feed import (
    CentralReleaseFeed,
    RELEASES_DOWNLOAD_PREFIX,
    RELEASES_LATEST_PATH,
)
from .steward_llm import (
    CentralStewardLLMError,
    central_design_search_json,
    central_search_rerank_mode,
    llm_doctor,
)
from .work_intent import CentralWorkHandoffs
from .conflict_presence import CentralConflictPresenceService
from .web_access import WebAccess


class BrokerHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any):
        self.maintenance_stop_event = threading.Event()
        self.workspace_server: ThreadingHTTPServer | None = None
        self.workspace_status = "disabled"
        super().__init__(*args, **kwargs)

    def start_workspace(self, home: Path, token: str) -> None:
        if os.environ.get("SHARED_CONTEXT_ENABLE_LEGACY_WEB_WORKSPACE", "").strip().lower() not in {"1", "true", "yes"}:
            self.workspace_status = "retired"
            return
        path = home / "web-workspace.json"
        if not path.is_file():
            return
        try:
            options = json.loads(path.read_text(encoding="utf-8-sig"))
            if not isinstance(options, dict) or not {"host", "port"} <= options.keys():
                raise ValueError("web_workspace_config_invalid")
            if self.server_address[0] not in {"127.0.0.1", "0.0.0.0"}:
                raise ValueError("web_workspace_requires_loopback_broker")
            from ..runtime_launch import distribution_root

            sys.path.insert(0, str(distribution_root()))
            try:
                from web.live import make_server

                config = {"central": {"url": f"http://127.0.0.1:{self.server_port}", "token": token}}
                workspace = make_server(config, **options)
            finally:
                sys.path.pop(0)
            threading.Thread(target=workspace.serve_forever, name="team-web-workspace", daemon=True).start()
            self.workspace_server = workspace
            self.workspace_status = "running"
        except (OSError, ValueError, TypeError, ImportError) as error:
            self.workspace_status = f"failed:{type(error).__name__}"
            print(f"Web workspace failed: {type(error).__name__}: {error}", file=sys.stderr, flush=True)

    def shutdown(self) -> None:
        self.maintenance_stop_event.set()
        super().shutdown()

    def server_close(self) -> None:
        self.maintenance_stop_event.set()
        if self.workspace_server is not None:
            self.workspace_server.shutdown()
            self.workspace_server.server_close()
            self.workspace_server = None
        super().server_close()

def make_broker_server(host: str, port: int, team_home: Path | None = None, token: str = "") -> ThreadingHTTPServer:
    auth_paths = ContextPaths(team_home.parent if team_home else None, team_home)
    service_instance_id = service_instance_id_from_environment()
    auth_manager = AuthManager(auth_paths)
    if token:
        auth_manager.configure_token(token)
    else:
        auth_manager.get_or_create_token()
    broker = TeamBroker(team_home)
    release_feed = CentralReleaseFeed(broker.paths.team_root)
    endpoint_credentials = EndpointCredentialRegistry(broker.paths)
    web_access = WebAccess(endpoint_credentials, broker._endpoint)
    work_handoffs: CentralWorkHandoffs | None = None
    work_handoffs_lock = threading.Lock()

    def _safe_member_profile(team_id: str, user_id: str) -> dict[str, Any]:
        if work_handoffs is None:
            return {}
        return work_handoffs.member_profile(team_id, user_id)

    governance = CentralGovernanceControlPlane(
        broker.paths,
        endpoint_credentials=endpoint_credentials,
        project_records=broker.list_projects(),
        broker=broker,
        member_profile_getter=_safe_member_profile,
    )

    def work_handoff_service() -> CentralWorkHandoffs:
        nonlocal work_handoffs
        with work_handoffs_lock:
            if work_handoffs is None:
                work_handoffs = CentralWorkHandoffs(
                    broker.paths.team_root / "work-intents" / "handoffs.db",
                    governance.scope_directory,
                    endpoint_credentials=endpoint_credentials,
                    online_user_ids_getter=broker.online_owner_user_ids,
                )
            return work_handoffs

    feedback_store_instance: CentralFeedbackStore | None = None
    feedback_store_lock = threading.Lock()

    def feedback_store() -> CentralFeedbackStore:
        nonlocal feedback_store_instance
        with feedback_store_lock:
            if feedback_store_instance is None:
                feedback_store_instance = CentralFeedbackStore(
                    broker.paths.team_root / "feedback" / "feedback.sqlite3"
                )
            return feedback_store_instance

    conflict_presence_instance: CentralConflictPresenceService | None = None
    conflict_presence_lock = threading.Lock()

    def conflict_presence_service() -> CentralConflictPresenceService:
        nonlocal conflict_presence_instance
        with conflict_presence_lock:
            if conflict_presence_instance is None:
                conflict_presence_instance = CentralConflictPresenceService(
                    broker.paths.team_root / "conflicts" / "conflict-presence.sqlite3",
                    governance.scope_directory,
                    online_user_ids_getter=broker.online_owner_user_ids,
                    member_profile_getter=lambda team_id, user_id: work_handoff_service().member_profile(
                        team_id, user_id
                    ),
                )
            return conflict_presence_instance

    def _reset_handoffs_plane() -> dict[str, Any]:
        nonlocal work_handoffs
        with work_handoffs_lock:
            work_handoffs = None
            return governance.plane_manager._wipe_dir(
                broker.paths.team_root / "work-intents", "handoffs"
            )

    def _reset_conflicts_plane() -> dict[str, Any]:
        nonlocal conflict_presence_instance
        with conflict_presence_lock:
            conflict_presence_instance = None
            return governance.plane_manager._wipe_dir(
                broker.paths.team_root / "conflicts", "conflicts"
            )

    def _reset_feedback_plane() -> dict[str, Any]:
        nonlocal feedback_store_instance
        with feedback_store_lock:
            feedback_store_instance = None
            return governance.plane_manager._wipe_dir(
                broker.paths.team_root / "feedback", "feedback"
            )

    governance.plane_manager._handoffs_resetter = _reset_handoffs_plane
    governance.plane_manager._conflicts_resetter = _reset_conflicts_plane
    governance.plane_manager._feedback_resetter = _reset_feedback_plane

    def can_access_handoff_artifact(
        principal: AuthenticatedPrincipal, selector: dict[str, Any]
    ) -> bool:
        artifact = governance.artifact_registry.get_visible_resource(
            selector["canonical_view_id"], governance.artifact_principal(principal)
        )
        return artifact is not None and exact_selector_matches_manifest(
            selector, manifest_from_dict(artifact)
        )

    def dispatch_work_notification(
        target_user_ids: list[str],
        notification: dict[str, Any],
    ) -> None:
        if not target_user_ids:
            return
        threading.Thread(
            target=broker.notify_owner_users,
            args=(list(target_user_ids), dict(notification)),
            kwargs={"timeout": 1.5},
            name="shared-context-owner-notify",
            daemon=True,
        ).start()

    def build_handoff_notification(
        principal: AuthenticatedPrincipal,
        snapshot: dict[str, Any],
    ) -> dict[str, Any]:
        intent = snapshot.get("intent") if isinstance(snapshot.get("intent"), dict) else {}
        profile = work_handoff_service().member_profile(principal.team_id, principal.user_id)
        handoff_id = str(snapshot.get("handoff_id") or "")
        collaboration_mode = str(intent.get("collaboration_mode") or "handoff")
        return {
            "event_type": "work_intent_handoff",
            "handoff_id": handoff_id,
            "thread_id": str(intent.get("thread_id") or handoff_id),
            "workspace_id": str(snapshot.get("workspace_id") or ""),
            "sender_user_id": principal.user_id,
            "sender_display_name": str(profile.get("display_name") or ""),
            "title": str(intent.get("title") or ""),
            "goal": str(intent.get("goal") or "")[:400],
            **(
                {"body_text": format_human_readable_intent(intent)[:12000]}
                if collaboration_mode == "notify"
                else {}
            ),
            "next_action": str(intent.get("next_action") or "")[:400],
            "intent_type": str(intent.get("intent_type") or "general_intent"),
            "collaboration_mode": collaboration_mode,
            **({"change_bundle": intent["change_bundle"]} if intent.get("change_bundle") else {}),
            "created_at": now_iso(),
        }

    def publish_media_handoff(handler: JsonHandler, payload: dict[str, Any]) -> dict[str, Any]:
        principal = authenticated_principal_payload(payload)
        if handler.headers.get_content_type() != "application/octet-stream":
            raise ValueError("work_handoff_media_content_type")
        length = int(handler.headers.get("Content-Length", "0"))
        if not 4 < length <= MEDIA_TOTAL_BYTES + WORK_INTENT_MAX_BYTES + 4:
            raise ValueError("work_handoff_media_length_invalid")
        handler.connection.settimeout(30)
        prefix = handler.rfile.read(4)
        metadata_size = int.from_bytes(prefix, "big")
        if len(prefix) != 4 or not 0 < metadata_size <= min(WORK_INTENT_MAX_BYTES, length - 4):
            raise ValueError("work_handoff_media_metadata_invalid")
        snapshot = json.loads(handler.rfile.read(metadata_size))
        try:
            result = work_handoff_service().publish(
                principal, snapshot, lambda selector: can_access_handoff_artifact(principal, selector),
                stream=handler.rfile, stream_size=length - 4 - metadata_size,
            )
        except GovernanceConflictError as exc:
            return {"status": "conflict", "reason": str(exc)}
        if result.get("status") == "ok" and result.get("handoff_status") == "delivered":
            recipient_ids = [
                str(item.get("ref") or "")
                for item in snapshot.get("recipients", [])
                if isinstance(item, dict) and item.get("kind") == "user" and str(item.get("ref") or "")
            ]
            dispatch_work_notification(recipient_ids, build_handoff_notification(principal, snapshot))
        return result
    maintenance_state_lock = threading.Lock()
    maintenance_state: dict[str, Any] = {
        "status": "pending",
        "runs_in_broker_workers": True,
        "fast": {
            "status": "pending",
            "poll_seconds": central_fast_maintenance_poll_seconds(),
            "batch_size": central_fast_maintenance_batch_size(),
            "contains_llm_work": False,
        },
        "llm": {
            "status": "pending",
            "poll_seconds": central_llm_maintenance_poll_seconds(),
            "batch_size": central_llm_maintenance_batch_size(),
            "max_concurrency": central_llm_maintenance_concurrency(),
            "contains_llm_work": True,
        },
    }

    def identity_for_principal(principal: AuthenticatedPrincipal) -> Identity:
        return Identity(
            user_id=principal.user_id,
            local_device_id=principal.endpoint_id,
            team_id=principal.team_id,
        )

    def governed_generic_context(
        principal: AuthenticatedPrincipal,
        raw_workspace: Any,
    ) -> GovernedWorkspaceContext:
        hint: WorkspaceRecord | None = None
        if raw_workspace:
            supplied = workspace_from_dict(raw_workspace)
            # The body contributes ranking only. Paths/repository claims are
            # deliberately discarded at the central trust boundary.
            hint = WorkspaceRecord(
                workspace_id=supplied.workspace_id,
                root_path="",
                display_name=supplied.display_name,
                enabled=supplied.enabled,
                enabled_as=supplied.enabled_as,
            )
        workspace_ids: set[str] = set()
        project_ids: set[str] = set()
        snapshot = (
            governance.scope_directory.collect_authorized_governed_scopes(
                principal,
                "read",
            )
        )
        for item in snapshot.get("items", []):
            if item.get("scope_type") != "project":
                continue
            project_id = str(item.get("subject_id", "")).strip()
            if project_id:
                project_ids.add(project_id)
            for fact in item.get("identity_fact_refs", []):
                value = str(fact)
                if value.startswith("workspace:") and value != "workspace:":
                    workspace_ids.add(value.removeprefix("workspace:"))
        return GovernedWorkspaceContext(
            ranking_hint=hint,
            authorized_workspace_ids=frozenset(workspace_ids),
            authorized_project_ids=frozenset(project_ids),
        )

    def governed_search_context(
        principal: AuthenticatedPrincipal,
        raw_workspace: Any,
        requested_scope: str,
    ) -> tuple[GovernedWorkspaceContext, tuple[str, ...] | None]:
        """Resolve a window hint to one centrally authorized project.

        For an all/personal/team search the hint remains ranking-only and all
        authorized central projects stay available.  A workspace/project
        search is different: it must map to exactly one active GovernedScope;
        missing, forged, unauthorized, or ambiguous hints produce an empty
        project authorization set and an explicit empty exact-scope filter.
        """

        context = governed_generic_context(principal, raw_workspace)
        normalized_scope = str(requested_scope or "all").casefold()
        if normalized_scope not in {"workspace", "project"}:
            return context, None
        workspace_id = str(context.workspace_id).strip()
        empty = GovernedWorkspaceContext(
            ranking_hint=context.ranking_hint,
            authorized_workspace_ids=frozenset(),
            authorized_project_ids=frozenset(),
        )
        if not workspace_id:
            return empty, ()
        try:
            project_scope = (
                governance.scope_directory.resolve_workspace_project_scope(
                    principal,
                    workspace_id,
                )
            )
        except (GovernanceAuthorizationError, GovernanceConflictError):
            return empty, ()
        if project_scope.subject_id not in context.authorized_project_ids:
            return empty, ()
        return (
            GovernedWorkspaceContext(
                ranking_hint=context.ranking_hint,
                authorized_workspace_ids=frozenset({workspace_id}),
                authorized_project_ids=frozenset(
                    {project_scope.subject_id}
                ),
            ),
            (project_scope.scope_ref,),
        )

    def update_maintenance_state(
        plane: str,
        result: Mapping[str, Any],
    ) -> None:
        with maintenance_state_lock:
            configured = dict(maintenance_state[plane])
            maintenance_state[plane] = {
                **configured,
                **dict(result),
                "completed_at": now_iso(),
            }
            statuses = {
                str(maintenance_state[item].get("status", "pending"))
                for item in ("fast", "llm")
            }
            maintenance_state["status"] = (
                "error"
                if "error" in statuses
                else "partial"
                if "partial" in statuses
                else "ok"
                if statuses == {"ok"}
                else "pending"
            )

    def maintenance_snapshot() -> dict[str, Any]:
        with maintenance_state_lock:
            return {
                **maintenance_state,
                "fast": dict(maintenance_state["fast"]),
                "llm": dict(maintenance_state["llm"]),
            }

    def run_fast_maintenance_worker() -> None:
        poll = central_fast_maintenance_poll_seconds()
        batch_size = central_fast_maintenance_batch_size()
        while not server.maintenance_stop_event.wait(poll):
            try:
                result = governance.process_fast_once(limit=batch_size)
            except Exception as exc:
                result = {"status": "error", "error_type": type(exc).__name__, "error": str(exc)}
            update_maintenance_state("fast", result)

    def run_llm_maintenance_worker() -> None:
        poll = central_llm_maintenance_poll_seconds()
        batch_size = central_llm_maintenance_batch_size()
        concurrency = central_llm_maintenance_concurrency()
        while not server.maintenance_stop_event.wait(poll):
            try:
                result = governance.process_llm_once(
                    limit_per_route=batch_size,
                    max_concurrency=concurrency,
                )
            except Exception as exc:
                result = {
                    "status": "error",
                    "error_type": type(exc).__name__,
                    "error": str(exc),
                }
            update_maintenance_state("llm", result)

    def route_get(path: str, _payload: dict[str, Any]) -> dict[str, Any] | BinaryFileResponse:
        if path == RELEASES_LATEST_PATH:
            return release_feed.latest()
        if path.startswith(RELEASES_DOWNLOAD_PREFIX):
            return release_feed.resolve_download(path[len(RELEASES_DOWNLOAD_PREFIX) :])
        if path == "/health":
            background = maintenance_snapshot()
            maintenance_status = str(
                background.get("status", "pending")
            )
            return {
                "status": (
                    maintenance_status
                    if maintenance_status in {"partial", "error"}
                    else "ok"
                ),
                **broker_build_contract_payload(),
                "service_instance_id": service_instance_id,
                "service_pid": os.getpid(),
                "team_home": str(broker.paths.team_root),
                "web_workspace": server.workspace_status,
                "background_maintenance": background,
                "storage_planes": {
                    "artifact": governance.artifact_registry.storage_status(),
                    "designs": governance.designs.storage_status(),
                    "playbooks": governance.playbooks.stats(),
                    "generated": governance.generated_repository.storage_status(),
                    "generic": broker.registry.generic_storage_status(),
                },
            }
        return {"status": "not_found", "path": path}

    def route_post(path: str, payload: dict[str, Any]) -> dict[str, Any] | BinaryFileResponse:
        if path == "/web/challenge":
            return web_access.challenge(payload.get("endpoint_id"))
        if path == "/web/password-login":
            if set(payload) != {"user_id", "password"}:
                raise ValueError("web_credentials_required")
            return web_access.password_login(payload["user_id"], payload["password"])
        if path == "/web/exchange":
            if set(payload) != {"code"} or not isinstance(payload["code"], str):
                raise ValueError("web_code_required")
            return web_access.exchange(payload["code"])
        if path == "/owner-endpoints/register":
            require_closed_endpoint_registration_payload(payload)
            endpoint_id = str(payload["endpoint_id"])
            owner_user_id = str(payload["owner_user_id"])
            team_id = str(payload["team_id"])
            confirm_shared = payload.get("confirm_shared_user_id") is True
            existing_record = next(
                (
                    item
                    for item in endpoint_credentials.list_endpoints()
                    if item["endpoint_id"] == endpoint_id
                ),
                None,
            )
            if existing_record is None and not confirm_shared:
                other_active = endpoint_credentials.active_endpoints_for_user(
                    owner_user_id,
                    team_id,
                    exclude_endpoint_id=endpoint_id,
                )
                if other_active:
                    owner_eps = {
                        item["endpoint_id"]: item
                        for item in broker.list_owner_endpoints(
                            owner_user_id=owner_user_id
                        )
                    }
                    profile = work_handoff_service().member_profile(
                        team_id,
                        owner_user_id,
                    )
                    existing_devices = [
                        {
                            "endpoint_id": ep["endpoint_id"],
                            "url": owner_eps.get(ep["endpoint_id"], {}).get("url", ""),
                            "online_status": owner_eps.get(ep["endpoint_id"], {}).get(
                                "status", "unknown"
                            ),
                            "display_name": str(profile.get("display_name") or ""),
                            "job_title": str(profile.get("job_title") or ""),
                            "last_seen_at": (
                                owner_eps.get(ep["endpoint_id"], {}).get("updated_at")
                                or ep.get("updated_at")
                                or ""
                            ),
                            "created_at": ep.get("created_at", ""),
                        }
                        for ep in other_active
                    ]
                    return {
                        "status": "needs_user_confirmation",
                        "reason": "user_id_already_bound_to_other_devices",
                        "user_id": owner_user_id,
                        "endpoint_id": endpoint_id,
                        "existing_devices": existing_devices,
                        "hint": (
                            f"工号 {owner_user_id} 已绑定在其他活跃设备上。"
                            "请向用户确认这些设备是否也属于本人；若确认是本人多设备，请携带 confirm_shared_user_id=true 重新注册；否则请更换新的工号。"
                        ),
                    }
            registered_principal = endpoint_credentials.register(
                endpoint_id=endpoint_id,
                user_id=owner_user_id,
                team_id=team_id,
                endpoint_secret=payload["token"],
            )
            owner_scope = governance.scope_directory.resolve_owner_private_scope(
                registered_principal
            )
            team_handbook_scope = (
                governance.scope_directory.resolve_owner_team_handbook_scope(
                    registered_principal
                )
            )
            broker.register_owner_endpoint(
                endpoint_id=payload["endpoint_id"],
                owner_user_id=registered_principal.user_id,
                status=payload.get("status", "online"),
                url=payload.get("url", ""),
                token=payload.get("token", ""),
            )
            response: dict[str, Any] = {
                "status": "ok",
                "endpoint_id": payload["endpoint_id"],
                "canonical_user_id": registered_principal.user_id,
                "owner_private_scope": to_plain(owner_scope),
                "owner_team_handbook_scope": to_plain(team_handbook_scope),
            }
            if registered_principal.user_id != owner_user_id:
                response["account_renamed_from"] = owner_user_id
            return response
        if path == CONTROL_SHUTDOWN_PATH:
            service_pid = os.getpid()
            validate_shutdown_request(
                payload,
                expected_service=BROKER_SERVICE_NAME,
                expected_service_instance_id=service_instance_id,
                expected_service_pid=service_pid,
            )
            return shutdown_response_payload(
                service=BROKER_SERVICE_NAME,
                service_instance_id=service_instance_id,
                service_pid=service_pid,
            )
        principal = authenticated_principal_payload(payload)
        if path == "/web/register":
            if set(payload) != {"_authenticated_principal", "user_id", "password"}:
                raise ValueError("web_credentials_required")
            return web_access.register(principal, payload["user_id"], payload["password"])
        if path == "/web/issue-code":
            return web_access.issue(principal)
        if path == "/web/logout":
            return {"status": "ok"}
        if path == "/web/inbox":
            inbox_limit = int(payload.get("limit", 50) if payload.get("limit") is not None else 50)
            inbox_summary_only = bool(payload.get("summary_only", False))
            if inbox_summary_only:
                inbox_limit = max(0, min(inbox_limit, 50))
            else:
                inbox_limit = max(1, min(inbox_limit, 50))
            return work_handoff_service().inbox(
                principal,
                inbox_limit,
                include_workspace=True,
                offset=max(0, int(payload.get("offset", 0) or 0)),
                status_filter=str(payload.get("status_filter") or ""),
                query=str(payload.get("query") or ""),
                summary_only=inbox_summary_only,
                direction=str(payload.get("direction") or "received"),
                has_replies=bool(payload.get("has_replies", False)),
                archived=str(payload.get("archived") or "active"),
            )
        if path == "/web/inbox/status":
            return handle_web_inbox_status(principal, payload, work_handoff_service())
        if path == "/web/inbox/archive":
            svc = work_handoff_service()
            if bool(payload.get("archive_resolved", False)):
                return svc.archive_resolved(
                    principal,
                    direction=str(payload.get("direction") or "all"),
                )
            raw_ids = payload.get("handoff_ids")
            if isinstance(raw_ids, list) and raw_ids:
                ids = [str(item or "").strip() for item in raw_ids if str(item or "").strip()]
            else:
                single_id = str(payload.get("handoff_id") or "").strip()
                ids = [single_id] if single_id else []
            return svc.set_archive_state(
                principal,
                ids,
                archived=bool(payload.get("archived", True)),
            )
        if path == "/web/inbox/launch-cli":
            return handle_web_inbox_launch_cli(
                principal,
                payload,
                work_handoffs=work_handoff_service(),
                broker=broker,
                can_access_artifact=lambda selector: can_access_handoff_artifact(principal, selector),
            )
        if path == WEB_CONFLICT_FILES_PATH:
            authorized = {
                item.project_id: item
                for item in broker.project_service.list_authorized(principal)
            }
            req_pid = str(payload.get("project_id") or "").strip()
            if req_pid and req_pid not in authorized:
                raise PermissionError("web_conflict_project_forbidden")
            ws_ids = (
                list(authorized[req_pid].workspace_ids or ())
                if req_pid in authorized
                else [
                    ws
                    for item in authorized.values()
                    for ws in (item.workspace_ids or ())
                ]
            )
            return conflict_presence_service().list_project_changed_files(
                principal,
                project_id=req_pid,
                workspace_ids=ws_ids,
                authorized_project_ids=list(authorized.keys()),
                user_id_filter=str(payload.get("user_id") or ""),
                repo_key_filter=str(payload.get("repo_key") or ""),
                include_stale=bool(payload.get("include_stale", True)),
                summary_only=bool(payload.get("summary_only", False)),
            )
        if path == WEB_CONFLICT_FILES_MUTATE_PATH:
            mut_payload = dict(payload)
            if str(mut_payload.get("action") or "").strip().casefold() == "add_file":
                authorized = {
                    item.project_id: item
                    for item in broker.project_service.list_authorized(principal)
                }
                req_pid = str(mut_payload.get("project_id") or "").strip()
                if not req_pid or req_pid not in authorized:
                    raise PermissionError("web_conflict_project_forbidden")
                proj_rec = authorized[req_pid]
                mut_payload["project_id"] = proj_rec.project_id
                ws_list = list(proj_rec.workspace_ids or ())
                if not str(mut_payload.get("workspace_id") or "").strip() or (
                    ws_list and str(mut_payload.get("workspace_id") or "") not in ws_list
                ):
                    mut_payload["workspace_id"] = ws_list[0] if ws_list else proj_rec.project_id
            return conflict_presence_service().mutate_own_changed_files(
                principal,
                mut_payload,
            )
        if path == "/web/diagnostics":
            return handle_web_diagnostics(
                principal,
                broker=broker,
                feedback_store=feedback_store(),
                maintenance_state=maintenance_state,
            )
        if path == "/web/methods/action":
            return handle_web_method_action(
                principal,
                payload,
                governance=governance,
            )
        if path in {"/web/feedback", "/web/design/action"}:
            maintainer_project_ids = {
                str(proj.project_id)
                for proj in broker.list_projects()
                if proj.status == "active" and any(
                    str(getattr(m, "user_id", "")) == principal.user_id
                    for m in (getattr(proj, "maintainers", None) or ())
                )
            }

            def _is_scope_maintainer(scope_ref: str) -> bool:
                if not scope_ref:
                    return False
                scope = governance.scope_directory.get_governed_scope(scope_ref)
                if scope is None or scope.scope_type != "project":
                    return False
                return str(scope.subject_id) in maintainer_project_ids

            def _readable_generic_resource(rid: str):
                rec = broker.find_resource(rid)
                if (
                    rec is None or rec.status == "revoked"
                    or is_artifact_registry_projection(rec) or is_generated_asset_projection(rec)
                ):
                    return None
                ident = identity_for_principal(principal)
                context = governed_generic_context(principal, None)
                if not can_discover(ident, rec, context) or not can_read(ident, rec, context):
                    return None
                return rec

            def _can_read_resource(rid: str) -> bool:
                try:
                    if governance.playbooks.vault.get(rid) is not None:
                        governance.playbooks.read(principal, rid)
                        return True
                except (PlaybookAuthorizationError, VaultNotFoundError, ValueError):
                    pass
                gen = governance.generated_repository.get_manifest(rid)
                if gen is not None:
                    if str(gen.get("owner_user_id") or "") == principal.user_id:
                        return True
                    scope_ref = str(dict(gen.get("acl_partition") or {}).get("scope_ref") or "")
                    if scope_ref:
                        scope = governance.scope_directory.get_governed_scope(scope_ref)
                        if scope is not None:
                            try:
                                governance.scope_directory.authorize_governed_scope(
                                    principal, scope.scope_ref, "read", scope.acl_version, scope.lifecycle_epoch
                                )
                                return True
                            except (GovernanceAuthorizationError, GovernanceConflictError):
                                return False
                    return False
                art = governance.artifact_registry.get_visible_resource(
                    rid, governance.artifact_principal(principal)
                )
                if art is not None:
                    return True
                return _readable_generic_resource(rid) is not None

            def _can_curate_resource(rid: str) -> bool:
                try:
                    pb_doc = governance.playbooks.vault.get(rid)
                    if pb_doc is not None:
                        return str(pb_doc.frontmatter.get("owner_user_id") or "") == principal.user_id
                except ValueError:
                    pass
                gen = governance.generated_repository.get_manifest(rid)
                if gen is not None:
                    if str(gen.get("owner_user_id") or "") == principal.user_id:
                        return True
                    scope_ref = str(dict(gen.get("acl_partition") or {}).get("scope_ref") or "")
                    return _is_scope_maintainer(scope_ref)
                art = governance.artifact_registry.get_visible_resource(
                    rid, governance.artifact_principal(principal)
                )
                if art is not None:
                    if str(art.get("owner_user_id") or "") == principal.user_id:
                        return True
                    scope_ref = str(
                        dict(art.get("exact_selector") or {}).get("scope_ref")
                        or art.get("governed_scope_ref")
                        or ""
                    )
                    return _is_scope_maintainer(scope_ref)
                rec = _readable_generic_resource(rid)
                if rec is not None:
                    if str(rec.owner_user_id) == principal.user_id:
                        return True
                    project = broker.registry.find_project_for_resource(rec)
                    return project is not None and project.project_id in maintainer_project_ids
                return False

            if path == "/web/feedback":
                return handle_web_feedback(
                    principal,
                    payload,
                    feedback_store(),
                    can_read_resource=_can_read_resource,
                    can_curate_resource=_can_curate_resource,
                )
            return handle_web_design_action(
                principal,
                payload,
                feedback_store(),
                can_curate_resource=_can_curate_resource,
            )
        principal_identity = {
            "user_id": principal.user_id,
            "local_device_id": principal.endpoint_id,
            "team_id": principal.team_id,
        }
        # Authenticated transport facts override every actor/requester intent in
        # the request body. Target-user and target-scope fields remain intents.
        for identity_field in ("actor", "requester", "identity"):
            if identity_field in payload:
                payload[identity_field] = principal_identity
        payload["actor_user_id"] = principal.user_id
        if path == MEDIA_DOWNLOAD_PATH:
            if set(payload) - {"_authenticated_principal", "actor_user_id"} != {"handoff_id", "media_id"}:
                raise ValueError("work_handoff_request_invalid")
            return work_handoff_service().download(principal, payload["handoff_id"], payload["media_id"])
        if path in {"/work-intents/profile", "/work-intents/recipients", "/work-intents/members"}:
            fields = set(payload) - {"_authenticated_principal", "actor_user_id"}
            if path == "/work-intents/profile" and fields and fields <= {"display_name", "job_title"}:
                if any(not isinstance(payload[field], str) for field in fields):
                    raise ValueError("work_handoff_profile_invalid")
                return work_handoff_service().set_member_profile(
                    principal, **{field: payload[field] for field in fields}
                )
            if path == "/work-intents/recipients" and fields == {"workspace_id", "names"}:
                return work_handoff_service().resolve_recipients(
                    principal, payload["workspace_id"], payload["names"]
                )
            if path == "/work-intents/members" and "workspace_id" in fields and fields <= {"workspace_id", "include_self"}:
                if not isinstance(payload["workspace_id"], str):
                    raise ValueError("work_handoff_request_invalid")
                include_self = payload.get("include_self", False)
                if not isinstance(include_self, bool):
                    raise ValueError("work_handoff_request_invalid")
                return work_handoff_service().list_eligible_recipients(
                    principal, payload["workspace_id"], include_self=include_self
                )
            raise ValueError("work_handoff_request_invalid")
        if path in {"/work-intents/handoff", "/work-intents/inbox", "/work-intents/read"}:
            required_field = {
                "/work-intents/handoff": "snapshot",
                "/work-intents/inbox": "limit",
                "/work-intents/read": "handoff_id",
            }[path]
            allowed_fields = {"_authenticated_principal", "actor_user_id", required_field}
            if set(payload) != allowed_fields:
                raise ValueError("work_handoff_request_invalid")
            service = work_handoff_service()

            def can_access(selector: dict[str, Any]) -> bool:
                return can_access_handoff_artifact(principal, selector)

            if path == "/work-intents/inbox":
                return service.inbox(principal, payload["limit"])
            if path == "/work-intents/read":
                return service.read(principal, payload["handoff_id"], can_access)
            try:
                result = service.publish(principal, payload["snapshot"], can_access)
            except GovernanceConflictError as exc:
                return {"status": "conflict", "reason": str(exc)}
            if result.get("status") == "ok" and result.get("handoff_status") == "delivered":
                snapshot = payload["snapshot"]
                recipient_ids = [
                    str(item.get("ref") or "")
                    for item in snapshot.get("recipients", [])
                    if isinstance(item, dict) and item.get("kind") == "user" and str(item.get("ref") or "")
                ]
                dispatch_work_notification(recipient_ids, build_handoff_notification(principal, snapshot))
            return result
        if path in {"/work-intents/reply", "/work-intents/replies", "/work-intents/thread"}:
            required_field = {
                "/work-intents/reply": "reply",
                "/work-intents/replies": "limit",
                "/work-intents/thread": "thread_id",
            }[path]
            allowed_fields = {"_authenticated_principal", "actor_user_id", required_field}
            if set(payload) != allowed_fields:
                raise ValueError("work_handoff_request_invalid")
            service = work_handoff_service()

            def can_access(selector: dict[str, Any]) -> bool:
                return can_access_handoff_artifact(principal, selector)

            if path == "/work-intents/replies":
                return service.list_replies(principal, payload["limit"])
            if path == "/work-intents/thread":
                return service.thread(principal, payload["thread_id"], can_access)
            try:
                result = service.reply(principal, payload["reply"], can_access)
            except GovernanceConflictError as exc:
                return {"status": "conflict", "reason": str(exc)}
            if result.get("status") == "ok":
                reply_payload = payload["reply"] if isinstance(payload["reply"], dict) else {}
                notify_targets = [
                    str(uid) for uid in result.get("notify_user_ids", []) if str(uid).strip()
                ]
                dispatch_work_notification(
                    notify_targets,
                    {
                        "event_type": "work_intent_reply",
                        "reply_id": str(result.get("reply_id") or ""),
                        "handoff_id": str(result.get("handoff_id") or ""),
                        "thread_id": str(result.get("thread_id") or ""),
                        "workspace_id": str(result.get("workspace_id") or ""),
                        "handoff_title": str(result.get("handoff_title") or ""),
                        "collaboration_mode": str(result.get("collaboration_mode") or "handoff"),
                        "author_user_id": str(result.get("author_user_id") or principal.user_id),
                        "author_display_name": str(result.get("author_display_name") or ""),
                        "summary": str(result.get("summary") or ""),
                        "details": str(reply_payload.get("details") or "")[:12000],
                        "status_hint": str(result.get("status_hint") or "replied"),
                        "execution_agent": str(reply_payload.get("execution_agent") or ""),
                        "execution_mode": str(reply_payload.get("execution_mode") or ""),
                        "remote_session_id": str(reply_payload.get("remote_session_id") or ""),
                        "origin_session": result.get("origin_session") or {},
                        "created_at": str(result.get("created_at") or now_iso()),
                    },
                )
            return result
        if path == "/work-intents/status":
            fields = set(payload) - {"_authenticated_principal", "actor_user_id"}
            if not {"handoff_id", "status"}.issubset(fields) or not fields <= {"handoff_id", "status", "note"}:
                raise ValueError("work_handoff_status_request_invalid")
            return work_handoff_service().update_recipient_status(
                principal,
                str(payload["handoff_id"]),
                str(payload["status"]),
                str(payload.get("note") or ""),
            )
        if path == CONFLICT_PRESENCE_SYNC_PATH:
            return conflict_presence_service().sync_presence(principal, payload)
        if path == CONFLICT_PRESENCE_HEARTBEAT_PATH:
            repo_keys = payload.get("repo_keys") if isinstance(payload.get("repo_keys"), list) else []
            return conflict_presence_service().heartbeat_presence(
                principal,
                repo_keys=[str(item) for item in repo_keys],
            )
        if path == CONFLICT_PRESENCE_CLEAR_PATH:
            return conflict_presence_service().clear_presence(
                principal,
                repo_key=str(payload.get("repo_key") or ""),
            )
        if path == CONFLICT_CHECK_PATH:
            return conflict_presence_service().check_conflicts(principal, payload)
        if path == CONFLICT_REVIEWS_CREATE_PATH:
            result = conflict_presence_service().create_review(principal, payload)
            notify_peers = result.pop("notify_peers", []) if isinstance(result, dict) else []
            for peer_uid, notif in notify_peers:
                dispatch_work_notification([peer_uid], notif)
            return result
        if path == CONFLICT_REVIEWS_PENDING_PATH:
            return conflict_presence_service().list_pending_reviews_for_peer(
                principal,
                limit=int(payload.get("limit", 20) or 20),
            )
        if path == CONFLICT_REVIEWS_RESPOND_PATH:
            result = conflict_presence_service().respond_review(principal, payload)
            notify_req = result.pop("notify_requester", None) if isinstance(result, dict) else None
            if isinstance(notify_req, tuple) and len(notify_req) == 2:
                req_uid, req_notif = notify_req
                if req_uid:
                    dispatch_work_notification([req_uid], req_notif)
            return result
        if path == CONFLICT_REVIEWS_STATUS_PATH:
            return conflict_presence_service().get_review_status(
                principal,
                str(payload.get("review_id") or ""),
                consume_payloads=bool(payload.get("consume_payloads", True)),
            )
        if path == "/doctor/llm":
            require_closed_broker_llm_doctor_payload(payload)
            check_connection = payload["check_connection"]
            doctor = llm_doctor(
                check_connection=check_connection,
                timeout=(
                    BROKER_LLM_DOCTOR_PROVIDER_TIMEOUT_SECONDS
                    if check_connection
                    else None
                ),
            )
            return {
                "status": (
                    "ok" if doctor.get("status") == "ready" else "warning"
                ),
                "service_contract": broker_build_contract_payload()[
                    "service_contract"
                ],
                "build_contract": broker_build_contract_payload()[
                    "build_contract"
                ],
                "doctor_contract": BROKER_LLM_DOCTOR_CONTRACT,
                "execution": "broker_process",
                "check_connection": check_connection,
                "doctor": doctor,
            }
        if path == "/owner-endpoints/status":
            require_closed_endpoint_status_payload(payload)
            broker.register_owner_endpoint(
                endpoint_id=principal.endpoint_id,
                owner_user_id=principal.user_id,
                status=payload["status"],
                url=payload["url"] if "url" in payload else None,
                token=payload["token"] if "token" in payload else None,
            )
            if str(payload.get("status") or "") == "revoked":
                conflict_presence_service().clear_presence(principal)
            governance.scope_directory.resolve_owner_private_scope(principal)
            governance.scope_directory.resolve_owner_team_handbook_scope(
                principal
            )
            # Echo only the authenticated binding.  The Sidecar compares this
            # closed response with its immutable local Identity before it can
            # treat the endpoint as registered.  Request-body owner/team
            # claims are deliberately absent from this authenticated route.
            status_resp: dict[str, Any] = {
                "status": "ok",
                "endpoint_id": principal.endpoint_id,
                "owner_user_id": principal.user_id,
                "team_id": principal.team_id,
            }
            ep_entry = endpoint_credentials._read_state().get("endpoints", {}).get(principal.endpoint_id, {})
            prev_uid = str(ep_entry.get("previous_user_id") or "").strip() if isinstance(ep_entry, dict) else ""
            if prev_uid and prev_uid != principal.user_id:
                status_resp["previous_user_id"] = prev_uid
            return status_resp
        if path == "/user-distillation/route-permission/set":
            supplied = set(payload).difference(
                {"_authenticated_principal", "actor_user_id"}
            )
            if supplied != {"enabled"}:
                raise ValueError(
                    "user_distillation_route_permission_payload_invalid"
                )
            return governance.user_route_permissions.set_enabled(
                principal,
                payload["enabled"],
            )
        if path == "/user-distillation/route-permission/status":
            supplied = set(payload).difference(
                {"_authenticated_principal", "actor_user_id"}
            )
            if supplied:
                raise ValueError(
                    "user_distillation_route_permission_payload_invalid"
                )
            return governance.user_route_permissions.status(principal)
        # ------------------------------------------------------------------
        # v4 MD-First Playbooks API (personal workflow distillation)
        # ------------------------------------------------------------------
        if path == PLAYBOOKS_UPSERT_PATH:
            pb_payload = dict(payload.get("playbook") or payload)
            return governance.playbooks.upsert(
                principal, pb_payload, feedback_store=feedback_store()
            )
        if path == PLAYBOOKS_LIST_PATH:
            return governance.playbooks.list_playbooks(
                principal,
                project_id=str(payload.get("project_id") or ""),
                owner_user_id=str(payload.get("owner_user_id") or ""),
                kind=str(payload.get("kind") or ""),
                status=str(payload.get("status") or ""),
                query=str(payload.get("query") or ""),
                mine_only=bool(payload.get("mine_only", False)),
                offset=max(0, int(payload.get("offset", 0) or 0)),
                limit=max(0, int(payload.get("limit", 0) or 0)),
                summary_only=bool(payload.get("summary_only", False)),
                include_archived=bool(payload.get("include_archived", False)),
                include_body=bool(payload.get("include_body", False)),
                feedback_store=feedback_store(),
            )
        if path == PLAYBOOKS_SEARCH_PATH:
            return governance.playbooks.search(
                principal,
                query=str(payload.get("query") or ""),
                project_id=str(payload.get("project_id") or ""),
                owner_user_id=str(payload.get("owner_user_id") or ""),
                kind=str(payload.get("kind") or ""),
                include_draft=bool(payload.get("include_draft", True)),
                limit=int(payload.get("limit", 6) or 6),
                include_body=bool(payload.get("include_body", False)),
                feedback_store=feedback_store(),
            )
        if path == PLAYBOOKS_READ_PATH:
            try:
                res = governance.playbooks.read(
                    principal, str(payload.get("playbook_id") or payload.get("id") or "")
                )
            except VaultNotFoundError:
                return {"status": "not_found"}
            except PlaybookAuthorizationError as exc:
                raise PermissionError(str(exc)) from exc
            pb = res.get("playbook") if isinstance(res, Mapping) else None
            if isinstance(pb, Mapping):
                try:
                    feedback_store().record_cross_member_reuse(
                        team_id=principal.team_id,
                        resource_id=str(pb.get("id") or ""),
                        owner_user_id=str(pb.get("owner_user_id") or ""),
                        consumer_user_id=principal.user_id,
                        title=str(pb.get("title") or ""),
                        resource_kind=str(pb.get("kind") or "playbook"),
                    )
                except Exception:
                    pass
            return res
        if path == PLAYBOOKS_ACTION_PATH:
            pb_id = str(payload.get("playbook_id") or payload.get("id") or "")
            op = str(payload.get("action") or "")
            updates = (
                dict(payload.get("updates"))
                if isinstance(payload.get("updates"), Mapping)
                else {
                    k: v
                    for k, v in payload.items()
                    if k not in {"playbook_id", "id", "action", "expected_revision", "_authenticated_principal", "actor_user_id"}
                }
            )
            exp_rev = payload.get("expected_revision")
            try:
                res = governance.playbooks.apply_action(
                    principal,
                    pb_id,
                    op,
                    updates=updates,
                    expected_revision=(int(exp_rev) if exp_rev is not None else None),
                )
                broker._audit(
                    "playbook_action",
                    principal.user_id,
                    pb_id,
                    "allow",
                    f"playbook_{op}",
                    {
                        "action": op,
                        "previous_revision": res.get("previous_revision"),
                    },
                )
                return res
            except VaultNotFoundError:
                return {"status": "not_found"}
            except PlaybookAuthorizationError as exc:
                broker._audit("playbook_action", principal.user_id, pb_id, "deny", str(exc), {"action": op})
                raise PermissionError(str(exc)) from exc
            except VaultConflictError as exc:
                raise HttpConflictError(str(exc)) from exc
        if path == PLAYBOOKS_DELETE_PATH:
            pb_id = str(payload.get("playbook_id") or payload.get("id") or "")
            try:
                res = governance.playbooks.apply_action(principal, pb_id, "delete")
                broker._audit("playbook_action", principal.user_id, pb_id, "allow", "playbook_delete", {"action": "delete"})
                return res
            except VaultNotFoundError:
                return {"status": "not_found"}
            except PlaybookAuthorizationError as exc:
                raise PermissionError(str(exc)) from exc
        if path == PLAYBOOKS_ANCHOR_HEALTH_PATH:
            maintainer_project_ids = {
                str(proj.project_id)
                for proj in broker.list_projects()
                if any(
                    str(getattr(m, "user_id", "")) == principal.user_id
                    for m in (getattr(proj, "maintainers", None) or ())
                )
            }
            admin_ids = set(broker.team_admin_user_ids())
            is_admin = "admin" in set(principal.roles) or (
                bool(admin_ids) and principal.user_id in admin_ids
            )
            return governance.playbooks.report_anchor_health(
                principal,
                list(payload.get("reports") or []),
                maintainer_project_ids=maintainer_project_ids,
                is_admin=is_admin,
            )
        if path == PLAYBOOKS_STALE_SUMMARY_PATH:
            return governance.playbooks.stale_summary(
                principal,
                project_id=str(payload.get("project_id") or ""),
                limit=int(payload.get("limit", 10) or 10),
                feedback_store=feedback_store(),
            )

        # ------------------------------------------------------------------
        # v4 MD-First Direct Designs API
        # ------------------------------------------------------------------
        if path == DESIGNS_LIST_PATH:
            return governance.designs.list_designs(
                principal,
                project_id=str(payload.get("project_id") or ""),
                domain=str(payload.get("domain") or ""),
                include_archived=bool(payload.get("include_archived", False)),
                include_body=bool(payload.get("include_body", False)),
            )
        if path == DESIGNS_SEARCH_PATH:
            return governance.designs.search_resources(
                principal,
                query=str(payload.get("query") or ""),
                limit=int(payload.get("limit", 10) or 10),
            )
        if path == DESIGNS_READ_PATH:
            res = governance.designs.read(
                principal,
                str(payload.get("design_id") or payload.get("canonical_resource_id") or ""),
                operation=str(payload.get("operation") or "full_text"),
            )
            if isinstance(res, Mapping) and res.get("status") == "ok":
                manifest = res.get("manifest") if isinstance(res.get("manifest"), Mapping) else {}
                owner_uid = str(
                    manifest.get("owner_user_id")
                    or res.get("owner_user_id")
                    or ""
                ).strip()
                if owner_uid:
                    try:
                        feedback_store().record_cross_member_reuse(
                            team_id=principal.team_id,
                            resource_id=str(
                                res.get("design_id")
                                or res.get("canonical_resource_id")
                                or payload.get("design_id")
                                or ""
                            ),
                            owner_user_id=owner_uid,
                            consumer_user_id=principal.user_id,
                            title=str(manifest.get("title") or res.get("title") or ""),
                            resource_kind="design",
                        )
                    except Exception:
                        pass
            return res
        if path == WEB_IMPACT_SUMMARY_PATH:
            days = int(payload.get("days", 7) or 7)
            limit = int(payload.get("limit", 6) or 6)
            return {
                "status": "ok",
                "owner_user_id": principal.user_id,
                **feedback_store().owner_impact_summary(
                    team_id=principal.team_id,
                    owner_user_id=principal.user_id,
                    days=days,
                    limit=limit,
                ),
            }
        if path == DESIGNS_UPSERT_PATH:
            design_id = str(
                payload.get("design_id")
                or payload.get("canonical_resource_id")
                or ""
            ).strip()
            manifest_in = dict(payload.get("manifest") or {})
            for k in ("title", "summary", "description", "design_domain", "project_id", "governed_scope_ref", "tags", "intents", "module_terms"):
                if k in payload and k not in manifest_in:
                    manifest_in[k] = payload[k]
            exp_rev = payload.get("expected_revision")
            try:
                doc = governance.designs.upsert_design_by_member(
                    principal,
                    design_id=design_id,
                    manifest=manifest_in,
                    content=str(payload.get("body") or payload.get("content") or ""),
                    expected_revision=(int(exp_rev) if exp_rev is not None else None),
                )
            except GeneratedAssetAuthorizationError as exc:
                broker._audit("design_upsert", principal.user_id, design_id or "new", "deny", str(exc))
                raise PermissionError(str(exc)) from exc
            except VaultConflictError as exc:
                raise HttpConflictError(str(exc)) from exc
            broker._audit(
                "design_upsert",
                principal.user_id,
                doc.doc_id,
                "allow",
                "design_upserted",
                {"project_id": str(doc.frontmatter.get("project_id") or ""), "revision": doc.revision},
            )
            return {"status": "ok", "design": doc.as_dict(include_body=True)}
        if path == DESIGNS_ACTION_PATH:
            design_id = str(payload.get("design_id") or payload.get("canonical_resource_id") or "")
            op = str(payload.get("action") or "")
            updates = (
                dict(payload.get("updates"))
                if isinstance(payload.get("updates"), Mapping)
                else {
                    k: v
                    for k, v in payload.items()
                    if k not in {"design_id", "canonical_resource_id", "action", "expected_revision", "_authenticated_principal", "actor_user_id"}
                }
            )
            exp_rev = payload.get("expected_revision")
            # Determine whether caller is host/team admin OR project maintainer for this design's project
            is_admin = broker.project_service.is_admin_user(principal.user_id, roles=principal.roles)
            is_maintainer_or_admin = is_admin
            if not is_maintainer_or_admin:
                existing_design = governance.designs.vault.get(design_id)
                proj_id = (
                    str(existing_design.frontmatter.get("project_id") or "").strip()
                    if existing_design is not None
                    else ""
                )
                proj = broker.registry.find_project(proj_id) if proj_id else None
                if proj is not None and broker.project_service.can_manage_project(
                    proj, principal.user_id, roles=principal.roles
                ):
                    is_maintainer_or_admin = True
            try:
                res = governance.designs.apply_design_action(
                    principal,
                    design_id,
                    op,
                    updates=updates,
                    expected_revision=(int(exp_rev) if exp_rev is not None else None),
                    is_maintainer_or_admin=is_maintainer_or_admin,
                )
                broker._audit(
                    "design_action",
                    principal.user_id,
                    design_id,
                    "allow",
                    f"design_{op}",
                    {
                        "action": op,
                        "previous_revision": res.get("previous_revision"),
                        "snapshot": res.get("snapshot", ""),
                    },
                )
                return res
            except VaultNotFoundError:
                return {"status": "not_found"}
            except GeneratedAssetAuthorizationError as exc:
                broker._audit("design_action", principal.user_id, design_id, "deny", str(exc), {"action": op})
                raise PermissionError(str(exc)) from exc
            except VaultConflictError as exc:
                raise HttpConflictError(str(exc)) from exc

        # ------------------------------------------------------------------
        # v4 Plane-Isolated Admin Controls (Identity Plane Always Protected)
        # ------------------------------------------------------------------
        if path == ADMIN_PLANES_STATUS_PATH:
            return governance.plane_manager.status()
        if path == ADMIN_PLANES_REINDEX_PATH:
            return governance.plane_manager.reindex(str(payload.get("plane") or "all"))
        if path == ADMIN_PLANES_RESET_PATH:
            # Restrict destructive plane reset to host/team admin
            admin_ids = set(broker.team_admin_user_ids())
            is_admin = (
                "admin" in set(principal.roles)
                or principal.user_id in admin_ids
            )
            if not is_admin:
                # Allow team owner who owns broker local identity file on host machine
                try:
                    host_ident = json.loads(broker.paths.identity.read_text(encoding="utf-8-sig"))
                    is_admin = str(host_ident.get("user_id") or "") == principal.user_id
                except (OSError, ValueError):
                    is_admin = False
            if not is_admin:
                return {
                    "status": "forbidden",
                    "reason": "admin_plane_reset_requires_host_or_admin",
                }
            if payload.get("confirmed") is not True:
                return {
                    "status": "confirmation_required",
                    "reason": "admin_plane_reset_confirmation_required",
                }
            try:
                return governance.plane_manager.reset(
                    str(payload.get("plane") or ""),
                    project_id=(str(payload.get("project_id") or "").strip() or None),
                )
            except PermissionError as exc:
                return {"status": "forbidden", "reason": str(exc)}
            except ValueError as exc:
                return {"status": "invalid_request", "reason": str(exc)}

        if path == "/generated/proposals/submit":
            return governance.proposal_engine.submit(principal, payload["proposal"])
        if path == "/governed-scopes/catalog":
            expected_revision = payload.get("expected_catalog_revision")
            return governance.scope_directory.list_authorized_governed_scopes(
                principal,
                "read",
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 200) or 200),
                expected_catalog_revision=(
                    int(expected_revision) if expected_revision is not None else None
                ),
            )
        if path == "/generated/proposals/status":
            route_scope = str(payload["route_scope"])
            return governance.proposal_engine.get_status(
                principal,
                route_scope=route_scope,
                proposal_id=str(payload["proposal_id"]),
                proposal_payload_hash=str(payload.get("proposal_payload_hash", "")),
            ) or {"status": "not_found"}
        if path == "/generated/proposals/receipt":
            receipt = governance.proposal_engine.get_receipt(
                principal,
                proposal_id=str(payload["proposal_id"]),
                proposal_payload_hash=str(payload.get("proposal_payload_hash", "")),
            )
            return receipt or {"status": "not_found"}
        if path == "/generated/reviews/list":
            return governance.generated_repository.list_open_reviews(
                principal,
                str(payload["route_scope"]),
                cursor=str(payload.get("cursor", "")),
                limit=int(payload.get("limit", 100) or 100),
            )
        if path == "/generated/reviews/resolve":
            return governance.proposal_engine.resolve_review(principal, payload["command"])
        if path == "/generated/catalog":
            route_scope = str(payload["route_scope"])
            return governance.generated_repository.list_generated_route_assets(
                principal,
                route_scope=route_scope,
                resource_type=str(payload.get("resource_type", "")),
                governed_scope_ref=str(payload.get("governed_scope_ref", "")),
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 100) or 100),
                catalog_snapshot_id=str(payload.get("catalog_snapshot_id", "")),
            )
        if path == "/generated/changes":
            route_scope = str(payload["route_scope"])
            return governance.generated_repository.read_change_feed(
                principal,
                route_scope=route_scope,
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 200) or 200),
            )
        if path == "/generated/read":
            canonical_resource_id = str(payload["canonical_resource_id"])
            generated_operation = str(payload.get("operation", "full_text"))
            generated_query = payload.get("query", "")
            if generated_operation == "search":
                validate_search_query(
                    generated_query,
                    allow_empty=False,
                    reason_prefix="generated_read_query",
                )
            exact = payload.get("exact_revision")
            return governance.generated_repository.read(
                principal,
                canonical_resource_id,
                requested_head=str(payload.get("requested_head", "")),
                exact_revision=int(exact) if exact is not None else None,
                operation=generated_operation,
                scope_ref=str(payload.get("scope_ref", "")),
                grant_id=str(payload.get("grant_id", "")),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                query=str(generated_query),
            )
        if path == "/generated/design-member/resolve":
            operation_value = payload.get("operation")
            if not isinstance(operation_value, str):
                raise ValueError("design_member_operation_required")
            operation = operation_value
            operation_fields: set[str] = set()
            if operation == "search":
                operation_fields = {"query", "max_results"}
            elif operation in {"line_range", "full_text"}:
                operation_fields = {"start_line", "line_count"}
            require_closed_design_member_http_payload(
                payload,
                allowed_fields={
                    "parent_exact_selector",
                    "member_canonical_view_id",
                    "operation",
                    *operation_fields,
                },
            )
            if governance.design_member_resolver is None:
                raise RuntimeError("design_member_resolver_not_configured")
            parent_selector = payload.get("parent_exact_selector")
            if not isinstance(parent_selector, Mapping):
                raise ValueError(
                    "design_member_parent_exact_selector_object_required"
                )
            member_canonical_view_id = payload.get(
                "member_canonical_view_id"
            )
            if (
                not isinstance(member_canonical_view_id, str)
                or not member_canonical_view_id.startswith("cview_")
            ):
                raise ValueError(
                    "design_member_canonical_view_id_required"
                )
            query_value = payload.get("query", "")
            if not isinstance(query_value, str):
                raise ValueError("design_member_query_string_required")
            if operation == "search":
                validate_search_query(
                    query_value,
                    allow_empty=False,
                    reason_prefix="design_member_query",
                )
            return governance.design_member_resolver.resolve(
                principal,
                parent_exact_selector=parent_selector,
                member_canonical_view_id=member_canonical_view_id,
                operation=operation,
                query=query_value,
                start_line=payload.get("start_line", 1),
                line_count=payload.get("line_count", 80),
                max_results=payload.get("max_results", 20),
            )
        if path == "/artifacts/commands/submit":
            require_closed_artifact_command_http_payload(payload, "submit")
            command = dict(payload["command"])
            return governance.artifact_registry.submit_command(
                str(command["command_id"]),
                str(command["command_payload_hash"]),
                str(command["operation"]),
                dict(command["payload"]),
                governance.artifact_command_principal(
                    principal,
                    str(command["operation"]),
                ),
            )
        if path == "/artifacts/commands/status":
            require_closed_artifact_command_http_payload(payload, "status")
            return governance.artifact_registry.get_status(
                str(payload["command_id"]),
                governance.artifact_principal(principal),
            )
        if path == "/artifacts/commands/list":
            require_closed_artifact_command_http_payload(payload, "list")
            return governance.list_pending_artifact_commands(
                principal,
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 100) or 100),
            )
        if path == "/artifacts/commands/receipt":
            require_closed_artifact_command_http_payload(payload, "receipt")
            return governance.artifact_registry.get_terminal_receipt(
                str(payload["command_id"]),
                governance.artifact_principal(principal),
            ) or {"status": "not_ready"}
        if path == "/artifacts/commands/withdraw":
            require_closed_artifact_command_http_payload(payload, "withdraw")
            return governance.withdraw_artifact_command(
                principal,
                str(payload["command_id"]),
                int(payload["expected_status_cursor"]),
            )
        if path == "/artifacts/commands/cancel":
            require_closed_artifact_command_http_payload(payload, "cancel")
            return governance.cancel_artifact_command(
                principal,
                str(payload["command_id"]),
                int(payload["expected_status_cursor"]),
            )
        if path == "/artifacts/reviews/list":
            require_closed_artifact_command_http_payload(payload, "reviews_list")
            return governance.list_artifact_reviews(
                principal,
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 100) or 100),
            )
        if path == "/artifacts/reviews/resolve":
            require_closed_artifact_command_http_payload(payload, "resolve")
            return governance.resolve_artifact_review(
                principal,
                str(payload["command_id"]),
                str(payload["decision"]),
                int(payload["expected_status_cursor"]),
            )
        if path == "/artifacts/grants/directives":
            return {
                "items": governance.artifact_registry.pending_read_grant_directives(
                    governance.artifact_principal(principal)
                )
            }
        if path == "/artifacts/grants/ack":
            acknowledgement = payload.get("acknowledgement")
            if not isinstance(acknowledgement, dict):
                raise ValueError("artifact_grant_acknowledgement_object_required")
            return governance.artifact_registry.acknowledge_read_grant_directive(
                governance.artifact_principal(principal),
                acknowledgement,
            )
        if path == "/artifacts/catalog":
            return governance.artifact_registry.catalog_reconcile(
                governance.artifact_principal(principal, "discover"),
                cursor=str(payload.get("cursor", "")),
                limit=int(payload.get("limit", 100) or 100),
                reconciliation_high_watermark=(
                    int(payload["reconciliation_high_watermark"])
                    if payload.get("reconciliation_high_watermark") is not None
                    else None
                ),
                catalog_snapshot_id=str(payload.get("catalog_snapshot_id", "")),
            )
        if path == "/artifacts/changes":
            return governance.artifact_registry.list_change_feed(
                governance.artifact_principal(principal, "discover"),
                after_cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 100) or 100),
            )
        if path == "/artifacts/read-binding":
            return to_plain(
                governance.artifact_registry.select_read_binding(
                    str(payload["canonical_view_id"]),
                    governance.artifact_principal(principal),
                    str(payload.get("operation", "full_text")),
                    str(payload["expected_full_content_digest"]),
                    acl_version=str(payload["acl_version"]),
                    expected_canonical_view_revision=int(
                        payload["expected_canonical_view_revision"]
                    ),
                )
            )
        if path == "/artifacts/read-through":
            canonical_view_id = str(payload["canonical_view_id"])
            artifact_operation = str(payload.get("operation", "full_text"))
            artifact_query = payload.get("query", "")
            if artifact_operation == "search":
                validate_search_query(
                    artifact_query,
                    allow_empty=False,
                    reason_prefix="artifact_read_query",
                )
            decision = governance.artifact_registry.select_read_binding(
                canonical_view_id,
                governance.artifact_principal(principal),
                artifact_operation,
                str(payload["expected_full_content_digest"]),
                acl_version=str(payload["acl_version"]),
                expected_canonical_view_revision=int(
                    payload["expected_canonical_view_revision"]
                ),
            )
            return broker.read_authorized_artifact_binding(
                to_plain(decision),
                identity_from_dict(
                    {
                        "user_id": principal.user_id,
                        "local_device_id": principal.endpoint_id,
                        "team_id": principal.team_id,
                    }
                ),
                operation=artifact_operation,
                query=str(artifact_query),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                max_results=int(payload.get("max_results", 20) or 20),
                nonce=str(payload.get("nonce", "")),
                progressive=True,
            )
        if path == "/resources/publish":
            return broker.publish_resource(
                manifest_from_dict(payload["resource"]),
                identity_for_principal(principal),
            )
        if path == "/resources/revoke":
            return broker.revoke_resource(
                payload["resource_id"],
                identity_for_principal(principal),
            )
        if path == "/resources/design-subjects/resolve":
            subjects = validate_design_subject_resolution_request(
                payload.get("request", {})
            )
            _workspace, required_project_scope_refs = governed_search_context(
                principal,
                payload.get("workspace"),
                "workspace",
            )
            return resolve_design_subjects(
                artifact_registry=governance.artifact_registry,
                generated_repository=governance.generated_repository,
                artifact_principal=governance.artifact_principal(
                    principal,
                    "search",
                ),
                generated_principal=principal,
                subjects=subjects,
                required_governed_scope_refs=required_project_scope_refs,
            )
        if path in {"/resources/search", "/web/resources"}:
            query_value = payload.get("query", "")
            validate_search_query(query_value)
            identity = identity_for_principal(principal)
            requested_scope = str(payload.get("scope", "all"))
            if path == "/web/resources" and requested_scope != "project":
                raise PermissionError("web_project_scope_required")
            workspace, required_project_scope_refs = governed_search_context(
                principal,
                payload.get("workspace"),
                requested_scope,
            )
            page_limit = int(payload.get("limit", 10) or 10)
            web_section = (
                str(payload.get("section") or "all").strip().casefold()
                if path == "/web/resources"
                else "all"
            )
            if web_section not in {"all", "docs", "designs", "summary"}:
                web_section = "all"
            web_offset = max(0, int(payload.get("offset", 0) or 0)) if path == "/web/resources" else 0
            web_resource_type = (
                str(payload.get("resource_type") or "").strip().casefold()
                if path == "/web/resources"
                else ""
            )
            web_context_filter = (
                str(payload.get("context_filter") or "").strip().casefold()
                if path == "/web/resources"
                else ""
            )
            web_owner_user_id = (
                str(payload.get("owner_user_id") or "").strip()
                if path == "/web/resources"
                else ""
            )
            web_include_archived = (
                bool(payload.get("include_archived", True))
                if path == "/web/resources"
                else True
            )
            need_generic = (path != "/web/resources") or web_section in {"all", "docs", "summary"}
            need_generated = (path != "/web/resources") or web_section in {"all", "designs", "summary"}
            if path == "/web/resources" and web_section in {"docs", "designs"}:
                paged_fetch_depth = max(512, min(1000, web_offset + max(1, page_limit) + 64))
            elif path == "/web/resources" and web_section == "summary":
                paged_fetch_depth = 512
            else:
                paged_fetch_depth = max(1, min(page_limit, 100))

            if need_generic:
                try:
                    manifest_catalog = broker.search_resources(
                        identity,
                        workspace,
                        query=query_value,
                        scope=requested_scope,
                        limit=min(100, paged_fetch_depth),
                        rerank=payload.get("rerank", "auto"),
                    )
                except Exception as exc:
                    manifest_catalog = search_plane_failure_payload(
                        "generic", exc
                    )
            else:
                manifest_catalog = {
                    "status": "ok",
                    "resources": [],
                    "query_plan": {},
                    "candidate_pool_size": 0,
                    "candidate_scan_budget": 1,
                    "candidate_scanned": 0,
                    "truncated": False,
                    "index_kind": "generic_skipped_by_section.v1",
                    "catalog_version": "generic:skipped",
                    "permission_version": "generic:skipped",
                }
            query_plan = dict(manifest_catalog.get("query_plan", {}))
            internal_design_limit = (
                paged_fetch_depth
                if (path == "/web/resources" and web_section in {"docs", "designs", "summary"})
                else design_search_plane_limit(
                    page_limit,
                    query_value,
                    query_plan,
                )
            )
            artifact_search_principal = governance.artifact_principal(
                principal, "search"
            )
            artifact_kwargs: dict[str, Any] = {}
            if path == "/web/resources":
                if web_section == "docs":
                    artifact_kwargs["section_filter"] = "documents"
                    artifact_kwargs["scan_budget"] = max(256, min(1024, paged_fetch_depth + 64))
                elif web_section == "designs":
                    artifact_kwargs["section_filter"] = "designs"
                    artifact_kwargs["scan_budget"] = max(256, min(1024, paged_fetch_depth + 64))
                elif web_section == "summary":
                    artifact_kwargs["separate_designs"] = True
                    artifact_kwargs["scan_budget"] = 1024
                else:
                    artifact_kwargs["separate_designs"] = True
            try:
                artifacts = governance.artifact_registry.search_resources(
                    artifact_search_principal,
                    query=query_value,
                    scope=requested_scope,
                    limit=internal_design_limit,
                    required_governed_scope_refs=(
                        required_project_scope_refs
                    ),
                    **artifact_kwargs,
                )
            except Exception as exc:
                artifacts = search_plane_failure_payload("artifact", exc)
            if need_generated:
                try:
                    generated = governance.generated_repository.search_resources(
                        principal,
                        query=query_value,
                        scope=requested_scope,
                        limit=min(100, internal_design_limit),
                        route_scopes=("design_thinking",),
                        required_governed_scope_refs=(
                            required_project_scope_refs
                        ),
                    )
                except Exception as exc:
                    generated = search_plane_failure_payload("generated", exc)
            else:
                generated = {
                    "status": "ok",
                    "plane": "generated",
                    "resources": [],
                    "items": [],
                    "count": 0,
                    "candidate_scan_budget": 1,
                    "candidate_scanned": 0,
                    "candidate_total_hint": 0,
                    "truncated": False,
                    "index_kind": "designs_vault_skipped_by_section.v1",
                    "catalog_version": "designs_vault:skipped",
                    "permission_version": "designs_vault:skipped",
                }
            # A generic record must never shadow any canonical Generated id,
            # including an asset that is not visible through this endpoint
            # (for example a User Handbook card).  Keep the planes disjoint at
            # the merge boundary instead of hydrating an untrusted fallback.
            generic_resources: list[dict[str, Any]] = []
            for item in manifest_catalog.get("resources", []):
                try:
                    generated_shadow = (
                        governance.generated_repository.get_manifest(
                            str(item.get("resource_id", ""))
                        )
                        is not None
                    )
                except Exception:
                    # A broken Generated authority cannot authorize a same-id
                    # Generic fallback.  Drop only the ambiguous candidate;
                    # other healthy Generic results remain available.
                    generated_shadow = True
                if not generated_shadow:
                    generic_resources.append(dict(item))
            combined = {
                str(item.get("resource_id", "")): dict(item)
                for item in [
                    *generic_resources,
                    *artifacts.get("resources", []),
                    *generated.get("resources", []),
                ]
                if item.get("resource_id")
            }
            fb_store = feedback_store()
            fb_signals = fb_store.get_signals(
                principal.team_id,
                list(combined.keys()),
                viewer_user_id=principal.user_id,
            )
            for rid, item in combined.items():
                signal = fb_signals.get(rid)
                if signal:
                    item["feedback"] = signal
                    override = str(signal.get("summary_override") or "").strip()
                    if override:
                        item.setdefault("original_summary", str(item.get("summary") or ""))
                        item["summary"] = override

            def _combined_text(entry: Mapping[str, Any]) -> str:
                return " ".join(
                    [
                        str(entry.get("title") or ""),
                        str(entry.get("summary") or ""),
                        " ".join(str(t) for t in (entry.get("tags") or []) if isinstance(t, str)),
                        str(entry.get("evolution_excerpt") or ""),
                    ]
                )

            if combined:
                hybrid_ranked = hybrid_rerank_candidates(
                    query_value,
                    list(combined.values()),
                    text_fn=_combined_text,
                    sparse_score_fn=lambda entry: float(entry.get("score", 0) or 0),
                    feedback_multiplier_fn=lambda entry: fb_store.score_multiplier(
                        entry.get("feedback") if isinstance(entry.get("feedback"), Mapping) else None
                    ),
                )
                ranked_resources = []
                for fused_score, sem_score, entry in hybrid_ranked:
                    orig_score = float(entry.get("score", 0) or 0)
                    mult = fb_store.score_multiplier(
                        entry.get("feedback") if isinstance(entry.get("feedback"), Mapping) else None
                    )
                    entry["sparse_score"] = orig_score
                    entry["semantic_score"] = sem_score
                    entry["hybrid_score"] = fused_score
                    entry["score"] = round(
                        max(0.01, (orig_score + (1.5 * sem_score if query_value.strip() else 0.0)) * mult),
                        4,
                    )
                    ranked_resources.append(entry)
                ranked_resources.sort(
                    key=lambda item: (
                        -float(item.get("score", 0) or 0),
                        -float(item.get("hybrid_score", 0) or 0),
                        str(item.get("title", "")),
                        str(item.get("resource_id", "")),
                    ),
                )
            else:
                ranked_resources = []
            ranked_resources, design_judgment = apply_design_search_judgment(
                query=query_value,
                query_plan=query_plan,
                resources=ranked_resources,
                rerank=str(payload.get("rerank", "auto")),
                permission_version=(
                    f"{artifacts.get('permission_version', '')}|"
                    f"{generated.get('permission_version', '')}"
                ),
                cache_root=(
                    governance.generated_repository.team_root
                    / "indexes"
                    / "generated-route-search"
                    / "design_thinking"
                    / "semantic-cache"
                ),
                cache_store=governance.generated_repository.store,
            )
            resources = ranked_resources[: max(1, min(page_limit, 100))]
            source_statistics, truncated = aggregate_search_source_statistics(
                manifest_catalog,
                artifacts,
                generated,
            )
            web_limits = {}
            if path == "/web/resources":
                limit = max(1, min(page_limit, 100))
                has_query = bool(str(query_value or "").strip())
                documents, raw_designs = [], []
                for resource in ranked_resources:
                    metadata = resource.get("source", {}).get("metadata", {})
                    selector = resource.get("exact_selector", {})
                    is_design = selector.get("plane") == "generated" or metadata.get("route_scope") == "design_thinking"
                    (raw_designs if is_design else documents).append(resource)

                if not has_query:
                    documents.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)

                # Fold sibling design_thinking sub-docs under the same
                # (scope_ref, design_domain, design_object_key) into one
                # primary system entry with its sub-docs in design_artifact_members,
                # so the UI never displays 5 duplicate-titled rows for one system.
                designs: list[dict[str, Any]] = []
                deferred_member_expansions: list[tuple[dict[str, Any], str, str, list[str], list[dict[str, Any]], set[str], Any, set[str]]] = []
                if web_section in {"all", "designs", "summary"} and raw_designs:
                    grouped_designs: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
                    ungrouped_designs: list[dict[str, Any]] = []
                    for item in raw_designs:
                        meta = (item.get("source") or {}).get("metadata") or {}
                        sel = item.get("exact_selector") or {}
                        obj_key = str(meta.get("design_object_key") or "").strip()
                        dom = str(meta.get("design_domain") or "").strip()
                        sref = str(sel.get("scope_ref") or meta.get("governed_scope_ref") or "").strip()
                        if obj_key and sref:
                            grouped_designs.setdefault((sref, dom, obj_key), []).append(item)
                        else:
                            ungrouped_designs.append(item)

                    for group_items in grouped_designs.values():
                        # Prefer AI-distilled MD evolution card (`plane == "generated"`) as primary
                        group_items.sort(
                            key=lambda r: (
                                0 if (r.get("exact_selector") or {}).get("plane") == "generated" else 1,
                                str(r.get("updated_at") or ""),
                            ),
                            reverse=False,
                        )
                        # For non-generated-only groups, newest artifact first
                        if (group_items[0].get("exact_selector") or {}).get("plane") != "generated":
                            group_items.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)
                        primary = dict(group_items[0])
                        primary_sel = primary.get("exact_selector") or {}
                        primary_plane = primary_sel.get("plane")
                        primary_meta = (primary.get("source") or {}).get("metadata") or {}
                        primary_sref = str(
                            primary_sel.get("scope_ref")
                            or primary_meta.get("governed_scope_ref")
                            or ""
                        ).strip()
                        primary_obj_key = str(
                            primary_meta.get("design_object_key") or ""
                        ).strip()
                        folded_members: list[dict[str, Any]] = []
                        seen_view_ids: set[str] = set()
                        parent_view_ids: set[str] = set()
                        primary_vid = str(
                            primary_sel.get("canonical_view_id")
                            or primary_meta.get("canonical_view_id")
                            or ""
                        )
                        if primary_plane == "artifact" and primary_vid:
                            seen_view_ids.add(primary_vid)
                            parent_view_ids.add(primary_vid)

                        def _member_title(raw_title: Any, binding_disp: str) -> str:
                            cleaned = str(raw_title or "").strip()
                            if cleaned:
                                return cleaned
                            return Path(binding_disp).name if binding_disp else "子文档"

                        def _make_normalizer(p_sref: str, p_plane: Any) -> Any:
                            def _normalize_member(entry: Mapping[str, Any]) -> dict[str, Any]:
                                ref = dict(entry.get("artifact_ref") or {})
                                bdisp = str(entry.get("binding_display") or "")
                                vid = str(
                                    entry.get("canonical_view_id")
                                    or ref.get("artifact_view_id")
                                    or (entry.get("exact_selector") or {}).get("canonical_view_id")
                                    or ""
                                )
                                rid = str(
                                    entry.get("canonical_resource_id")
                                    or ref.get("artifact_id")
                                    or (entry.get("exact_selector") or {}).get("canonical_resource_id")
                                    or ""
                                )
                                digest = str(
                                    entry.get("full_version_digest")
                                    or (entry.get("exact_selector") or {}).get("content_digest")
                                    or ""
                                )
                                sref_val = str(
                                    entry.get("governed_scope_ref")
                                    or (entry.get("exact_selector") or {}).get("scope_ref")
                                    or p_sref
                                )
                                normalized: dict[str, Any] = {
                                    "title": _member_title(entry.get("title"), bdisp),
                                    "binding_display": bdisp,
                                    "summary": str(entry.get("summary") or ""),
                                    "document_role": str(entry.get("document_role") or "unknown"),
                                    "canonical_resource_id": rid,
                                    "canonical_view_id": vid,
                                    "full_version_digest": digest,
                                    "governed_scope_ref": sref_val,
                                }
                                if p_plane != "generated":
                                    if isinstance(entry.get("exact_selector"), Mapping):
                                        normalized["exact_selector"] = dict(entry["exact_selector"])
                                    if entry.get("allowed_read_operations"):
                                        normalized["allowed_read_operations"] = list(
                                            entry["allowed_read_operations"]
                                        )
                                return normalized
                            return _normalize_member

                        normalizer = _make_normalizer(primary_sref, primary_plane)

                        def _add_member(
                            entry: Mapping[str, Any],
                            members_out: list[dict[str, Any]] = folded_members,
                            seen_ids: set[str] = seen_view_ids,
                            norm_fn: Any = normalizer,
                            *,
                            prefer_newer: bool = False,
                        ) -> None:
                            normalized = norm_fn(entry)
                            vid = str(normalized.get("canonical_view_id") or "")
                            if vid and vid in seen_ids:
                                if prefer_newer:
                                    for idx, existing_item in enumerate(members_out):
                                        if str(existing_item.get("canonical_view_id") or "") == vid:
                                            merged_item = dict(existing_item)
                                            if normalized.get("full_version_digest"):
                                                merged_item["full_version_digest"] = normalized["full_version_digest"]
                                            if normalized.get("summary") and not merged_item.get("summary"):
                                                merged_item["summary"] = normalized["summary"]
                                            if normalized.get("exact_selector"):
                                                merged_item["exact_selector"] = normalized["exact_selector"]
                                            if normalized.get("allowed_read_operations"):
                                                merged_item["allowed_read_operations"] = normalized["allowed_read_operations"]
                                            members_out[idx] = merged_item
                                            break
                                return
                            if vid:
                                seen_ids.add(vid)
                            members_out.append(normalized)

                        live_refreshed_vids: set[str] = set()
                        for sib in group_items[1:]:
                            sib_sel = sib.get("exact_selector") or {}
                            if sib_sel.get("plane") != "artifact":
                                continue
                            sib_src = sib.get("source") or {}
                            sib_meta = sib_src.get("metadata") or {}
                            binding_disp = str(sib_src.get("path_display") or sib_meta.get("binding_display") or "")
                            sib_vid = str(sib_sel.get("canonical_view_id") or sib_meta.get("canonical_view_id") or "")
                            if sib_vid:
                                parent_view_ids.add(sib_vid)
                                live_refreshed_vids.add(sib_vid)
                            summary_txt = str(sib.get("summary") or sib.get("description") or "")
                            _add_member(
                                {
                                    "title": _member_title(sib.get("title"), binding_disp),
                                    "binding_display": binding_disp,
                                    "summary": summary_txt,
                                    "document_role": str(sib_meta.get("document_role") or "unknown"),
                                    "canonical_resource_id": str(sib_sel.get("canonical_resource_id") or sib_meta.get("canonical_resource_id") or ""),
                                    "canonical_view_id": sib_vid,
                                    "full_version_digest": str(sib_sel.get("content_digest") or sib_meta.get("full_content_digest") or ""),
                                    "governed_scope_ref": str(sib_sel.get("scope_ref") or sib_meta.get("governed_scope_ref") or ""),
                                    "exact_selector": sib_sel,
                                    "allowed_read_operations": ["full_text"],
                                }
                            )
                            for sib_child in sib.get("design_artifact_members") or []:
                                if isinstance(sib_child, Mapping):
                                    child_vid = str(sib_child.get("canonical_view_id") or "")
                                    if child_vid:
                                        live_refreshed_vids.add(child_vid)
                                    _add_member(sib_child)

                        existing_members = list(primary.get("design_artifact_members") or [])
                        if primary_plane == "generated":
                            for m in primary_meta.get("artifact_members") or []:
                                if not isinstance(m, Mapping):
                                    continue
                                ref = dict(m.get("artifact_ref") or {})
                                m_vid = str(m.get("canonical_view_id") or ref.get("artifact_view_id") or "")
                                if m_vid:
                                    parent_view_ids.add(m_vid)
                                existing_members.append(dict(m))
                        for m in existing_members:
                            if isinstance(m, Mapping):
                                m_ref = dict(m.get("artifact_ref") or {})
                                m_vid = str(m.get("canonical_view_id") or m_ref.get("artifact_view_id") or "")
                                _add_member(
                                    m,
                                    prefer_newer=(bool(m_vid) and m_vid not in live_refreshed_vids),
                                )

                        if folded_members:
                            primary["design_artifact_members"] = folded_members
                        if web_section != "summary" and primary_sref and (primary_obj_key or parent_view_ids):
                            deferred_member_expansions.append(
                                (primary, primary_sref, primary_obj_key, sorted(parent_view_ids), folded_members, seen_view_ids, normalizer, live_refreshed_vids)
                            )
                        designs.append(primary)
                    designs.extend(ungrouped_designs)
                    designs.sort(
                        key=lambda r: (
                            0 if bool((r.get("feedback") or {}).get("pinned")) else 1,
                            "" if has_query else "",
                        )
                    )
                    if not has_query:
                        designs.sort(
                            key=lambda r: (
                                1 if bool((r.get("feedback") or {}).get("pinned")) else 0,
                                str(r.get("updated_at") or ""),
                            ),
                            reverse=True,
                        )

                def _expand_design_members_for_page(selected_items: Sequence[dict[str, Any]]) -> None:
                    if not deferred_member_expansions:
                        return
                    selected_ids = {id(item) for item in selected_items}
                    for primary, p_sref, p_obj_key, p_vids, folded_members, seen_ids, norm_fn, refreshed_vids in deferred_member_expansions:
                        if id(primary) not in selected_ids:
                            continue
                        try:
                            expanded_children = (
                                governance.artifact_registry.list_design_members_for_parent(
                                    artifact_search_principal,
                                    governed_scope_ref=p_sref,
                                    parent_object_key=p_obj_key,
                                    parent_canonical_view_ids=p_vids,
                                )
                            )
                        except Exception:
                            expanded_children = []
                        for child in expanded_children:
                            if not isinstance(child, Mapping):
                                continue
                            normalized = norm_fn(child)
                            vid = str(normalized.get("canonical_view_id") or "")
                            if vid:
                                refreshed_vids.add(vid)
                            if vid and vid in seen_ids:
                                for idx, existing_item in enumerate(folded_members):
                                    if str(existing_item.get("canonical_view_id") or "") == vid:
                                        merged_item = dict(existing_item)
                                        if normalized.get("full_version_digest"):
                                            merged_item["full_version_digest"] = normalized["full_version_digest"]
                                        if normalized.get("summary") and not merged_item.get("summary"):
                                            merged_item["summary"] = normalized["summary"]
                                        folded_members[idx] = merged_item
                                        break
                                continue
                            if vid:
                                seen_ids.add(vid)
                            folded_members.append(normalized)
                        # Sync remaining generated artifact_members to their live
                        # authorized artifact_registry digest so linked docs remain
                        # immediately readable after local edits.
                        if (primary.get("exact_selector") or {}).get("plane") == "generated":
                            for idx, member_item in enumerate(folded_members):
                                vid = str(member_item.get("canonical_view_id") or "")
                                if not vid or vid in refreshed_vids:
                                    continue
                                try:
                                    live_proj = governance.artifact_registry.get_visible_resource(
                                        vid,
                                        artifact_search_principal,
                                        canonical_view_id=vid,
                                    )
                                except Exception:
                                    live_proj = None
                                if not isinstance(live_proj, Mapping):
                                    continue
                                live_meta = dict((live_proj.get("source") or {}).get("metadata") or {})
                                live_digest = str(live_meta.get("full_content_digest") or "")
                                if (
                                    live_digest
                                    and str(live_meta.get("route_scope") or "") == "design_thinking"
                                    and str(live_meta.get("canonical_resource_id") or "") == str(member_item.get("canonical_resource_id") or "")
                                    and str(live_meta.get("governed_scope_ref") or "") == str(member_item.get("governed_scope_ref") or "")
                                ):
                                    updated_item = dict(member_item)
                                    updated_item["full_version_digest"] = live_digest
                                    folded_members[idx] = updated_item
                                    refreshed_vids.add(vid)
                        if folded_members:
                            def _member_sort_key(item: Mapping[str, Any]) -> tuple[int, str, str]:
                                bdisp = str(item.get("binding_display") or "").replace("\\", "/")
                                fname = Path(bdisp).name.casefold() if bdisp else ""
                                is_overview = 0 if fname in {"readme.md", "index.md", "proposal.md"} else 1
                                return (is_overview, bdisp.casefold(), str(item.get("title") or "").casefold())

                            folded_members.sort(key=_member_sort_key)
                            primary["design_artifact_members"] = folded_members

                sections = artifacts.get("section_limits", {})
                if web_section == "docs":
                    base_docs = [
                        d for d in documents
                        if (web_include_archived or not bool((d.get("feedback") or {}).get("archived")))
                        and (not web_owner_user_id or str(d.get("owner_user_id") or "") == web_owner_user_id)
                    ]
                    type_counts: dict[str, int] = {}
                    for d in base_docs:
                        meta = (d.get("source") or {}).get("metadata") or {}
                        rt = str(meta.get("project_context_role") or d.get("resource_type") or "doc")
                        type_counts[rt] = type_counts.get(rt, 0) + 1
                    filtered_docs = [
                        d for d in base_docs
                        if not web_resource_type
                        or str(((d.get("source") or {}).get("metadata") or {}).get("project_context_role") or d.get("resource_type") or "doc").casefold() == web_resource_type
                    ]
                    page_docs = filtered_docs[web_offset : web_offset + limit]
                    docs_trunc = bool(manifest_catalog["truncated"] or sections.get("documents"))
                    web_limits = {
                        "section": "docs",
                        "total": len(filtered_docs),
                        "total_all": len(base_docs),
                        "offset": web_offset,
                        "limit": limit,
                        "has_more": (web_offset + len(page_docs)) < len(filtered_docs),
                        "type_counts": type_counts,
                        "documents_truncated": bool(docs_trunc or len(filtered_docs) > (web_offset + len(page_docs))),
                        "designs_truncated": False,
                    }
                    truncated = truncated or docs_trunc
                    resources = page_docs
                elif web_section == "designs":
                    base_designs = [
                        d for d in designs
                        if (web_include_archived or not bool((d.get("feedback") or {}).get("archived")))
                        and (not web_owner_user_id or str(d.get("owner_user_id") or "") == web_owner_user_id)
                    ]
                    context_counts: dict[str, int] = {}
                    for d in base_designs:
                        meta = (d.get("source") or {}).get("metadata") or {}
                        ctx = str(meta.get("design_domain") or "other")
                        context_counts[ctx] = context_counts.get(ctx, 0) + 1
                    filtered_designs = [
                        d for d in base_designs
                        if not web_context_filter
                        or str(((d.get("source") or {}).get("metadata") or {}).get("design_domain") or "other").casefold() == web_context_filter
                    ]
                    page_designs = filtered_designs[web_offset : web_offset + limit]
                    _expand_design_members_for_page(page_designs)
                    designs_trunc = bool(generated["truncated"] or sections.get("designs"))
                    web_limits = {
                        "section": "designs",
                        "total": len(filtered_designs),
                        "total_all": len(base_designs),
                        "offset": web_offset,
                        "limit": limit,
                        "has_more": (web_offset + len(page_designs)) < len(filtered_designs),
                        "context_counts": context_counts,
                        "documents_truncated": False,
                        "designs_truncated": bool(designs_trunc or len(filtered_designs) > (web_offset + len(page_designs))),
                    }
                    truncated = truncated or designs_trunc
                    resources = page_designs
                elif web_section == "summary":
                    active_docs = [d for d in documents if not bool((d.get("feedback") or {}).get("archived"))]
                    active_designs = [d for d in designs if not bool((d.get("feedback") or {}).get("archived"))]
                    merged_recent = sorted(
                        [*active_docs, *active_designs],
                        key=lambda r: str(r.get("updated_at") or ""),
                        reverse=True,
                    )
                    member_owners: dict[str, int] = {}
                    for r in (*active_docs, *active_designs):
                        uid = str(r.get("owner_user_id") or "").strip()
                        if uid:
                            member_owners[uid] = member_owners.get(uid, 0) + 1
                    web_limits = {
                        "section": "summary",
                        "doc_count": len(active_docs),
                        "design_count": len(active_designs),
                        "owner_counts": member_owners,
                        "documents_truncated": bool(manifest_catalog["truncated"] or sections.get("documents")),
                        "designs_truncated": bool(generated["truncated"] or sections.get("designs")),
                    }
                    truncated = truncated or bool(web_limits["documents_truncated"] or web_limits["designs_truncated"])
                    resources = merged_recent[:limit]
                else:
                    designs_slice = designs[:limit]
                    _expand_design_members_for_page(designs_slice)
                    web_limits = {
                        "documents_truncated": bool(manifest_catalog["truncated"] or sections.get("documents")
                                                    or len(documents) > limit),
                        "designs_truncated": bool(generated["truncated"] or sections.get("designs")
                                                  or len(designs) > limit),
                    }
                    truncated = truncated or any(web_limits.values())
                    resources = documents[:limit] + designs_slice
            partial_reasons = search_plane_partial_reasons(
                source_statistics
            )
            return {
                "status": "partial" if partial_reasons else "ok",
                "reason": (
                    "central_search_planes_partial"
                    if partial_reasons
                    else ""
                ),
                "retryable": any(
                    bool(item.get("retryable", False))
                    for item in source_statistics.values()
                    if item.get("status") != "ok"
                ),
                "partial_reasons": partial_reasons,
                "resources": resources,
                "query_plan": dict(manifest_catalog.get("query_plan", {})),
                "does_not_return_raw_text": True,
                "search_engine": (
                    "team_broker_plus_canonical_artifact_and_generated_registry"
                ),
                "catalog_version": (
                    f"{manifest_catalog.get('catalog_version', '')}|"
                    f"{artifacts.get('catalog_version', '')}|"
                    f"{generated.get('catalog_version', '')}"
                ),
                "permission_version": (
                    f"{manifest_catalog.get('permission_version', '')}|"
                    f"{artifacts.get('permission_version', '')}|"
                    f"{generated.get('permission_version', '')}"
                ),
                "source_statistics": source_statistics,
                "truncated": truncated,
                **web_limits,
                "design_evolution_judgment": design_judgment,
            }
        if path == "/resources/get":
            identity = identity_for_principal(principal)
            workspace = governed_generic_context(
                principal,
                payload.get("workspace"),
            )
            resource_id = str(payload["resource_id"])
            if is_artifact_registry_resource_id(resource_id):
                artifact_principal = governance.artifact_principal(
                    principal,
                    "discover",
                )
                artifact = governance.artifact_registry.get_visible_resource(
                    resource_id,
                    artifact_principal,
                )
                if artifact is not None:
                    return exact_selected_resource_payload(
                        resource_id,
                        artifact,
                        payload.get("exact_selector"),
                        expected_plane="artifact",
                    )
                reason = (
                    "artifact_discovery_not_granted"
                    if resource_id.startswith("cview_")
                    else "artifact_exact_canonical_view_required"
                )
                return artifact_read_denied_payload(
                    resource_id, reason, "metadata"
                )
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,191}", resource_id):
                generated = governance.generated_repository.get_visible_resource(
                    principal,
                    resource_id,
                    exact_selector=payload.get("exact_selector"),
                )
                if generated is not None:
                    return exact_selected_resource_payload(
                        resource_id,
                        generated,
                        payload.get("exact_selector"),
                        expected_plane="generated",
                    )
                if governance.generated_repository.get_manifest(resource_id) is not None:
                    # A canonical Generated id must never fall through to a
                    # same-named generic shadow.
                    return {"status": "not_found", "resource_id": resource_id}
            return broker.get_resource_result(
                resource_id,
                identity,
                workspace,
                exact_selector=payload.get("exact_selector"),
            )
        if path == "/resources/search-meta":
            identity = identity_for_principal(principal)
            workspace = governed_generic_context(
                principal,
                payload.get("workspace"),
            )
            try:
                manifest_catalog = broker.search_meta(identity, workspace)
            except Exception as exc:
                manifest_catalog = search_meta_plane_failure_payload(
                    "generic", exc
                )
            try:
                artifacts = governance.artifact_registry.search_meta(
                    governance.artifact_principal(principal, "search")
                )
            except Exception as exc:
                artifacts = search_meta_plane_failure_payload(
                    "artifact", exc
                )
            try:
                generated = governance.generated_repository.search_meta(
                    principal,
                    route_scopes=("design_thinking",),
                )
            except Exception as exc:
                generated = search_meta_plane_failure_payload(
                    "generated", exc
                )
            source_meta = {
                "generic": search_meta_plane_payload(manifest_catalog),
                "artifact": search_meta_plane_payload(artifacts),
                "generated": search_meta_plane_payload(generated),
            }
            partial_reasons = search_plane_partial_reasons(source_meta)
            return {
                **manifest_catalog,
                "status": "partial" if partial_reasons else "ok",
                "reason": (
                    "central_search_meta_planes_partial"
                    if partial_reasons
                    else ""
                ),
                "retryable": any(
                    bool(item.get("retryable", False))
                    for item in source_meta.values()
                    if item.get("status") != "ok"
                ),
                "partial_reasons": partial_reasons,
                "planes": source_meta,
                "catalog_version": (
                    f"{manifest_catalog.get('catalog_version', '')}|"
                    f"{artifacts.get('catalog_version', '')}|"
                    f"{generated.get('catalog_version', '')}"
                ),
                "permission_version": (
                    f"{manifest_catalog.get('permission_version', '')}|"
                    f"{artifacts.get('permission_version', '')}|"
                    f"{generated.get('permission_version', '')}"
                ),
            }
        if path == "/users/inspect":
            identity = identity_for_principal(principal)
            workspace = governed_generic_context(
                principal,
                payload.get("workspace"),
            )
            target_user_id = str(payload.get("target_user_id", ""))
            limit = int(payload.get("limit", 20) or 20)
            try:
                generic = broker.inspect_user_context(
                    target_user_id,
                    identity,
                    workspace=workspace,
                    limit=limit,
                )
            except Exception as exc:
                generic = inspect_plane_failure_payload("generic", exc)
            if generic.get("status") == "invalid_request":
                return generic
            artifact_principal = governance.artifact_principal(
                principal,
                "search",
            )
            try:
                artifacts = (
                    governance.artifact_registry.inspect_user_contributions(
                        artifact_principal,
                        target_user_id,
                        limit=limit,
                    )
                )
            except Exception as exc:
                artifacts = inspect_plane_failure_payload("artifact", exc)
            try:
                design = (
                    governance.generated_repository.inspect_user_contributions(
                        principal,
                        target_user_id,
                        limit=limit,
                    )
                )
            except Exception as exc:
                design = inspect_plane_failure_payload("design", exc)
            try:
                handbook = governance.playbooks.search(
                    principal,
                    owner_user_id=target_user_id.casefold(),
                    limit=limit,
                )
            except Exception as exc:
                handbook = inspect_plane_failure_payload("handbook", exc)
            artifact_resources = list(artifacts.get("resources", []))
            design_resources = list(design.get("resources", []))
            handbook_cards: list[dict[str, Any]] = []
            for raw_card in handbook.get("results", []):
                card = dict(raw_card)
                canonical_id = str(
                    card.get("playbook_id")
                    or card.get("canonical_resource_id", "")
                )
                card["resource_id"] = canonical_id
                card.setdefault("resource_type", f"playbook:{card.get('kind', 'workflow')}")
                handbook_cards.append(card)
            result = dict(generic)
            project_summaries = {
                str(item.get("project_id", "")): dict(item)
                for item in result.get("projects", [])
                if item.get("project_id")
            }
            generic_project_ids = set(project_summaries)
            artifact_project_ids: set[str] = set()
            design_project_ids: set[str] = set()
            handbook_project_ids: set[str] = set()

            def merge_scoped_contributions(
                resources: list[dict[str, Any]],
                *,
                relation: str,
                count_field: str,
                sample_field: str,
                project_ids: set[str],
            ) -> None:
                for item in resources:
                    selector = dict(
                        item.get("exact_selector")
                        or item.get("handbook_read_selector")
                        or {}
                    )
                    scope_ref = str(selector.get("scope_ref", ""))
                    if scope_ref not in artifact_principal.scope_grants:
                        # A resource may be individually readable without
                        # granting discovery of its source project identity.
                        continue
                    scope_record = (
                        governance.scope_directory.get_governed_scope(
                            scope_ref
                        )
                    )
                    if (
                        scope_record is None
                        or scope_record.scope_type != "project"
                        or scope_record.lifecycle_status != "active"
                    ):
                        continue
                    project_id = scope_record.subject_id
                    project = broker.registry.find_project(project_id)
                    if project is None or project.status != "active":
                        continue
                    project_ids.add(project_id)
                    summary = project_summaries.setdefault(
                        project_id,
                        {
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
                        },
                    )
                    relations = list(summary.get("relations", []))
                    if relation not in relations:
                        relations.append(relation)
                    summary["relations"] = relations
                    summary[count_field] = int(
                        summary.get(count_field, 0) or 0
                    ) + 1
                    samples = list(summary.get(sample_field, []))
                    if len(samples) < 5:
                        samples.append(
                            {
                                "resource_id": item.get(
                                    "resource_id", ""
                                ),
                                "title": item.get("title", ""),
                                "resource_type": item.get(
                                    "resource_type", ""
                                ),
                                "read_selector": selector,
                            }
                        )
                    summary[sample_field] = samples

            merge_scoped_contributions(
                artifact_resources,
                relation="artifact_contributor",
                count_field="visible_artifact_resource_count",
                sample_field="sample_artifact_resources",
                project_ids=artifact_project_ids,
            )
            merge_scoped_contributions(
                design_resources,
                relation="design_contributor",
                count_field="visible_design_resource_count",
                sample_field="sample_design_resources",
                project_ids=design_project_ids,
            )
            merge_scoped_contributions(
                handbook_cards,
                relation="handbook_author",
                count_field="visible_handbook_card_count",
                sample_field="sample_handbook_cards",
                project_ids=handbook_project_ids,
            )

            for summary in project_summaries.values():
                summary["visible_resource_count_total"] = sum(
                    int(summary.get(field_name, 0) or 0)
                    for field_name in (
                        "visible_resource_count",
                        "visible_artifact_resource_count",
                        "visible_design_resource_count",
                        "visible_handbook_card_count",
                    )
                )
            ordered_projects = sorted(
                project_summaries.values(),
                key=lambda item: (
                    int(item.get("visible_resource_count_total", 0) or 0),
                    str(item.get("updated_at", "")),
                ),
                reverse=True,
            )
            page_limit = max(1, min(limit, 50))
            result["projects"] = ordered_projects[:page_limit]
            result["artifact_project_contributions"] = [
                item
                for item in ordered_projects
                if item.get("project_id") in artifact_project_ids
            ][:page_limit]
            result["design_project_contributions"] = [
                item
                for item in ordered_projects
                if item.get("project_id") in design_project_ids
            ][:page_limit]
            result["handbook_project_contributions"] = [
                item
                for item in ordered_projects
                if item.get("project_id") in handbook_project_ids
            ][:page_limit]

            counts = dict(result.get("counts", {}))
            visible_generic = len(result.get("resources", []))
            visible_artifacts = len(artifact_resources)
            visible_design = len(design_resources)
            visible_handbook = len(handbook_cards)
            counts.update(
                {
                    "visible_generic_projects": len(
                        generic_project_ids
                    ),
                    "visible_artifact_projects": len(
                        artifact_project_ids
                    ),
                    "visible_design_projects": len(design_project_ids),
                    "visible_handbook_projects": len(
                        handbook_project_ids
                    ),
                    "visible_projects_total": len(project_summaries),
                    "visible_projects": len(project_summaries),
                    "visible_generic_resources": visible_generic,
                    "visible_artifact_resources": visible_artifacts,
                    "visible_design_resources": visible_design,
                    "visible_handbook_cards": visible_handbook,
                    "visible_resources_total": (
                        visible_generic
                        + visible_artifacts
                        + visible_design
                        + visible_handbook
                    ),
                }
            )
            result["counts"] = counts
            result["artifact_resources"] = artifact_resources
            result["design_resources"] = design_resources
            result["handbook_cards"] = handbook_cards

            def plane_payload(
                plane_name: str,
                source: Mapping[str, Any],
                items: list[dict[str, Any]],
                item_key: str,
            ) -> dict[str, Any]:
                status = str(source.get("status", "not_found"))
                reason = str(source.get("reason", ""))
                index_unavailable = bool(
                    status in {"partial", "index_unavailable"}
                    and source.get("index_state")
                    == "maintenance_rebuild_required"
                )
                if index_unavailable and not reason:
                    reason = f"{plane_name}_inspect_index_unavailable"
                return {
                    "status": status,
                    "reason": reason,
                    "retryable": bool(
                        source.get("retryable", index_unavailable)
                    ),
                    "count": len(items),
                    item_key: items,
                    "candidate_scan_budget": int(
                        source.get("candidate_scan_budget", 0) or 0
                    ),
                    "candidate_scanned": int(
                        source.get("candidate_scanned", 0) or 0
                    ),
                    "truncated": bool(source.get("truncated", False)),
                    "catalog_version": str(
                        source.get("catalog_version", "")
                    ),
                    "index_kind": str(source.get("index_kind", "")),
                    "does_not_return_raw_text": True,
                }

            generic_resources = list(result.get("resources", []))
            planes = {
                "generic": plane_payload(
                    "generic",
                    generic,
                    generic_resources,
                    "resources",
                ),
                "artifact": plane_payload(
                    "artifact",
                    artifacts,
                    artifact_resources,
                    "resources",
                ),
                "design": plane_payload(
                    "design",
                    design,
                    design_resources,
                    "resources",
                ),
                "handbook": plane_payload(
                    "handbook",
                    handbook,
                    handbook_cards,
                    "cards",
                ),
            }
            result["planes"] = planes
            result["resource_sources"] = {
                name: {
                    "status": str(plane["status"]),
                    "reason": str(plane["reason"]),
                    "retryable": bool(plane["retryable"]),
                    "visible_resource_count": int(plane["count"]),
                    "candidate_scan_budget": int(
                        plane["candidate_scan_budget"]
                    ),
                    "candidate_scanned": int(
                        plane["candidate_scanned"]
                    ),
                    "truncated": bool(plane["truncated"]),
                    "catalog_version": str(plane["catalog_version"]),
                    "index_kind": str(plane["index_kind"]),
                }
                for name, plane in planes.items()
            }
            any_visible = bool(
                project_summaries
                or visible_generic
                or visible_artifacts
                or visible_design
                or visible_handbook
                or dict(result.get("target_user", {})).get("exists")
            )
            if any_visible:
                target = dict(result.get("target_user", {}))
                target.update(
                    {
                        "user_id": target_user_id.casefold(),
                        "exists": True,
                    }
                )
                profile_db = broker.paths.team_root / "work-intents" / "handoffs.db"
                if profile_db.is_file():
                    target.update(work_handoff_service().member_profile(principal.team_id, target_user_id.casefold()))
                result["target_user"] = target
            partial_reasons = inspect_plane_partial_reasons(planes)
            if partial_reasons:
                result["status"] = "partial"
                result["reason"] = "user_inspect_planes_partial"
                result["retryable"] = any(
                    bool(plane.get("retryable", False))
                    for plane in planes.values()
                    if inspect_plane_is_unavailable(plane)
                )
            else:
                result["status"] = "ok" if any_visible else "not_found"
                result["reason"] = "" if any_visible else "user_not_found"
                result["retryable"] = False
            result["partial_reasons"] = partial_reasons
            result["truncated"] = bool(
                len(project_summaries) > page_limit
                or any(
                    bool(plane.get("truncated", False))
                    for plane in planes.values()
                )
            )
            result["permission_note"] = (
                "Generic、Artifact、Design、Handbook 四数据面分源返回；"
                "每个候选先在权限分区内有界召回，再以当前权威事实复核。"
                "不返回正文，也不返回不可见资源或项目的数量、标题或摘要。"
            )
            result["does_not_return_raw_text"] = True
            return result
        if path == "/projects/ensure-workspace":
            return broker.project_service.ensure_workspace_project(
                principal,
                workspace_id=str(payload.get("workspace_id", "")),
                display_name=str(payload.get("display_name", "")),
                aliases=payload.get("aliases", []),
                repo_fingerprints=payload.get("repo_fingerprints", []),
                target_project_id=str(payload.get("target_project_id", "")),
                access_mode=str(payload.get("access_mode", "")),
            )
        if path == "/projects/upsert":
            return broker.upsert_project(
                project_from_dict(payload["project"]),
                identity_for_principal(principal),
            )
        if path == "/projects/list":
            return {
                "status": "ok",
                "projects": [
                    to_plain(item)
                    for item in broker.project_service.list_authorized(principal)
                ],
            }
        if path == "/projects/manage/list":
            return broker.project_service.list_for_management(principal)
        if path == "/projects/manage/update":
            return broker.update_project(
                str(payload.get("project_id", "")),
                identity_for_principal(principal),
                roles=tuple(principal.roles),
                display_name=payload["display_name"] if "display_name" in payload else None,
                aliases=list(payload["aliases"]) if "aliases" in payload and payload["aliases"] is not None else None,
                governance_state=payload["governance_state"] if "governance_state" in payload else None,
                access_mode=payload["access_mode"] if "access_mode" in payload else None,
                allowed_user_ids=(
                    list(payload["allowed_user_ids"])
                    if "allowed_user_ids" in payload and payload["allowed_user_ids"] is not None
                    else None
                ),
                maintainer_user_ids=(
                    list(payload["maintainer_user_ids"])
                    if "maintainer_user_ids" in payload and payload["maintainer_user_ids"] is not None
                    else None
                ),
                status=payload["status"] if "status" in payload else None,
            )
        if path == "/projects/manage/merge":
            def _migrate_vaults(src_pid: str, dst_pid: str) -> dict[str, int]:
                pb_count = 0
                ds_count = 0
                try:
                    pb_count = governance.playbooks.vault.migrate_project(src_pid, dst_pid)
                except Exception:
                    pb_count = 0
                try:
                    ds_count = governance.designs.vault.migrate_project(src_pid, dst_pid)
                except Exception:
                    ds_count = 0
                return {"playbooks": pb_count, "designs": ds_count}

            return broker.merge_projects(
                str(payload.get("source_project_id", "")),
                str(payload.get("target_project_id", "")),
                identity_for_principal(principal),
                roles=tuple(principal.roles),
                vault_migrator=_migrate_vaults,
            )
        if path == "/projects/bind-workspace":
            return broker.bind_workspace_to_project(
                principal,
                project_id=str(payload.get("project_id", "")),
                workspace_id=str(payload.get("workspace_id", "")),
                repo_fingerprints=list(payload.get("repo_fingerprints") or []),
                detach_from_project_id=str(payload.get("detach_from_project_id", "")),
            )
        if path == "/identity/users":
            is_admin = broker.project_service.is_admin_user(
                principal.user_id, roles=principal.roles
            )
            return {
                "status": "ok",
                "viewer": principal.user_id,
                "is_admin": is_admin,
                "users": list_central_users(
                    broker,
                    endpoint_credentials,
                    work_handoffs=work_handoff_service(),
                ),
            }
        if path == "/identity/rename":
            old_uid = str(payload.get("old_user_id") or principal.user_id).strip()
            new_uid = str(payload.get("new_user_id") or "").strip()
            return migrate_central_user_account(
                broker,
                governance,
                endpoint_credentials,
                principal,
                old_user_id=old_uid,
                new_user_id=new_uid,
                dry_run=bool(payload.get("dry_run", False)),
                work_handoffs=work_handoff_service(),
                feedback_store=feedback_store(),
                conflict_presence=conflict_presence_service(),
                web_access=web_access,
            )
        if path == "/projects/maintainers/set":
            return broker.set_project_maintainers(
                payload["project_id"],
                payload.get("maintainer_user_ids", []),
                identity_for_principal(principal),
                display_name=payload.get("display_name", ""),
                create_if_missing=bool(payload.get("create_if_missing", False)),
            )
        if path == "/projects/members/set":
            return broker.set_project_members(
                payload["project_id"],
                payload.get("member_user_ids", []),
                identity_for_principal(principal),
            )
        if path == "/projects/access/set":
            return broker.set_project_access(
                payload["project_id"],
                access_mode=str(payload.get("access_mode", "")),
                allowed_user_ids=payload.get("allowed_user_ids", []),
                actor=identity_for_principal(principal),
            )
        if path == "/projects/official-resources/add":
            return broker.add_project_official_resource(
                payload["project_id"],
                payload["resource_id"],
                identity_for_principal(principal),
            )
        if path == "/read-through":
            workspace = governed_generic_context(
                principal,
                payload.get("workspace"),
            )
            resource_id = str(payload["resource_id"])
            if is_artifact_registry_resource_id(resource_id):
                if not resource_id.startswith("cview_"):
                    return artifact_read_denied_payload(
                        resource_id,
                        "artifact_exact_canonical_view_required",
                        str(payload.get("load_mode", "full_text")),
                    )
                decision = governance.artifact_registry.select_current_read_binding(
                    resource_id,
                    governance.artifact_principal(principal),
                    str(payload.get("load_mode", "full_text")),
                    expected_full_content_digest=str(
                        payload["expected_full_content_digest"]
                    ),
                    expected_record_revision=int(
                        payload["expected_canonical_record_revision"]
                    ),
                    expected_canonical_view_revision=int(
                        payload["expected_canonical_view_revision"]
                    ),
                )
                if not decision.allowed:
                    return artifact_read_denied_payload(
                        resource_id,
                        decision.reason,
                        str(payload.get("load_mode", "full_text")),
                    )
                return broker.read_authorized_artifact_binding(
                    to_plain(decision),
                    identity_from_dict(payload["requester"]),
                    operation=str(payload.get("load_mode", "full_text")),
                    nonce=str(payload.get("nonce", "")),
                )
            result = broker.read_through(
                resource_id,
                identity_for_principal(principal),
                load_mode=payload.get("load_mode", "full_text"),
                workspace=workspace,
                nonce=payload.get("nonce", ""),
                exact_selector=payload.get("exact_selector"),
            )
            return to_plain(result)
        if path == "/read-through-slice":
            slice_operation = str(payload.get("operation", "summary"))
            slice_query = payload.get("query", "")
            if slice_operation == "search":
                validate_search_query(
                    slice_query,
                    allow_empty=False,
                    reason_prefix="resource_read_query",
                )
            workspace = governed_generic_context(
                principal,
                payload.get("workspace"),
            )
            resource_id = str(payload["resource_id"])
            if is_artifact_registry_resource_id(resource_id):
                operation = slice_operation
                if not resource_id.startswith("cview_"):
                    return artifact_read_denied_payload(
                        resource_id,
                        "artifact_exact_canonical_view_required",
                        operation,
                    )
                decision = governance.artifact_registry.select_current_read_binding(
                    resource_id,
                    governance.artifact_principal(principal),
                    operation,
                    expected_full_content_digest=str(
                        payload["expected_full_content_digest"]
                    ),
                    expected_record_revision=int(
                        payload["expected_canonical_record_revision"]
                    ),
                    expected_canonical_view_revision=int(
                        payload["expected_canonical_view_revision"]
                    ),
                )
                if not decision.allowed:
                    return artifact_read_denied_payload(
                        resource_id,
                        decision.reason,
                        operation,
                    )
                return broker.read_authorized_artifact_binding(
                    to_plain(decision),
                    identity_from_dict(payload["requester"]),
                    operation=operation,
                    query=str(slice_query),
                    start_line=int(payload.get("start_line", 1) or 1),
                    line_count=int(payload.get("line_count", 80) or 80),
                    max_results=int(payload.get("max_results", 20) or 20),
                    nonce=str(payload.get("nonce", "")),
                    progressive=True,
                )
            return broker.read_through_slice(
                resource_id,
                identity_for_principal(principal),
                operation=slice_operation,
                query=str(slice_query),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                max_results=int(payload.get("max_results", 20) or 20),
                workspace=workspace,
                nonce=payload.get("nonce", ""),
                exact_selector=payload.get("exact_selector"),
            )
        return {"status": "not_found", "path": path}

    server = BrokerHTTPServer((host, port), JsonHandler)
    server.auth_manager = auth_manager  # type: ignore[attr-defined]
    server.local_only_paths = frozenset({CONTROL_SHUTDOWN_PATH, "/web/register", "/web/password-login"})
    server.service_instance_id = service_instance_id  # type: ignore[attr-defined]
    server.route_get = route_get  # type: ignore[attr-defined]
    server.route_post = route_post  # type: ignore[attr-defined]
    server.stream_post_routes = {MEDIA_HANDOFF_PATH: publish_media_handoff}  # type: ignore[attr-defined]
    server.governance_control_plane = governance  # type: ignore[attr-defined]
    def request_principal(path, headers):
        if "X-Shared-Context-Web" in headers:
            return web_access.authenticate(path, headers["X-Shared-Context-Web"])
        if (
            path in {"/web/exchange", "/web/challenge", "/web/password-login", RELEASES_LATEST_PATH}
            or path.startswith(RELEASES_DOWNLOAD_PREFIX)
        ):
            return None
        return authenticate_endpoint_request(path, headers, endpoint_credentials)

    server.principal_factory = request_principal
    shutdown_schedule_lock = threading.Lock()
    shutdown_scheduled = threading.Event()

    def after_response(path: str, result: Mapping[str, Any]) -> None:
        if path != CONTROL_SHUTDOWN_PATH:
            return
        validate_shutdown_response(
            result,
            expected_service=BROKER_SERVICE_NAME,
            expected_service_instance_id=service_instance_id,
            expected_service_pid=os.getpid(),
        )
        with shutdown_schedule_lock:
            if shutdown_scheduled.is_set():
                return
            shutdown_scheduled.set()
            threading.Thread(
                target=server.shutdown,
                name="shared-context-broker-control-shutdown",
                daemon=True,
            ).start()

    server.after_response = after_response  # type: ignore[attr-defined]
    server.start_workspace(auth_paths.root, auth_manager.get_or_create_token())
    threading.Thread(
        target=run_fast_maintenance_worker,
        name="shared-context-central-fast-maintenance",
        daemon=True,
    ).start()
    threading.Thread(
        target=run_llm_maintenance_worker,
        name="shared-context-central-llm-maintenance",
        daemon=True,
    ).start()
    return server


_RESOURCE_DISCOVERY_EXTENSION_FIELDS = frozenset(
    {
        "design_artifact_members",
        "design_artifact_member_count",
        "design_artifact_members_truncated",
        "design_object_bundle",
        "source_observed_at",
        "central_indexed_at",
    }
)


def exact_selected_resource_payload(
    resource_id: str,
    resource: Mapping[str, Any],
    selector: Any,
    *,
    expected_plane: str,
) -> dict[str, Any]:
    if not isinstance(selector, Mapping):
        return {
            "status": "invalid_request",
            "resource_id": resource_id,
            "reason": "exact_resource_selector_required",
        }
    try:
        validated = validate_exact_resource_selector(
            selector,
            expected_resource_id=resource_id,
        )
        # Search projections may carry bounded discovery-only extensions.
        # They are not ResourceManifest fields and must not leak into the
        # exact get/read transport, whose schema remains closed.
        manifest_payload = {
            key: value
            for key, value in resource.items()
            if key not in _RESOURCE_DISCOVERY_EXTENSION_FIELDS
        }
        manifest = manifest_from_dict(manifest_payload)
    except (TypeError, ValueError) as exc:
        return {
            "status": "invalid_request",
            "resource_id": resource_id,
            "reason": str(exc),
        }
    if validated["plane"] != expected_plane:
        return {
            "status": "invalid_request",
            "resource_id": resource_id,
            "reason": "exact_resource_selector_plane_mismatch",
        }
    if not exact_selector_matches_manifest(validated, manifest):
        return {
            "status": "stale",
            "resource_id": resource_id,
            "reason": "exact_resource_selector_stale",
        }
    return {"status": "ok", "resource": manifest_payload}


def handbook_read_failure_payload(
    status: str,
    error: Exception,
) -> dict[str, Any]:
    """Return closed domain failures over HTTP 200 without body fields.

    Permission, exact-revision conflict and absence are product states, not
    transport outages.  Keeping them in the normal response channel lets the
    Sidecar preserve their meaning while its closed response validator still
    rejects any failure that carries content.
    """

    return {
        "status": status,
        "reason": str(error) or type(error).__name__,
    }


_SEARCH_PLANE_DEFAULTS: dict[str, tuple[int, str]] = {
    "generic": (240, "central_search.v9"),
    "artifact": (256, "sqlite_sparse_token_postings.v1"),
    "generated": (256, "generated_route_search.v9"),
}


def search_plane_failure_payload(
    plane: str,
    error: Exception,
) -> dict[str, Any]:
    budget, index_kind = _SEARCH_PLANE_DEFAULTS[plane]
    payload: dict[str, Any] = {
        "status": "index_unavailable",
        "reason": f"{plane}_search_unavailable:{type(error).__name__}",
        "retryable": True,
        "resources": [],
        "candidate_scan_budget": budget,
        "candidate_scanned": 0,
        "truncated": False,
        "index_kind": index_kind,
        "catalog_version": "",
        "permission_version": "",
    }
    if plane == "generated":
        payload["candidate_total_hint"] = 0
    if plane == "generic":
        payload["query_plan"] = {}
    return payload


def search_meta_plane_failure_payload(
    plane: str,
    error: Exception,
) -> dict[str, Any]:
    _budget, index_kind = _SEARCH_PLANE_DEFAULTS[plane]
    return {
        "status": "index_unavailable",
        "reason": f"{plane}_search_meta_unavailable:{type(error).__name__}",
        "retryable": True,
        "catalog_version": "",
        "permission_version": "",
        "index_kind": index_kind,
    }


def inspect_plane_failure_payload(
    plane: str,
    error: Exception,
) -> dict[str, Any]:
    index_kinds = {
        "generic": "central_user_inspect.v1",
        "artifact": "sqlite_sparse_token_postings.v1",
        "design": "generated_route_search.v9",
        "handbook": "playbooks_vault.v1",
    }
    budgets = {
        "generic": 240,
        "artifact": 256,
        "design": 256,
        "handbook": 256,
    }
    return {
        "status": "index_unavailable",
        "reason": f"{plane}_inspect_unavailable:{type(error).__name__}",
        "retryable": True,
        "resources": [],
        "results": [],
        "projects": [],
        "capabilities": [],
        "counts": {},
        "candidate_scan_budget": budgets[plane],
        "candidate_scanned": 0,
        "truncated": False,
        "catalog_version": "",
        "permission_version": "",
        "index_kind": index_kinds[plane],
        "does_not_return_raw_text": True,
    }


def aggregate_search_source_statistics(
    generic: Mapping[str, Any],
    artifact: Mapping[str, Any],
    generated: Mapping[str, Any],
) -> tuple[dict[str, dict[str, Any]], bool]:
    """Build the bounded-search contract without inventing aggregate counts."""

    statistics: dict[str, dict[str, Any]] = {}
    for source_name, payload in (
        ("generic", generic),
        ("artifact", artifact),
        ("generated", generated),
    ):
        budget = payload["candidate_scan_budget"]
        scanned = payload["candidate_scanned"]
        truncated = payload["truncated"]
        index_kind = payload["index_kind"]
        if isinstance(budget, bool) or not isinstance(budget, int) or budget < 1:
            raise ValueError(f"{source_name}_candidate_scan_budget_invalid")
        if (
            isinstance(scanned, bool)
            or not isinstance(scanned, int)
            or scanned < 0
            or scanned > budget
        ):
            raise ValueError(f"{source_name}_candidate_scanned_invalid")
        if not isinstance(truncated, bool):
            raise ValueError(f"{source_name}_truncated_invalid")
        if not isinstance(index_kind, str) or not index_kind.strip():
            raise ValueError(f"{source_name}_index_kind_invalid")
        statistics[source_name] = {
            "status": str(payload.get("status", "index_unavailable")),
            "reason": str(payload.get("reason", "")),
            "retryable": bool(payload.get("retryable", False)),
            "candidate_scan_budget": budget,
            "candidate_scanned": scanned,
            "truncated": truncated,
            "index_kind": index_kind,
        }

    candidate_total_hint = generated["candidate_total_hint"]
    if (
        isinstance(candidate_total_hint, bool)
        or not isinstance(candidate_total_hint, int)
        or candidate_total_hint < 0
    ):
        raise ValueError("generated_candidate_total_hint_invalid")
    statistics["generated"]["candidate_total_hint"] = candidate_total_hint
    return statistics, any(
        item["truncated"] for item in statistics.values()
    )


def search_meta_plane_payload(
    payload: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "status": str(payload.get("status", "ok")),
        "reason": str(payload.get("reason", "")),
        "retryable": bool(payload.get("retryable", False)),
        "catalog_version": str(payload.get("catalog_version", "")),
        "permission_version": str(
            payload.get("permission_version", "")
        ),
        "index_kind": str(
            payload.get("index_kind")
            or payload.get("schema_version")
            or ""
        ),
    }


def search_plane_partial_reasons(
    planes: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    return [
        f"{name}:{str(payload.get('reason') or payload.get('status'))}"
        for name, payload in planes.items()
        if str(payload.get("status", "")) != "ok"
    ]


def inspect_plane_is_unavailable(payload: Mapping[str, Any]) -> bool:
    status = str(payload.get("status", ""))
    reason = str(payload.get("reason", ""))
    return bool(
        status
        in {
            "partial",
            "index_unavailable",
            "central_unavailable",
            "broker_unavailable",
            "error",
        }
        or "index_unavailable" in reason
        or "generation_unavailable" in reason
    )


def inspect_plane_partial_reasons(
    planes: Mapping[str, Mapping[str, Any]],
) -> list[str]:
    return [
        f"{name}:{str(payload.get('reason') or payload.get('status'))}"
        for name, payload in planes.items()
        if inspect_plane_is_unavailable(payload)
    ]


def apply_design_search_judgment(
    *,
    query: str,
    query_plan: Mapping[str, Any],
    resources: list[dict[str, Any]],
    rerank: str,
    permission_version: str,
    cache_root: Path,
    cache_store: Any,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Rerank only already-authorized Design Artifact/Note candidates.

    The generic Registry no longer owns Design semantics.  This merge point is
    the first place where exact Artifact views and exact Generated revisions
    coexist, so any optional semantic judgment belongs here.  The LLM sees at
    most eight compact candidates and can only reorder their ids.
    """

    question_types = deterministic_design_question_types(
        query,
        query_plan,
    )
    if not question_types.intersection(
        {"current_solution", "design_rationale", "module_change_reason"}
    ):
        return resources, {
            "status": "not_used",
            "reason": "not_design_query",
        }
    authorized_design_resources = [
        item
        for item in resources
        if item.get("resource_type")
        in {"design_artifact", "design_evolution"}
    ]
    design_resources = design_judgment_representatives(
        authorized_design_resources,
        limit=8,
    )
    if not design_resources:
        return resources, {
            "status": "not_used",
            "reason": "no_design_candidates",
        }
    preferred_type = (
        "design_artifact"
        if "current_solution" in question_types
        and not question_types.intersection(
            {"design_rationale", "module_change_reason"}
        )
        else "design_evolution"
    )
    engineering_order = sorted(
        design_resources,
        key=lambda item: (
            item.get("resource_type") == preferred_type,
            float(item.get("score", 0) or 0),
            str(item.get("updated_at", "")),
        ),
        reverse=True,
    )
    engineering_ids = _enforce_design_fact_order(
        [
            str(item.get("resource_id", ""))
            for item in engineering_order
        ],
        design_resources,
        preferred_type,
    )
    resources = _reorder_resource_ids(resources, engineering_ids)
    meaningful_terms = {
        str(item).strip().casefold()
        for item in query_plan.get("terms", [])
        if len(str(item).strip()) >= 2
        and not _is_design_query_intent_term(str(item))
    }
    exact_hits = []
    for item in design_resources:
        metadata = dict(dict(item.get("source", {})).get("metadata", {}))
        searchable = " ".join(
            [
                str(item.get("title", "")),
                str(metadata.get("canonical_name", "")),
                str(metadata.get("design_object_key", "")),
                " ".join(metadata.get("object_aliases", [])),
                " ".join(metadata.get("module_terms", [])),
            ]
        ).casefold()
        if meaningful_terms and all(
            term in searchable for term in meaningful_terms
        ):
            exact_hits.append(item)
    normalized_rerank = str(rerank).casefold()
    if len(design_resources) == 1 or len(exact_hits) == 1:
        return resources, {
            "status": "skipped",
            "reason": "engineering_exact_design_object_match",
            "semantic_judgment_completed": False,
            "candidate_count": len(design_resources),
        }
    if normalized_rerank in {"off", "false", "disabled"}:
        return resources, {
            "status": "skipped",
            "reason": "llm_rerank_disabled",
            "semantic_judgment_completed": False,
            "candidate_count": len(design_resources),
        }
    if normalized_rerank not in {"on", "true", "force"} and central_search_rerank_mode() in {
        "off",
        "agent_delegated",
    }:
        return resources, {
            "status": "skipped",
            "reason": "llm_rerank_disabled_by_policy",
            "semantic_judgment_completed": False,
            "candidate_count": len(design_resources),
        }
    if normalized_rerank not in {"on", "true", "force"} and len(engineering_order) >= 2:
        top_item = engineering_order[0]
        top_score = float(top_item.get("score", 0) or 0)
        rival_score = max(
            (float(item.get("score", 0) or 0) for item in engineering_order[1:]),
            default=0.0,
        )
        if (
            top_item.get("resource_type") == preferred_type
            and top_score >= 4.0
            and top_score >= rival_score * 1.6
        ):
            return resources, {
                "status": "skipped",
                "reason": "engineering_clear_design_margin",
                "semantic_judgment_completed": False,
                "candidate_count": len(design_resources),
            }
    candidates: list[dict[str, Any]] = []
    for item in design_resources:
        metadata = dict(dict(item.get("source", {})).get("metadata", {}))
        candidates.append(
            {
                "resource_id": str(item.get("resource_id", "")),
                "resource_type": str(item.get("resource_type", "")),
                "subject": str(item.get("title", ""))[:300],
                "summary": str(
                    dict(item.get("content_index", {})).get("summary", "")
                )[:480],
                "evolution_excerpt": str(
                    metadata.get("evolution_excerpt", "")
                )[:600],
                "module_terms": [
                    str(value)[:120]
                    for value in metadata.get("module_terms", [])[:16]
                ],
                "design_domain": str(
                    metadata.get("design_domain", "")
                ),
                "object_kind": str(metadata.get("object_kind", "")),
                "design_object_key": str(
                    metadata.get("design_object_key", "")
                ),
                "canonical_name": str(
                    metadata.get("canonical_name", "")
                )[:500],
                "object_aliases": [
                    str(value)[:200]
                    for value in metadata.get("object_aliases", [])[:20]
                ],
                "governed_scope_ref": str(
                    metadata.get("governed_scope_ref", "")
                ),
                "revision": int(
                    metadata.get("exact_canonical_revision", 0) or 0
                ),
                "updated_at": str(item.get("updated_at", "")),
                "document_role": str(
                    metadata.get("document_role", "")
                ),
                "lifecycle_state": str(
                    metadata.get("lifecycle_state", "")
                ),
                "score": float(item.get("score", 0) or 0),
                "content_readable": True,
            }
        )
    cache_material = {
        "permission_version": permission_version,
        "question_types": sorted(question_types),
        "terms": sorted(meaningful_terms),
        "candidates": [
            {
                "resource_id": item["resource_id"],
                "resource_type": item["resource_type"],
                "revision": item["revision"],
                "summary_hash": sha256_text(item["summary"]),
            }
            for item in candidates
        ],
    }
    cache_key = sha256_text(
        json.dumps(
            cache_material,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
    ).removeprefix("sha256:")
    cache_path = cache_root / f"{cache_key}.json"
    cached = cache_store.read_json(cache_path, {})
    allowed_ids = {item["resource_id"] for item in candidates}
    if (
        float(cached.get("expires_at_epoch", 0) or 0) > time.time()
        and isinstance(cached.get("resource_ids"), list)
    ):
        cached_ids = [
            str(item)
            for item in cached["resource_ids"]
            if str(item) in allowed_ids
        ]
        if cached_ids:
            return _reorder_resource_ids(resources, cached_ids), {
                "status": "used",
                "reason": "cached_design_candidate_judgment",
                "resource_ids": cached_ids,
                "semantic_judgment_completed": True,
                "semantic_cache": "hit",
                "candidate_count": len(candidates),
            }
    try:
        raw = central_design_search_json(
            query,
            {
                **dict(query_plan),
                "question_types": sorted(question_types),
            },
            candidates,
        )
    except CentralStewardLLMError as exc:
        return resources, {
            "status": "skipped",
            "reason": str(exc),
            "semantic_judgment_completed": False,
            "candidate_count": len(candidates),
        }
    selected_ids = [
        str(item)
        for item in raw.get("resource_ids", [])
        if str(item) in allowed_ids
    ]
    if not selected_ids:
        return resources, {
            "status": "skipped",
            "reason": "llm_returned_no_valid_resource_ids",
            "semantic_judgment_completed": False,
            "candidate_count": len(candidates),
        }
    selected_ids = _enforce_design_fact_order(
        selected_ids,
        candidates,
        preferred_type,
    )
    with cache_store.lock():
        cache_store.write_json(
            cache_path,
            {
                "schema_version": "generated_design_search_judgment.v1",
                "created_at": now_iso(),
                "expires_at_epoch": time.time() + 86400,
                "resource_ids": selected_ids,
                "does_not_store_raw_query": True,
            },
        )
    return _reorder_resource_ids(resources, selected_ids), {
        "status": "used",
        "reason": str(raw.get("reason", ""))[:360],
        "resource_ids": selected_ids,
        "semantic_judgment_completed": True,
        "semantic_cache": "miss",
        "candidate_count": len(candidates),
    }


_DESIGN_QUERY_INTENT_PHRASES = (
    "当前设计方案",
    "当前方案",
    "设计方案",
    "为什么这样设计",
    "为什么",
    "为何",
    "怎么迭代",
    "如何迭代",
    "设计原因",
    "决策",
    "规划",
    "计划",
    "方案",
    "设计",
    "现在",
    "实际",
    "current design",
    "current solution",
    "design plan",
    "design rationale",
    "plan",
)


def deterministic_design_question_types(
    query: str,
    query_plan: Mapping[str, Any],
) -> set[str]:
    """Supplement QueryPlan with a cheap fail-safe for explicit design asks."""

    result = {
        str(item) for item in query_plan.get("question_types", [])
    }
    normalized = str(query).casefold()
    if any(
        marker in normalized
        for marker in (
            "为什么",
            "为何",
            "演进",
            "迭代",
            "变化",
            "变更过程",
            "design rationale",
            "evolution",
        )
    ):
        result.add("design_rationale")
    if any(
        marker in normalized
        for marker in (
            "当前方案",
            "当前设计",
            "现在方案",
            "现状",
            "current solution",
            "current design",
        )
    ):
        result.add("current_solution")
    return result


def design_search_plane_limit(
    requested_limit: int,
    query: str,
    query_plan: Mapping[str, Any],
) -> int:
    """Keep enough authorized candidates for deterministic Design fallback."""

    page_limit = max(1, min(int(requested_limit), 100))
    if deterministic_design_question_types(query, query_plan).intersection(
        {"current_solution", "design_rationale", "module_change_reason"}
    ):
        return min(100, max(page_limit, 24))
    return page_limit


def design_judgment_representatives(
    resources: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Use one candidate slot per Design object/type/current scope.

    Local and canonical projections remain available to the caller and are
    folded later with their exact selectors, but duplicate projections cannot
    crowd a different design object out of the semantic judgment budget.
    """

    selected: dict[tuple[str, str, str], dict[str, Any]] = {}
    order: list[tuple[str, str, str]] = []
    for item in resources:
        metadata = dict(dict(item.get("source", {})).get("metadata", {}))
        resource_type = str(item.get("resource_type", ""))
        object_key = str(
            item.get("design_object_key")
            or metadata.get("design_object_key", "")
        )
        scope_ref = str(
            item.get("governed_scope_ref")
            or metadata.get("governed_scope_ref", "")
            or dict(item.get("exact_selector", {})).get("scope_ref", "")
        )
        identity = object_key or str(item.get("resource_id", ""))
        key = (scope_ref, identity, resource_type)
        current = selected.get(key)
        if current is None:
            selected[key] = item
            order.append(key)
            continue
        if _design_projection_preference(item) > _design_projection_preference(
            current
        ):
            selected[key] = item
    return [selected[key] for key in order[: max(1, int(limit))]]


def _design_projection_preference(
    item: Mapping[str, Any],
) -> tuple[int, float, str]:
    resource_id = str(item.get("resource_id", ""))
    resource_type = str(item.get("resource_type", ""))
    canonical = int(
        (resource_type == "design_artifact" and resource_id.startswith("cview_"))
        or (
            resource_type == "design_evolution"
            and resource_id.startswith("canonical_")
        )
    )
    return (
        canonical,
        float(item.get("score", 0) or 0),
        str(item.get("updated_at", "")),
    )


def _is_design_query_intent_term(value: str) -> bool:
    """Remove query-intent n-grams from exact object-name matching.

    QueryPlan intentionally emits bounded 2/3/4-grams. A phrase such as
    ``当前设计方案`` therefore also produces ``前设`` and ``计方案``. Those
    fragments describe the question type, not the requested design object;
    requiring every fragment to appear in a title forced exact AIMC2 lookups
    through an unnecessary central LLM rerank.
    """

    term = str(value).strip().casefold()
    if not term:
        return True
    return any(
        term == phrase or (len(term) >= 2 and term in phrase)
        for phrase in _DESIGN_QUERY_INTENT_PHRASES
    )


def _enforce_design_fact_order(
    selected_ids: list[str],
    candidates: list[dict[str, Any]],
    preferred_type: str,
) -> list[str]:
    by_id = {str(item["resource_id"]): item for item in candidates}
    result: list[str] = []
    for resource_id in selected_ids:
        selected = by_id.get(resource_id, {})
        selected_key = _design_object_key_for_resource(selected)
        selected_scope = _design_scope_for_resource(selected)
        related = sorted(
            [
                item
                for item in candidates
                if selected_key
                and _design_object_key_for_resource(item) == selected_key
                and _design_scope_for_resource(item) == selected_scope
            ],
            key=lambda item: (
                item.get("resource_type") == preferred_type,
                float(item.get("score", 0) or 0),
                str(item.get("updated_at", "")),
            ),
            reverse=True,
        )
        for value in [
            *(str(item["resource_id"]) for item in related),
            resource_id,
        ]:
            if value and value not in result:
                result.append(value)
    return result


def _design_object_key_for_resource(item: Mapping[str, Any]) -> str:
    metadata = dict(dict(item.get("source", {})).get("metadata", {}))
    return str(
        item.get("design_object_key")
        or metadata.get("design_object_key", "")
    )


def _design_scope_for_resource(item: Mapping[str, Any]) -> str:
    metadata = dict(dict(item.get("source", {})).get("metadata", {}))
    return str(
        item.get("governed_scope_ref")
        or metadata.get("governed_scope_ref", "")
        or dict(item.get("exact_selector", {})).get("scope_ref", "")
    )


def _reorder_resource_ids(
    resources: list[dict[str, Any]],
    ordered_ids: list[str],
) -> list[dict[str, Any]]:
    order = {resource_id: index for index, resource_id in enumerate(ordered_ids)}
    return sorted(
        resources,
        key=lambda item: (
            order.get(str(item.get("resource_id", "")), len(order)),
            -float(item.get("score", 0) or 0),
            str(item.get("resource_id", "")),
        ),
    )


def invalidate_owner_handbook_projection(handbook: Any, owner_user_id: str) -> None:
    """Physically clear the global derived index after an owner mutation."""

    handbook.invalidate_owner(owner_user_id)


def authenticate_endpoint_request(
    path: str,
    headers: Any,
    credentials: EndpointCredentialRegistry,
) -> AuthenticatedPrincipal | None:
    if path in {
        "/health",
        "/owner-endpoints/register",
        CONTROL_SHUTDOWN_PATH,
    }:
        return None
    endpoint_id = str(headers.get("X-Shared-Context-Endpoint", ""))
    endpoint_secret = str(headers.get("X-Shared-Context-Endpoint-Token", ""))
    if not endpoint_id or not endpoint_secret:
        raise EndpointCredentialError("authenticated_endpoint_headers_required")
    return credentials.authenticate(endpoint_id, endpoint_secret)


def artifact_read_denied_payload(
    canonical_resource_id: str,
    reason: str,
    operation: str,
) -> dict[str, Any]:
    if "offline" in reason:
        status = "owner_offline"
    elif "stale" in reason:
        status = "stale"
    elif "not_active" in reason:
        status = "not_found"
    else:
        status = "needs_permission"
    return {
        "status": status,
        "resource_id": canonical_resource_id,
        "operation": operation,
        "reason": reason,
    }


def authenticated_principal_payload(payload: dict[str, Any]) -> AuthenticatedPrincipal:
    value = payload.get("_authenticated_principal")
    if not isinstance(value, dict):
        raise EndpointCredentialError("authenticated_principal_required")
    return AuthenticatedPrincipal(
        user_id=str(value.get("user_id", "")),
        endpoint_id=str(value.get("endpoint_id", "")),
        team_id=str(value.get("team_id", "")),
        roles=tuple(value.get("roles", [])),
        authenticated_at=str(value.get("authenticated_at", now_iso())),
    )


def require_closed_endpoint_registration_payload(payload: Mapping[str, Any]) -> None:
    required = {"endpoint_id", "owner_user_id", "team_id", "token"}
    allowed = required | {"status", "url", "confirm_shared_user_id"}
    unknown = sorted(set(payload) - allowed)
    if unknown:
        raise ValueError(
            "endpoint_registration_unknown_fields:" + ",".join(unknown)
        )
    missing = sorted(field for field in required if field not in payload)
    if missing:
        raise ValueError(
            "endpoint_registration_required_fields_missing:" + ",".join(missing)
        )
    if "confirm_shared_user_id" in payload and not isinstance(
        payload["confirm_shared_user_id"], bool
    ):
        raise ValueError("endpoint_registration_confirm_shared_user_id_boolean_required")


def require_closed_endpoint_status_payload(payload: Mapping[str, Any]) -> None:
    supplied = set(payload).difference(
        {"_authenticated_principal", "actor_user_id"}
    )
    allowed = {"status", "url", "token"}
    unknown = sorted(supplied - allowed)
    if unknown:
        raise ValueError(
            "endpoint_status_unknown_fields:" + ",".join(unknown)
        )
    if "status" not in supplied:
        raise ValueError("endpoint_status_required")
    if payload.get("status") not in {"online", "offline"}:
        raise ValueError("endpoint_status_online_or_offline_required")
    for field_name in ("url", "token"):
        if field_name in supplied and not isinstance(payload.get(field_name), str):
            raise ValueError(f"endpoint_status_{field_name}_string_required")


def require_closed_artifact_command_http_payload(
    payload: Mapping[str, Any],
    operation: str,
) -> None:
    contracts: dict[str, tuple[set[str], set[str]]] = {
        "submit": ({"command"}, {"command"}),
        "status": ({"command_id"}, {"command_id"}),
        "receipt": ({"command_id"}, {"command_id"}),
        "list": ({"cursor", "limit"}, set()),
        "withdraw": (
            {"command_id", "expected_status_cursor"},
            {"command_id", "expected_status_cursor"},
        ),
        "cancel": (
            {"command_id", "expected_status_cursor"},
            {"command_id", "expected_status_cursor"},
        ),
        "reviews_list": ({"cursor", "limit"}, set()),
        "resolve": (
            {"command_id", "decision", "expected_status_cursor"},
            {"command_id", "decision", "expected_status_cursor"},
        ),
    }
    if operation not in contracts:
        raise ValueError("artifact_command_http_operation_invalid")
    supplied = set(payload).difference(
        {"_authenticated_principal", "actor_user_id"}
    )
    allowed, required = contracts[operation]
    unknown = sorted(supplied - allowed)
    if unknown:
        raise ValueError(
            f"artifact_{operation}_unknown_fields:" + ",".join(unknown)
        )
    missing = sorted(required - supplied)
    if missing:
        raise ValueError(
            f"artifact_{operation}_required_fields_missing:"
            + ",".join(missing)
        )
    if operation == "submit":
        if not isinstance(payload.get("command"), dict):
            raise ValueError("artifact_submit_command_object_required")
        return
    if "command_id" in supplied:
        command_id = payload.get("command_id")
        if (
            not isinstance(command_id, str)
            or not command_id
            or len(command_id) > 192
            or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]{0,191}", command_id)
            is None
        ):
            raise ValueError("artifact_command_id_invalid")
    for field_name in ("cursor", "expected_status_cursor", "limit"):
        if field_name not in supplied:
            continue
        value = payload.get(field_name)
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"artifact_{field_name}_integer_required")
        if field_name == "cursor" and value < 0:
            raise ValueError("artifact_cursor_nonnegative_required")
        if field_name == "expected_status_cursor" and value < 1:
            raise ValueError("artifact_status_cursor_positive_required")
        if field_name == "limit" and not 1 <= value <= 200:
            raise ValueError("artifact_limit_range_invalid")
    if operation == "resolve" and payload.get("decision") not in {
        "accept",
        "reject",
    }:
        raise ValueError("artifact_review_decision_invalid")


def require_closed_broker_llm_doctor_payload(
    payload: Mapping[str, Any],
) -> None:
    supplied = set(payload).difference(
        {"_authenticated_principal", "actor_user_id"}
    )
    if supplied != {"check_connection"}:
        unknown = sorted(supplied - {"check_connection"})
        if unknown:
            raise ValueError(
                "broker_llm_doctor_unknown_fields:" + ",".join(unknown)
            )
        raise ValueError("broker_llm_doctor_check_connection_required")
    if not isinstance(payload.get("check_connection"), bool):
        raise ValueError("broker_llm_doctor_check_connection_boolean_required")


def require_closed_design_member_http_payload(
    payload: Mapping[str, Any],
    *,
    allowed_fields: set[str],
) -> None:
    supplied = set(payload).difference(
        {"_authenticated_principal", "actor_user_id"}
    )
    unknown = sorted(supplied - allowed_fields)
    if unknown:
        raise ValueError(
            "design_member_unknown_fields:" + ",".join(unknown)
        )


def central_fast_maintenance_poll_seconds() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS",
        "1",
    )
    try:
        return max(1, min(10, int(raw)))
    except ValueError:
        return 1


def central_fast_maintenance_batch_size() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_CENTRAL_FAST_BATCH_SIZE",
        "100",
    )
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return 100


def central_llm_maintenance_poll_seconds() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS",
        "2",
    )
    try:
        return max(1, min(60, int(raw)))
    except ValueError:
        return 2


def central_llm_maintenance_batch_size() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_CENTRAL_LLM_BATCH_SIZE",
        "32",
    )
    try:
        return max(1, min(100, int(raw)))
    except ValueError:
        return 32


def central_llm_maintenance_concurrency() -> int:
    raw = os.environ.get(
        "SHARED_CONTEXT_CENTRAL_LLM_CONCURRENCY",
        "8",
    )
    try:
        return max(1, min(32, int(raw)))
    except ValueError:
        return 8



def main(argv: list[str] | None = None) -> int:
    from ..contracts.llm_usage import configure_usage_home
    from .steward_llm import load_env_file

    parser = argparse.ArgumentParser(prog="shared-context-broker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--team-home", default="")
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    configure_usage_home(ContextPaths(team_root=Path(args.team_home) if args.team_home else None).team_root.parent)
    load_env_file()
    server = make_broker_server(args.host, args.port, Path(args.team_home) if args.team_home else None, args.token)
    print(json.dumps({"status": "serving", "mode": "broker", "host": args.host, "port": args.port}, ensure_ascii=False), flush=True)
    try:
        server.serve_forever()
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
