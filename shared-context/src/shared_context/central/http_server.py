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
from typing import Any, Mapping

from ..contracts.auth import AuthManager
from ..contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialError,
    EndpointCredentialRegistry,
    USER_OWNER_SYNC_CONTRACT,
)
from ..contracts.http_server import JsonHandler
from ..contracts.paths import ContextPaths
from ..contracts.serde import identity_from_dict, maintenance_job_from_dict, manifest_from_dict, project_from_dict, workspace_from_dict
from ..contracts.utils import now_iso, sha256_text, to_plain
from .broker import TeamBroker, is_artifact_registry_resource_id
from .control_plane import CentralGovernanceControlPlane
from .steward_llm import (
    CentralStewardLLMError,
    central_design_search_json,
)
from .user_handbook import HandbookQuery


class BrokerHTTPServer(ThreadingHTTPServer):
    def __init__(self, *args: Any, **kwargs: Any):
        self.maintenance_stop_event = threading.Event()
        super().__init__(*args, **kwargs)

    def shutdown(self) -> None:
        self.maintenance_stop_event.set()
        super().shutdown()

    def server_close(self) -> None:
        self.maintenance_stop_event.set()
        super().server_close()

def make_broker_server(host: str, port: int, team_home: Path | None = None, token: str = "") -> ThreadingHTTPServer:
    broker = TeamBroker(team_home)
    auth_paths = ContextPaths(team_home.parent if team_home else None, team_home)
    if token:
        store = broker.store
        store.write_json(auth_paths.root / "auth.json", {"token": token})
    endpoint_credentials = EndpointCredentialRegistry(broker.paths)
    governance = CentralGovernanceControlPlane(
        broker.paths,
        endpoint_credentials=endpoint_credentials,
        project_records=broker.list_projects(),
        broker=broker,
    )
    maintenance_state: dict[str, Any] = {
        "status": "pending",
        "poll_seconds": central_maintenance_poll_seconds(),
        "runs_in_broker_worker": True,
    }

    def run_maintenance_worker() -> None:
        poll = central_maintenance_poll_seconds()
        while not server.maintenance_stop_event.wait(poll):
            try:
                result = governance.process_once(limit_per_route=central_maintenance_batch_size())
            except Exception as exc:
                result = {"status": "error", "error_type": type(exc).__name__, "error": str(exc)}
            maintenance_state.clear()
            maintenance_state.update(
                {
                    **result,
                    "poll_seconds": poll,
                    "runs_in_broker_worker": True,
                }
            )

    def route_get(path: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/health":
            return {
                "status": "ok",
                "service": "shared-context-broker",
                "team_home": str(broker.paths.team_root),
                "background_maintenance": dict(maintenance_state),
            }
        return {"status": "not_found", "path": path}

    def route_post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
        if path == "/owner-endpoints/register":
            enrolled_principal = endpoint_credentials.enroll(
                endpoint_id=payload["endpoint_id"],
                user_id=payload["owner_user_id"],
                team_id=payload["team_id"],
                endpoint_secret=payload["token"],
                enrollment_credential=payload.get("enrollment_credential", ""),
            )
            owner_scope = governance.scope_directory.resolve_owner_private_scope(
                enrolled_principal
            )
            broker.register_owner_endpoint(
                endpoint_id=payload["endpoint_id"],
                owner_user_id=payload["owner_user_id"],
                status=payload.get("status", "online"),
                url=payload.get("url", ""),
                token=payload.get("token", ""),
            )
            return {
                "status": "ok",
                "endpoint_id": payload["endpoint_id"],
                "owner_private_scope": to_plain(owner_scope),
            }
        principal = authenticated_principal_payload(payload)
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
        if path == "/owner-endpoints/status":
            broker.register_owner_endpoint(
                endpoint_id=principal.endpoint_id,
                owner_user_id=principal.user_id,
                status=payload.get("status", "offline"),
                url=payload.get("url", ""),
                token=payload.get("token", ""),
            )
            return {"status": "ok", "endpoint_id": principal.endpoint_id}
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
            result = governance.proposal_engine.get_status(
                principal,
                route_scope=route_scope,
                proposal_id=str(payload["proposal_id"]),
                proposal_payload_hash=str(payload.get("proposal_payload_hash", "")),
            ) or {"status": "not_found"}
            if route_scope == "user_distillation" and isinstance(
                result.get("terminal_receipt"), Mapping
            ):
                result = dict(result)
                result["terminal_receipt"] = (
                    governance.generated_repository.owner_sync_receipt_projection(
                        result["terminal_receipt"]
                    )
                )
            return result
        if path == "/generated/proposals/receipt":
            receipt = governance.proposal_engine.get_receipt(
                principal,
                proposal_id=str(payload["proposal_id"]),
                proposal_payload_hash=str(payload.get("proposal_payload_hash", "")),
            )
            if (
                isinstance(receipt, Mapping)
                and receipt.get("route_scope") == "user_distillation"
            ):
                return governance.generated_repository.owner_sync_receipt_projection(
                    receipt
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
            owner_sync_only = route_scope == "user_distillation"
            if owner_sync_only:
                require_user_owner_sync_payload(
                    payload,
                    allowed_fields={
                        "route_scope",
                        "cursor",
                        "limit",
                        "catalog_snapshot_id",
                        "sync_contract",
                    },
                )
            result = governance.generated_repository.list_generated_route_assets(
                principal,
                route_scope=route_scope,
                resource_type=str(payload.get("resource_type", "")),
                governed_scope_ref=str(payload.get("governed_scope_ref", "")),
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 100) or 100),
                catalog_snapshot_id=str(payload.get("catalog_snapshot_id", "")),
                owner_sync_only=owner_sync_only,
            )
            if owner_sync_only:
                result["sync_contract"] = USER_OWNER_SYNC_CONTRACT
            return result
        if path == "/generated/changes":
            route_scope = str(payload["route_scope"])
            owner_sync_only = route_scope == "user_distillation"
            if owner_sync_only:
                require_user_owner_sync_payload(
                    payload,
                    allowed_fields={
                        "route_scope",
                        "cursor",
                        "limit",
                        "sync_contract",
                    },
                )
            result = governance.generated_repository.read_change_feed(
                principal,
                route_scope=route_scope,
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 200) or 200),
                owner_sync_only=owner_sync_only,
            )
            if owner_sync_only:
                result["sync_contract"] = USER_OWNER_SYNC_CONTRACT
            return result
        if path == "/generated/read":
            canonical_resource_id = str(payload["canonical_resource_id"])
            generated_manifest = governance.generated_repository.get_manifest(
                canonical_resource_id
            )
            if (
                generated_manifest is not None
                and generated_manifest.get("route_scope") == "user_distillation"
            ):
                raise PermissionError("user_generated_read_requires_handbook")
            exact = payload.get("exact_revision")
            return governance.generated_repository.read(
                principal,
                canonical_resource_id,
                requested_head=str(payload.get("requested_head", "")),
                exact_revision=int(exact) if exact is not None else None,
                operation=str(payload.get("operation", "full_text")),
                scope_ref=str(payload.get("scope_ref", "")),
                grant_id=str(payload.get("grant_id", "")),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                query=str(payload.get("query", "")),
            )
        if path == "/user-handbook/search":
            require_closed_handbook_http_payload(
                payload,
                allowed_fields={"query", "limit"},
                operation="search",
            )
            return governance.user_handbook.search(
                principal,
                handbook_query_from_payload(payload.get("query")),
                limit=handbook_positive_int_from_payload(payload, "limit", 8),
            )
        if path == "/user-handbook/read-exact":
            require_closed_handbook_http_payload(
                payload,
                allowed_fields={
                    "canonical_resource_id",
                    "exact_revision",
                    "expected_content_hash",
                    "operation",
                    "scope_ref",
                    "grant_id",
                    "start_line",
                    "line_count",
                    "query",
                },
                operation="read_exact",
            )
            return governance.user_handbook.read_exact(
                principal,
                str(payload["canonical_resource_id"]),
                exact_revision=handbook_positive_int_from_payload(payload, "exact_revision"),
                operation=str(payload.get("operation", "full_text")),
                expected_content_hash=handbook_content_hash_from_payload(payload),
                scope_ref=str(payload.get("scope_ref", "")),
                grant_id=str(payload.get("grant_id", "")),
                start_line=handbook_positive_int_from_payload(payload, "start_line", 1),
                line_count=handbook_positive_int_from_payload(payload, "line_count", 80),
                query=str(payload.get("query", "")),
            )
        if path == "/user-handbook/resolve-step-components":
            component_operation = payload.get("operation")
            if not isinstance(component_operation, str) or component_operation not in {
                "availability",
                "summary",
                "search",
                "line_range",
                "full_text",
            }:
                raise ValueError("handbook_component_operation_required")
            operation_fields: set[str] = set()
            if component_operation == "search":
                operation_fields = {"query", "max_results"}
            elif component_operation == "line_range":
                operation_fields = {"start_line", "line_count"}
            require_closed_handbook_http_payload(
                payload,
                allowed_fields={
                    "canonical_resource_id",
                    "exact_revision",
                    "expected_content_hash",
                    "step_key",
                    "scope_ref",
                    "grant_id",
                    "operation",
                    *operation_fields,
                },
                operation="resolve_step_components",
            )
            component_query = str(payload.get("query", ""))
            if component_operation == "search" and not component_query.strip():
                raise ValueError("handbook_component_query_required")
            component_start_line = (
                handbook_positive_int_from_payload(payload, "start_line")
                if component_operation == "line_range"
                else 1
            )
            component_line_count = (
                handbook_positive_int_from_payload(payload, "line_count")
                if component_operation == "line_range"
                else 80
            )
            if component_line_count > 500:
                raise ValueError("handbook_component_line_count_too_large")
            component_max_results = (
                handbook_positive_int_from_payload(payload, "max_results")
                if component_operation == "search"
                else 20
            )
            if component_max_results > 50:
                raise ValueError("handbook_component_max_results_too_large")
            return governance.user_handbook.resolve_step_components(
                principal,
                str(payload["canonical_resource_id"]),
                exact_revision=handbook_positive_int_from_payload(payload, "exact_revision"),
                expected_content_hash=handbook_content_hash_from_payload(payload),
                step_key=str(payload["step_key"]),
                operation=component_operation,
                scope_ref=str(payload.get("scope_ref", "")),
                grant_id=str(payload.get("grant_id", "")),
                query=component_query,
                start_line=component_start_line,
                line_count=component_line_count,
                max_results=component_max_results,
            )
        if path == "/owner-commands/submit":
            result = governance.user_control.submit(principal, payload["command"])
            if result.get("outcome") == "completed":
                invalidate_owner_handbook_projection(
                    governance.user_handbook,
                    principal.user_id,
                )
            return result
        if path == "/owner-commands/retry":
            command_id = payload["command_id"]
            if not isinstance(command_id, str) or not command_id:
                raise ValueError("owner_command_id_required")
            try:
                result = governance.user_control.retry(principal, command_id)
            except FileNotFoundError:
                return {"status": "not_found"}
            if result.get("outcome") == "completed":
                invalidate_owner_handbook_projection(
                    governance.user_handbook,
                    principal.user_id,
                )
            return result
        if path == "/owner-commands/status":
            return governance.user_control.get_command(principal, str(payload["command_id"])) or {
                "status": "not_found"
            }
        if path == "/owner-commands/list":
            return governance.user_control.list_commands(
                principal,
                cursor=int(payload.get("cursor", 0) or 0),
                limit=int(payload.get("limit", 100) or 100),
            )
        if path == "/owner-commands/deletion":
            return governance.user_control.get_deletion_status(
                principal,
                str(payload["command_id"]),
            ) or {"status": "not_found"}
        if path == "/owner-commands/purge-directives":
            return {"items": governance.user_control.pending_purge_directives(principal)}
        if path == "/owner-commands/purge-ack":
            return governance.user_control.acknowledge_endpoint_purge(
                principal,
                payload["acknowledgement"],
            )
        if path == "/artifacts/commands/submit":
            command = dict(payload["command"])
            return governance.artifact_registry.submit_command(
                str(command["command_id"]),
                str(command["command_payload_hash"]),
                str(command["operation"]),
                dict(command["payload"]),
                governance.artifact_principal(principal),
            )
        if path == "/artifacts/commands/status":
            return governance.artifact_registry.get_status(
                str(payload["command_id"]),
                governance.artifact_principal(principal),
            )
        if path == "/artifacts/commands/receipt":
            return governance.artifact_registry.get_terminal_receipt(
                str(payload["command_id"]),
                governance.artifact_principal(principal),
            ) or {"status": "not_found"}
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
                governance.artifact_principal(principal),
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
                governance.artifact_principal(principal),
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
            decision = governance.artifact_registry.select_read_binding(
                canonical_view_id,
                governance.artifact_principal(principal),
                str(payload.get("operation", "full_text")),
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
                operation=str(payload.get("operation", "full_text")),
                query=str(payload.get("query", "")),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                max_results=int(payload.get("max_results", 20) or 20),
                nonce=str(payload.get("nonce", "")),
            )
        if path == "/resources/publish":
            return broker.publish_resource(manifest_from_dict(payload["resource"]), identity_from_dict(payload["actor"]))
        if path == "/resources/revoke":
            return broker.revoke_resource(payload["resource_id"], identity_from_dict(payload["actor"]))
        if path == "/resources/search":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            page_limit = int(payload.get("limit", 10) or 10)
            manifest_catalog = broker.search_resources(
                identity,
                workspace,
                query=payload.get("query", ""),
                scope=payload.get("scope", "all"),
                limit=page_limit,
                rerank=payload.get("rerank", "auto"),
            )
            artifacts = governance.artifact_registry.search_resources(
                governance.artifact_principal(principal),
                query=str(payload.get("query", "")),
                scope=str(payload.get("scope", "all")),
                limit=page_limit,
            )
            generated = governance.generated_repository.search_resources(
                principal,
                query=str(payload.get("query", "")),
                scope=str(payload.get("scope", "all")),
                limit=page_limit,
                route_scopes=("design_thinking",),
            )
            # A generic record must never shadow any canonical Generated id,
            # including an asset that is not visible through this endpoint
            # (for example a User Handbook card).  Keep the planes disjoint at
            # the merge boundary instead of hydrating an untrusted fallback.
            generic_resources = [
                item
                for item in manifest_catalog.get("resources", [])
                if governance.generated_repository.get_manifest(
                    str(item.get("resource_id", ""))
                )
                is None
            ]
            combined = {
                str(item.get("resource_id", "")): dict(item)
                for item in [
                    *generic_resources,
                    *artifacts.get("resources", []),
                    *generated.get("resources", []),
                ]
                if item.get("resource_id")
            }
            ranked_resources = sorted(
                combined.values(),
                key=lambda item: (
                    -float(item.get("score", 0) or 0),
                    str(item.get("title", "")),
                    str(item.get("resource_id", "")),
                ),
            )
            ranked_resources, design_judgment = apply_design_search_judgment(
                query=str(payload.get("query", "")),
                query_plan=dict(manifest_catalog.get("query_plan", {})),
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
            return {
                "status": "ok",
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
                "design_evolution_judgment": design_judgment,
            }
        if path == "/resources/get":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            resource_id = str(payload["resource_id"])
            if is_artifact_registry_resource_id(resource_id):
                artifact_principal = governance.artifact_principal(principal)
                artifact = governance.artifact_registry.get_visible_resource(
                    resource_id,
                    artifact_principal,
                )
                if artifact is not None:
                    return {"status": "ok", "resource": artifact}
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
                )
                if generated is not None:
                    return {"status": "ok", "resource": generated}
                if governance.generated_repository.get_manifest(resource_id) is not None:
                    # A canonical Generated id must never fall through to a
                    # same-named generic shadow.
                    return {"status": "not_found", "resource_id": resource_id}
            return broker.get_visible_resource(resource_id, identity, workspace)
        if path == "/resources/search-meta":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            manifest_catalog = broker.search_meta(identity, workspace)
            artifacts = governance.artifact_registry.search_meta(
                governance.artifact_principal(principal)
            )
            generated = governance.generated_repository.search_meta(
                principal,
                route_scopes=("design_thinking",),
            )
            return {
                **manifest_catalog,
                "status": "ok",
                "catalog_version": (
                    f"{manifest_catalog.get('catalog_version', '')}|"
                    f"{artifacts['catalog_version']}|"
                    f"{generated['catalog_version']}"
                ),
                "permission_version": (
                    f"{manifest_catalog.get('permission_version', '')}|"
                    f"{artifacts['permission_version']}|"
                    f"{generated['permission_version']}"
                ),
            }
        if path == "/users/inspect":
            identity = identity_from_dict(payload["identity"])
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            return broker.inspect_user_context(
                payload.get("target_user_id", ""),
                identity,
                workspace=workspace,
                limit=int(payload.get("limit", 20) or 20),
            )
        if path == "/projects/upsert":
            result = broker.upsert_project(
                project_from_dict(payload["project"]),
                identity_from_dict(payload["actor"]),
            )
            if result.get("status") == "ok":
                governance.scope_projector.project_project_record(
                    project_from_dict(result["project"])
                )
            return result
        if path == "/projects/list":
            return {"status": "ok", "projects": [to_plain(item) for item in broker.list_projects()]}
        if path == "/projects/maintainers/set":
            result = broker.set_project_maintainers(
                payload["project_id"],
                payload.get("maintainer_user_ids", []),
                identity_from_dict(payload["actor"]),
                display_name=payload.get("display_name", ""),
                create_if_missing=bool(payload.get("create_if_missing", False)),
            )
            if result.get("status") == "ok":
                governance.scope_projector.project_project_record(
                    project_from_dict(result["project"])
                )
            return result
        if path == "/projects/members/set":
            result = broker.set_project_members(
                payload["project_id"],
                payload.get("member_user_ids", []),
                identity_from_dict(payload["actor"]),
            )
            if result.get("status") == "ok":
                governance.scope_projector.project_project_record(
                    project_from_dict(result["project"])
                )
            return result
        if path == "/projects/official-resources/add":
            return broker.add_project_official_resource(
                payload["project_id"],
                payload["resource_id"],
                identity_from_dict(payload["actor"]),
            )
        if path == "/maintenance/enqueue":
            return broker.enqueue_maintenance_job(
                maintenance_job_from_dict(payload["job"]),
                actor_user_id=payload.get("actor_user_id", ""),
            )
        if path == "/maintenance/run":
            return broker.run_maintenance_jobs(
                limit=int(payload.get("limit", 20) or 20),
                actor_user_id=payload.get("actor_user_id", "central_steward"),
            )
        if path == "/read-through":
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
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
                identity_from_dict(payload["requester"]),
                load_mode=payload.get("load_mode", "full_text"),
                workspace=workspace,
                nonce=payload.get("nonce", ""),
            )
            return to_plain(result)
        if path == "/read-through-slice":
            workspace = workspace_from_dict(payload["workspace"]) if payload.get("workspace") else None
            resource_id = str(payload["resource_id"])
            if is_artifact_registry_resource_id(resource_id):
                operation = str(payload.get("operation", "summary"))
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
                    query=str(payload.get("query", "")),
                    start_line=int(payload.get("start_line", 1) or 1),
                    line_count=int(payload.get("line_count", 80) or 80),
                    max_results=int(payload.get("max_results", 20) or 20),
                    nonce=str(payload.get("nonce", "")),
                )
            return broker.read_through_slice(
                resource_id,
                identity_from_dict(payload["requester"]),
                operation=payload.get("operation", "summary"),
                query=payload.get("query", ""),
                start_line=int(payload.get("start_line", 1) or 1),
                line_count=int(payload.get("line_count", 80) or 80),
                max_results=int(payload.get("max_results", 20) or 20),
                workspace=workspace,
                nonce=payload.get("nonce", ""),
            )
        return {"status": "not_found", "path": path}

    server = BrokerHTTPServer((host, port), JsonHandler)
    server.auth_manager = AuthManager(auth_paths)  # type: ignore[attr-defined]
    server.route_get = route_get  # type: ignore[attr-defined]
    server.route_post = route_post  # type: ignore[attr-defined]
    server.governance_control_plane = governance  # type: ignore[attr-defined]
    server.principal_factory = lambda path, headers: authenticate_endpoint_request(
        path,
        headers,
        endpoint_credentials,
    )  # type: ignore[attr-defined]
    threading.Thread(target=run_maintenance_worker, name="shared-context-central-maintenance", daemon=True).start()
    return server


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

    question_types = {
        str(item) for item in query_plan.get("question_types", [])
    }
    if not question_types.intersection(
        {"current_solution", "design_rationale", "module_change_reason"}
    ):
        return resources, {
            "status": "not_used",
            "reason": "not_design_query",
        }
    design_resources = [
        item
        for item in resources
        if item.get("resource_type")
        in {"design_artifact", "design_evolution"}
    ][:8]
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
    engineering_ids = [
        str(item.get("resource_id", "")) for item in engineering_order
    ]
    resources = _reorder_resource_ids(resources, engineering_ids)
    meaningful_terms = {
        str(item).strip().casefold()
        for item in query_plan.get("terms", [])
        if len(str(item).strip()) >= 2
        and str(item).strip().casefold()
        not in {
            "plan",
            "方案",
            "设计",
            "当前",
            "现在",
            "实际",
            "规划",
            "计划",
        }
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
    candidates: list[dict[str, Any]] = []
    for item in design_resources:
        metadata = dict(dict(item.get("source", {})).get("metadata", {}))
        candidates.append(
            {
                "resource_id": str(item.get("resource_id", "")),
                "resource_type": str(item.get("resource_type", "")),
                "subject": str(item.get("title", ""))[:500],
                "summary": str(
                    dict(item.get("content_index", {})).get("summary", "")
                )[:2000],
                "evolution_excerpt": str(
                    metadata.get("evolution_excerpt", "")
                )[:2000],
                "module_terms": [
                    str(value)[:200]
                    for value in metadata.get("module_terms", [])[:30]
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
            dict(query_plan),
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


def _enforce_design_fact_order(
    selected_ids: list[str],
    candidates: list[dict[str, Any]],
    preferred_type: str,
) -> list[str]:
    by_id = {str(item["resource_id"]): item for item in candidates}
    result: list[str] = []
    for resource_id in selected_ids:
        selected = by_id.get(resource_id, {})
        selected_key = str(selected.get("design_object_key", ""))
        related = [
            item
            for item in candidates
            if selected_key
            and item.get("design_object_key") == selected_key
            and item.get("resource_type") == preferred_type
        ]
        for value in [
            *(str(item["resource_id"]) for item in related),
            resource_id,
        ]:
            if value and value not in result:
                result.append(value)
    return result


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
    if path in {"/health", "/owner-endpoints/register"}:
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
        status = "forbidden"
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


def require_user_owner_sync_payload(
    payload: Mapping[str, Any],
    *,
    allowed_fields: set[str],
) -> None:
    if payload.get("sync_contract") != USER_OWNER_SYNC_CONTRACT:
        raise ValueError("user_generated_owner_sync_contract_required")
    supplied = set(payload).difference(
        {"_authenticated_principal", "actor_user_id"}
    )
    unknown = supplied.difference(allowed_fields)
    if unknown:
        raise ValueError(
            "user_generated_owner_sync_unknown_fields:"
            + ",".join(sorted(unknown))
        )


def handbook_query_from_payload(value: Any) -> HandbookQuery:
    if not isinstance(value, Mapping):
        raise ValueError("handbook_query_object_required")
    allowed_fields = {
        "owner_user_id",
        "question_type",
        "text",
        "resource_types",
        "work_domains",
        "terms",
        "problem_types",
        "question_types",
        "component_roles",
        "governed_scope_ref",
        "include_inferred",
        "maintenance_states",
    }
    unknown = sorted(set(value) - allowed_fields)
    if unknown:
        raise ValueError(
            "handbook_query_unknown_fields:" + ",".join(unknown)
        )

    def string_tuple(field: str, default: tuple[str, ...] = ()) -> tuple[str, ...]:
        raw = value.get(field)
        if raw is None:
            return default
        if not isinstance(raw, list):
            raise ValueError(f"handbook_query_{field}_array_required")
        return tuple(str(item) for item in raw)

    include_inferred = value.get("include_inferred", True)
    if not isinstance(include_inferred, bool):
        raise ValueError("handbook_query_include_inferred_boolean_required")
    return HandbookQuery(
        owner_user_id=str(value.get("owner_user_id", "")),
        question_type=str(value.get("question_type", "")),
        text=str(value.get("text", "")),
        resource_types=string_tuple("resource_types"),
        work_domains=string_tuple("work_domains"),
        terms=string_tuple("terms"),
        problem_types=string_tuple("problem_types"),
        question_types=string_tuple("question_types"),
        component_roles=string_tuple("component_roles"),
        governed_scope_ref=str(value.get("governed_scope_ref", "")),
        include_inferred=include_inferred,
        maintenance_states=string_tuple("maintenance_states", ("clean",)),
    )


def require_closed_handbook_http_payload(
    payload: Mapping[str, Any],
    *,
    allowed_fields: set[str],
    operation: str,
) -> None:
    supplied = set(payload).difference(
        {"_authenticated_principal", "actor_user_id"}
    )
    unknown = sorted(supplied - allowed_fields)
    if unknown:
        raise ValueError(
            f"handbook_{operation}_unknown_fields:" + ",".join(unknown)
        )


def handbook_content_hash_from_payload(payload: Mapping[str, Any]) -> str:
    value = payload.get("expected_content_hash")
    if not isinstance(value, str) or re.fullmatch(r"sha256:[0-9a-f]{64}", value) is None:
        raise ValueError("handbook_expected_content_hash_required")
    return value


def handbook_boolean_from_payload(
    payload: Mapping[str, Any],
    field: str,
    default: bool,
) -> bool:
    value = payload.get(field, default)
    if not isinstance(value, bool):
        raise ValueError(f"handbook_{field}_boolean_required")
    return value


def handbook_positive_int_from_payload(
    payload: Mapping[str, Any],
    field: str,
    default: int | None = None,
) -> int:
    value = payload.get(field, default)
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"handbook_{field}_positive_integer_required")
    return value


def central_maintenance_poll_seconds() -> int:
    raw = os.environ.get("SHARED_CONTEXT_CENTRAL_MAINTENANCE_POLL_SECONDS", "2")
    try:
        return max(1, min(60, int(raw)))
    except ValueError:
        return 2


def central_maintenance_batch_size() -> int:
    raw = os.environ.get("SHARED_CONTEXT_CENTRAL_MAINTENANCE_BATCH_SIZE", "3")
    try:
        return max(1, min(20, int(raw)))
    except ValueError:
        return 3



def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="shared-context-broker")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8766)
    parser.add_argument("--team-home", default="")
    parser.add_argument("--token", default="")
    args = parser.parse_args(argv)
    server = make_broker_server(args.host, args.port, Path(args.team_home) if args.team_home else None, args.token)
    print(json.dumps({"status": "serving", "mode": "broker", "host": args.host, "port": args.port}, ensure_ascii=False), flush=True)
    server.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
