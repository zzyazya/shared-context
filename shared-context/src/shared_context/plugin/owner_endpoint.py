from __future__ import annotations

from dataclasses import dataclass, replace
import hashlib
import hmac
import json
from pathlib import Path
import time
from typing import Any

from ..contracts.audit import AuditLog
from ..contracts.auth import AuthManager
from ..contracts.models import LocalPolicies, ReadResult, ResourceManifest, WorkspaceRecord
from ..contracts.query import validate_search_query
from .artifact_registry import (
    ArtifactPermissionDenied,
    ArtifactRecordConflict,
    ArtifactStableReadError,
    LocalArtifactRegistry,
    stable_full_file_version,
)
from .source_reader import LocalSourceReader
from .state import LocalState


OWNER_READ_CAPABILITY_SCHEMA = "owner_read_capability.v3"
OWNER_READ_CAPABILITY_MAX_TTL_SECONDS = 30
OWNER_READ_CAPABILITY_CLOCK_SKEW_SECONDS = 5
OWNER_READ_OPERATIONS = frozenset({"summary", "search", "line_range", "full_text"})


def owner_endpoint_source_resource(
    resource: ResourceManifest,
) -> ResourceManifest:
    """Translate the remote policy into the already-authorized local read.

    ``owner_read_through`` is the policy seen by a remote caller.  Once this
    endpoint has verified the signed capability, exact Artifact view, source
    version and active local grant, asking the local source reader to broker
    the same request again would recurse and reject a valid read.  Work on a
    copy so the persisted Route view keeps its remote-facing policy.
    """

    if resource.content_strategy.mode != "owner_read_through":
        return resource
    return replace(
        resource,
        content_strategy=replace(
            resource.content_strategy,
            mode="source_read",
        ),
    )


class OwnerReadCapabilityError(PermissionError):
    pass


@dataclass(frozen=True)
class AuthorizedOwnerRead:
    canonical_resource_id: str
    canonical_view_id: str
    canonical_view_revision: int
    artifact_view_id: str
    artifact_view_revision: int
    route_scope: str
    local_artifact_id: str
    local_binding_id: str
    local_record_revision: int
    requester_user_id: str
    requester_endpoint_id: str
    requester_team_id: str
    operation: str
    governed_scope_ref: str
    grant_scope_ref: str
    acl_version: int
    scope_lifecycle_epoch: int
    artifact_grant_id: str
    artifact_grant_revision: int
    nonce: str
    full_content_digest: str
    locator: str
    resource: ResourceManifest
    workspace: WorkspaceRecord | None
    policies: LocalPolicies


class OwnerLocalSidecar:
    def __init__(self, ctx_home: Path, team_home: Path | None = None):
        self.state = LocalState(ctx_home, team_home)
        self.paths = self.state.paths
        self.artifacts = LocalArtifactRegistry(self.paths.root)
        from ..service_manager import configure_service_token, service_auth_paths

        configure_service_token(self.paths, "sidecar")
        self.auth = AuthManager(service_auth_paths(self.paths, "sidecar"))
        self.nonce_store_path = self.paths.runtime / "owner-read-capability-nonces.json"

    def read_resource_content(
        self,
        capability: dict[str, Any],
        request: dict[str, Any],
    ) -> ReadResult:
        try:
            authorized = self._authorize_capability(capability, request, request_kind="content")
        except (OwnerReadCapabilityError, ArtifactPermissionDenied, ArtifactRecordConflict) as exc:
            resource_id = capability_resource_id(capability)
            load_mode = str(request.get("load_mode", "")) if isinstance(request, dict) else ""
            self._audit("owner_read", "capability_rejected", resource_id, "deny", str(exc))
            return ReadResult("forbidden", resource_id, reason=str(exc), loaded_mode=load_mode)

        result = LocalSourceReader(authorized.policies).read_source_resource(
            owner_endpoint_source_resource(authorized.resource),
            authorized.workspace,
            load_mode=str(request["load_mode"]),
        )
        if result.status == "readable_now":
            failure = self._verify_post_read_version(authorized)
            if failure:
                result = ReadResult(
                    "forbidden",
                    authorized.canonical_view_id,
                    reason=failure,
                    loaded_mode=str(request["load_mode"]),
                    source_boundary="owner_side_read_through",
                )
            else:
                result.resource_id = (
                    authorized.canonical_view_id
                    or authorized.canonical_resource_id
                )
                result.content_hash = authorized.full_content_digest
                result.source_boundary = "owner_side_read_through"
        else:
            result.resource_id = (
                authorized.canonical_view_id
                or authorized.canonical_resource_id
            )
            result.source_boundary = "owner_side_read_through"
        self._audit(
            "owner_read",
            authorized.requester_user_id,
            authorized.canonical_resource_id,
            "allow" if result.status == "readable_now" else "deny",
            result.reason or result.status,
            self._audit_payload(authorized, result.loaded_mode),
        )
        return result

    def read_resource_slice(
        self,
        capability: dict[str, Any],
        request: dict[str, Any],
    ) -> dict[str, Any]:
        try:
            authorized = self._authorize_capability(capability, request, request_kind="slice")
        except (OwnerReadCapabilityError, ArtifactPermissionDenied, ArtifactRecordConflict) as exc:
            resource_id = capability_resource_id(capability)
            operation = str(request.get("operation", "")) if isinstance(request, dict) else ""
            self._audit("owner_read_slice", "capability_rejected", resource_id, "deny", str(exc))
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "operation": operation,
                "reason": str(exc),
            }

        result = LocalSourceReader(authorized.policies).read_source_resource_slice(
            owner_endpoint_source_resource(authorized.resource),
            authorized.workspace,
            operation=str(request["operation"]),
            query=str(request["query"]),
            start_line=int(request["start_line"]),
            line_count=int(request["line_count"]),
            max_results=int(request["max_results"]),
        )
        if result.get("status") == "readable_now":
            failure = self._verify_post_read_version(authorized)
            if failure:
                result = {
                    "status": "forbidden",
                    "resource_id": authorized.canonical_view_id,
                    "operation": authorized.operation,
                    "reason": failure,
                    "source_boundary": "owner_side_read_through",
                }
            else:
                result["resource_id"] = (
                    authorized.canonical_view_id
                    or authorized.canonical_resource_id
                )
                result["content_hash"] = authorized.full_content_digest
                result["source_boundary"] = "owner_side_read_through"
        else:
            result["resource_id"] = (
                authorized.canonical_view_id
                or authorized.canonical_resource_id
            )
            result["source_boundary"] = "owner_side_read_through"
        self._audit(
            "owner_read_slice",
            authorized.requester_user_id,
            authorized.canonical_resource_id,
            "allow" if result.get("status") == "readable_now" else "deny",
            str(result.get("reason") or result.get("status") or ""),
            self._audit_payload(authorized, str(result.get("loaded_mode", ""))),
        )
        return result

    def _authorize_capability(
        self,
        capability: dict[str, Any],
        request: dict[str, Any],
        *,
        request_kind: str,
    ) -> AuthorizedOwnerRead:
        if not isinstance(capability, dict) or not isinstance(request, dict):
            raise OwnerReadCapabilityError("owner_read_capability_required")
        self._verify_capability_signature(capability)
        operation = self._validate_request(capability, request, request_kind)
        now_epoch = int(time.time())
        issued_at = strict_int(capability.get("issued_at_epoch"), "owner_read_capability_issued_at_invalid")
        expires_at = strict_int(capability.get("expires_at_epoch"), "owner_read_capability_expires_at_invalid")
        if issued_at > now_epoch + OWNER_READ_CAPABILITY_CLOCK_SKEW_SECONDS:
            raise OwnerReadCapabilityError("owner_read_capability_not_yet_valid")
        if expires_at <= now_epoch:
            raise OwnerReadCapabilityError("owner_read_capability_expired")
        if expires_at <= issued_at or expires_at - issued_at > OWNER_READ_CAPABILITY_MAX_TTL_SECONDS:
            raise OwnerReadCapabilityError("owner_read_capability_lifetime_invalid")
        if capability.get("schema_version") != OWNER_READ_CAPABILITY_SCHEMA:
            raise OwnerReadCapabilityError("owner_read_capability_schema_invalid")
        if capability.get("issuer") != "team_broker":
            raise OwnerReadCapabilityError("owner_read_capability_issuer_invalid")

        canonical_resource_id = required_text(capability, "canonical_resource_id")
        canonical_view_id = required_text(capability, "canonical_view_id")
        canonical_view_revision = strict_int(
            capability.get("canonical_view_revision"),
            "owner_read_capability_canonical_view_revision_invalid",
        )
        artifact_view_id = required_text(capability, "artifact_view_id")
        artifact_view_revision = strict_int(
            capability.get("artifact_view_revision"),
            "owner_read_capability_artifact_view_revision_invalid",
        )
        route_scope = required_text(capability, "route_scope")
        local_artifact_id = required_text(capability, "local_artifact_id")
        binding_id = required_text(capability, "binding_id")
        full_content_digest = required_text(capability, "full_content_digest")
        requester_user_id = required_text(capability, "requester_user_id")
        requester_endpoint_id = required_text(capability, "requester_endpoint_id")
        requester_team_id = required_text(capability, "requester_team_id")
        governed_scope_ref = required_text(capability, "governed_scope_ref")
        grant_scope_ref = required_text(capability, "grant_scope_ref")
        acl_version = strict_int(
            capability.get("acl_version"),
            "owner_read_capability_acl_version_invalid",
        )
        scope_lifecycle_epoch = strict_int(
            capability.get("scope_lifecycle_epoch"),
            "owner_read_capability_scope_lifecycle_invalid",
        )
        artifact_grant_id = required_text(capability, "artifact_grant_id")
        artifact_grant_revision = strict_int(
            capability.get("artifact_grant_revision"),
            "owner_read_capability_grant_revision_invalid",
        )
        nonce = required_text(capability, "nonce")
        record_revision = strict_int(
            capability.get("artifact_record_revision"),
            "owner_read_capability_artifact_revision_invalid",
        )
        if (
            record_revision <= 0
            or canonical_view_revision <= 0
            or artifact_view_revision <= 0
            or not canonical_resource_id.startswith("cart_")
            or not canonical_view_id.startswith("cview_")
            or not artifact_view_id.startswith("aview_")
            or acl_version <= 0
            or scope_lifecycle_epoch <= 0
            or artifact_grant_revision <= 0
            or not full_content_digest.startswith("sha256:")
        ):
            raise OwnerReadCapabilityError("owner_read_capability_exact_version_invalid")

        identity = self.state.get_identity()
        if identity is None:
            raise OwnerReadCapabilityError("owner_identity_missing")
        if required_text(capability, "issuer_endpoint_id") != identity.local_device_id:
            raise OwnerReadCapabilityError("owner_read_capability_issuer_endpoint_mismatch")
        if required_text(capability, "audience_endpoint_id") != identity.local_device_id:
            raise OwnerReadCapabilityError("owner_read_capability_audience_mismatch")
        if requester_team_id != identity.team_id:
            raise OwnerReadCapabilityError("owner_read_capability_team_mismatch")
        policies = self.state.get_policies()
        if not (
            policies.workspace_index_enabled
            and policies.artifact_index_enabled
            and policies.owner_read_through_enabled
        ):
            raise ArtifactPermissionDenied("artifact_read_through_policy_disabled")

        record = self.artifacts.get_record(local_artifact_id)
        if record is None:
            raise OwnerReadCapabilityError("owner_read_capability_artifact_missing")
        route_view = dict(
            dict(record.get("route_views", {})).get(artifact_view_id, {})
        )
        canonical_view = dict(
            dict(record.get("canonical_views", {})).get(artifact_view_id, {})
        )
        resource = self.state.find_resource(artifact_view_id)
        if resource is None:
            raise OwnerReadCapabilityError(
                "owner_read_capability_exact_artifact_view_required"
            )
        metadata = resource.source.metadata
        binding = next(
            (
                item
                for item in record.get("bindings", [])
                if item.get("binding_id") == binding_id and item.get("binding_status") == "active"
            ),
            None,
        )
        source_version = dict(record.get("source_version", {}))
        if (
            resource.owner_user_id != identity.user_id
            or resource.source.owner_endpoint_id != identity.local_device_id
            or resource.resource_id != artifact_view_id
            or metadata.get("identity_kind") != "local_artifact"
            or str(metadata.get("local_artifact_id", "")) != local_artifact_id
            or str(metadata.get("artifact_view_id", "")) != artifact_view_id
            or int(metadata.get("artifact_view_revision", 0) or 0)
            != artifact_view_revision
            or str(metadata.get("route_scope", "")) != route_scope
            or str(metadata.get("governed_view_scope_ref", ""))
            != governed_scope_ref
            or int(metadata.get("artifact_record_revision", 0) or 0) != record_revision
            or str(metadata.get("binding_id", "")) != binding_id
            or str(metadata.get("full_version_digest", "")) != full_content_digest
            or resource.source.last_known_hash != full_content_digest
            or str(record.get("principal_user_id", "")) != identity.user_id
            or str(record.get("principal_endpoint_id", "")) != identity.local_device_id
            or str(record.get("lifecycle_status", "")) != "active"
            or int(record.get("record_revision", 0) or 0) != record_revision
            or str(source_version.get("full_content_digest", "")) != full_content_digest
            or binding is None
            or not route_view
            or str(route_view.get("local_artifact_id", ""))
            != local_artifact_id
            or str(route_view.get("artifact_view_id", ""))
            != artifact_view_id
            or str(route_view.get("route_scope", "")) != route_scope
            or str(route_view.get("scope_ref", "")) != governed_scope_ref
            or int(route_view.get("view_revision", 0) or 0)
            != artifact_view_revision
            or int(route_view.get("source_record_revision", 0) or 0)
            != record_revision
            or str(route_view.get("full_content_digest", ""))
            != full_content_digest
            or str(route_view.get("lifecycle_status", "")) != "active"
            or not canonical_view
            or str(canonical_view.get("status", "")) != "bound"
            or str(canonical_view.get("artifact_view_id", ""))
            != artifact_view_id
            or str(canonical_view.get("canonical_resource_id", ""))
            != canonical_resource_id
            or str(canonical_view.get("canonical_view_id", ""))
            != canonical_view_id
            or int(canonical_view.get("canonical_view_revision", 0) or 0)
            != canonical_view_revision
            or str(canonical_view.get("route_scope", "")) != route_scope
            or str(canonical_view.get("view_scope_ref", ""))
            != governed_scope_ref
            or int(
                canonical_view.get("accepted_local_record_revision", 0) or 0
            )
            != record_revision
            or str(canonical_view.get("canonical_content_digest", ""))
            != full_content_digest
        ):
            raise OwnerReadCapabilityError("owner_read_capability_artifact_binding_mismatch")

        locator = self.artifacts.resolve_locator(local_artifact_id, binding_id)
        if not locator:
            raise OwnerReadCapabilityError("owner_read_capability_locator_unavailable")
        self._verify_pre_read_version(locator, full_content_digest)
        self._consume_nonce(capability, now_epoch, expires_at)

        decision = self.artifacts.authorize_read(
            local_artifact_id,
            operation,
            grant_scope_ref,
            acl_version,
            scope_lifecycle_epoch,
            artifact_grant_id,
            artifact_grant_revision,
            canonical_resource_id=canonical_resource_id,
            canonical_view_id=canonical_view_id,
            canonical_view_revision=canonical_view_revision,
            artifact_view_id=artifact_view_id,
            artifact_view_revision=artifact_view_revision,
            route_scope=route_scope,
            governed_scope_ref=governed_scope_ref,
            workspace_index_enabled=policies.workspace_index_enabled,
            artifact_index_enabled=policies.artifact_index_enabled,
            owner_read_through_enabled=policies.owner_read_through_enabled,
        )
        if (
            not decision.allowed
            or decision.binding_id != binding_id
            or decision.full_content_digest != full_content_digest
            or decision.canonical_resource_id != canonical_resource_id
            or decision.canonical_view_id != canonical_view_id
            or decision.canonical_view_revision != canonical_view_revision
            or decision.artifact_view_id != artifact_view_id
            or decision.artifact_view_revision != artifact_view_revision
            or decision.route_scope != route_scope
            or decision.governed_scope_ref != governed_scope_ref
            or decision.grant_scope_ref != grant_scope_ref
        ):
            raise ArtifactPermissionDenied(decision.reason or "artifact_read_through_denied")
        resource.source.locator = locator
        workspace = self.state.find_workspace(resource.workspace_id) if resource.workspace_id else None
        return AuthorizedOwnerRead(
            canonical_resource_id=canonical_resource_id,
            canonical_view_id=canonical_view_id,
            canonical_view_revision=canonical_view_revision,
            artifact_view_id=artifact_view_id,
            artifact_view_revision=artifact_view_revision,
            route_scope=route_scope,
            local_artifact_id=local_artifact_id,
            local_binding_id=binding_id,
            local_record_revision=record_revision,
            requester_user_id=requester_user_id,
            requester_endpoint_id=requester_endpoint_id,
            requester_team_id=requester_team_id,
            operation=operation,
            governed_scope_ref=governed_scope_ref,
            grant_scope_ref=grant_scope_ref,
            acl_version=acl_version,
            scope_lifecycle_epoch=scope_lifecycle_epoch,
            artifact_grant_id=artifact_grant_id,
            artifact_grant_revision=artifact_grant_revision,
            nonce=nonce,
            full_content_digest=full_content_digest,
            locator=locator,
            resource=resource,
            workspace=workspace,
            policies=policies,
        )

    def _verify_capability_signature(self, capability: dict[str, Any]) -> None:
        signature = str(capability.get("signature", ""))
        if not signature:
            raise OwnerReadCapabilityError("owner_read_capability_signature_required")
        expected = sign_owner_read_capability(capability, self.auth.get_or_create_token())
        if not hmac.compare_digest(signature, expected):
            raise OwnerReadCapabilityError("owner_read_capability_signature_invalid")

    def _validate_request(
        self,
        capability: dict[str, Any],
        request: dict[str, Any],
        request_kind: str,
    ) -> str:
        expected_hash = owner_read_payload_hash(request)
        if not hmac.compare_digest(str(capability.get("request_hash", "")), expected_hash):
            raise OwnerReadCapabilityError("owner_read_capability_request_mismatch")
        if request_kind == "content":
            if set(request) != {"load_mode"}:
                raise OwnerReadCapabilityError("owner_read_content_request_invalid")
            operation = str(request.get("load_mode", "")).strip().lower()
            if operation not in {"summary", "full_text"} or request.get("load_mode") != operation:
                raise OwnerReadCapabilityError("owner_read_load_mode_invalid")
        elif request_kind == "slice":
            required = {"operation", "query", "start_line", "line_count", "max_results"}
            if set(request) != required:
                raise OwnerReadCapabilityError("owner_read_slice_request_invalid")
            operation = str(request.get("operation", "")).strip().lower()
            if operation not in OWNER_READ_OPERATIONS or request.get("operation") != operation:
                raise OwnerReadCapabilityError("owner_read_operation_invalid")
            if not isinstance(request.get("query"), str) or any(
                not isinstance(request.get(key), int) or isinstance(request.get(key), bool)
                for key in ("start_line", "line_count", "max_results")
            ):
                raise OwnerReadCapabilityError("owner_read_slice_parameters_invalid")
            if operation == "search":
                try:
                    validate_search_query(
                        request.get("query"),
                        allow_empty=False,
                        reason_prefix="owner_read_query",
                    )
                except ValueError as exc:
                    raise OwnerReadCapabilityError(str(exc)) from exc
        else:
            raise OwnerReadCapabilityError("owner_read_request_kind_invalid")
        if str(capability.get("operation", "")) != operation:
            raise OwnerReadCapabilityError("owner_read_capability_operation_mismatch")
        return operation

    def _verify_pre_read_version(self, locator: str, expected_digest: str) -> None:
        try:
            version = stable_full_file_version(Path(locator))
        except (ArtifactStableReadError, OSError) as exc:
            raise OwnerReadCapabilityError("owner_read_source_version_unstable") from exc
        if version.full_content_digest != expected_digest:
            raise OwnerReadCapabilityError("owner_read_source_version_changed")

    def _verify_post_read_version(self, authorized: AuthorizedOwnerRead) -> str:
        try:
            version = stable_full_file_version(Path(authorized.locator))
        except (ArtifactStableReadError, OSError):
            return "owner_read_source_version_unstable"
        if version.full_content_digest != authorized.full_content_digest:
            return "owner_read_source_version_changed"
        record = self.artifacts.get_record(authorized.local_artifact_id)
        if record is None or str(record.get("lifecycle_status", "")) != "active":
            return "owner_read_artifact_no_longer_active"
        if int(record.get("record_revision", 0) or 0) != authorized.local_record_revision:
            return "owner_read_artifact_revision_changed"
        source_version = dict(record.get("source_version", {}))
        if source_version.get("full_content_digest") != authorized.full_content_digest:
            return "owner_read_artifact_digest_changed"
        binding = next(
            (
                item
                for item in record.get("bindings", [])
                if item.get("binding_id") == authorized.local_binding_id
                and item.get("binding_status") == "active"
            ),
            None,
        )
        if binding is None:
            return "owner_read_artifact_binding_changed"
        route_view = dict(
            dict(record.get("route_views", {})).get(
                authorized.artifact_view_id,
                {},
            )
        )
        canonical_view = dict(
            dict(record.get("canonical_views", {})).get(
                authorized.artifact_view_id,
                {},
            )
        )
        resource = self.state.find_resource(authorized.artifact_view_id)
        if (
            resource is None
            or resource.resource_id != authorized.artifact_view_id
            or str(resource.source.metadata.get("artifact_view_id", ""))
            != authorized.artifact_view_id
            or int(
                resource.source.metadata.get("artifact_view_revision", 0) or 0
            )
            != authorized.artifact_view_revision
            or str(resource.source.metadata.get("route_scope", ""))
            != authorized.route_scope
            or str(
                resource.source.metadata.get("governed_view_scope_ref", "")
            )
            != authorized.governed_scope_ref
            or not route_view
            or str(route_view.get("lifecycle_status", "")) != "active"
            or str(route_view.get("route_scope", ""))
            != authorized.route_scope
            or str(route_view.get("scope_ref", ""))
            != authorized.governed_scope_ref
            or int(route_view.get("view_revision", 0) or 0)
            != authorized.artifact_view_revision
            or int(route_view.get("source_record_revision", 0) or 0)
            != authorized.local_record_revision
            or str(route_view.get("full_content_digest", ""))
            != authorized.full_content_digest
            or not canonical_view
            or str(canonical_view.get("status", "")) != "bound"
            or str(canonical_view.get("canonical_resource_id", ""))
            != authorized.canonical_resource_id
            or str(canonical_view.get("canonical_view_id", ""))
            != authorized.canonical_view_id
            or int(canonical_view.get("canonical_view_revision", 0) or 0)
            != authorized.canonical_view_revision
            or str(canonical_view.get("route_scope", ""))
            != authorized.route_scope
            or str(canonical_view.get("view_scope_ref", ""))
            != authorized.governed_scope_ref
            or int(
                canonical_view.get("accepted_local_record_revision", 0) or 0
            )
            != authorized.local_record_revision
            or str(canonical_view.get("canonical_content_digest", ""))
            != authorized.full_content_digest
        ):
            return "owner_read_artifact_view_changed"
        decision = self.artifacts.authorize_read(
            authorized.local_artifact_id,
            authorized.operation,
            authorized.grant_scope_ref,
            authorized.acl_version,
            authorized.scope_lifecycle_epoch,
            authorized.artifact_grant_id,
            authorized.artifact_grant_revision,
            canonical_resource_id=authorized.canonical_resource_id,
            canonical_view_id=authorized.canonical_view_id,
            canonical_view_revision=authorized.canonical_view_revision,
            artifact_view_id=authorized.artifact_view_id,
            artifact_view_revision=authorized.artifact_view_revision,
            route_scope=authorized.route_scope,
            governed_scope_ref=authorized.governed_scope_ref,
            workspace_index_enabled=authorized.policies.workspace_index_enabled,
            artifact_index_enabled=authorized.policies.artifact_index_enabled,
            owner_read_through_enabled=authorized.policies.owner_read_through_enabled,
        )
        if (
            not decision.allowed
            or decision.binding_id != authorized.local_binding_id
            or decision.full_content_digest != authorized.full_content_digest
            or decision.canonical_resource_id
            != authorized.canonical_resource_id
            or decision.canonical_view_id != authorized.canonical_view_id
            or decision.canonical_view_revision
            != authorized.canonical_view_revision
            or decision.artifact_view_id != authorized.artifact_view_id
            or decision.artifact_view_revision
            != authorized.artifact_view_revision
            or decision.route_scope != authorized.route_scope
            or decision.governed_scope_ref
            != authorized.governed_scope_ref
            or decision.grant_scope_ref != authorized.grant_scope_ref
        ):
            return "owner_read_artifact_grant_changed"
        return ""

    def _consume_nonce(
        self,
        capability: dict[str, Any],
        now_epoch: int,
        expires_at: int,
    ) -> None:
        nonce_key = "sha256:" + hashlib.sha256(
            (
                str(capability.get("audience_endpoint_id", ""))
                + "\n"
                + str(capability.get("nonce", ""))
            ).encode("utf-8")
        ).hexdigest()
        with self.state.store.lock():
            data = self.state.store.read_json(
                self.nonce_store_path,
                {"schema_version": "owner_read_capability_nonces.v1", "used": {}},
            )
            used = {
                str(key): int(value)
                for key, value in dict(data.get("used", {})).items()
                if int(value) > now_epoch
            }
            if nonce_key in used:
                raise OwnerReadCapabilityError("owner_read_capability_replayed")
            used[nonce_key] = expires_at
            self.state.store.write_json(
                self.nonce_store_path,
                {"schema_version": "owner_read_capability_nonces.v1", "used": used},
            )

    def _audit_payload(self, authorized: AuthorizedOwnerRead, loaded_mode: str) -> dict[str, Any]:
        payload = {
            "requester_endpoint_id": authorized.requester_endpoint_id,
            "requester_team_id": authorized.requester_team_id,
            "operation": authorized.operation,
            "loaded_mode": loaded_mode,
            "governed_scope_ref": authorized.governed_scope_ref,
            "grant_scope_ref": authorized.grant_scope_ref,
        }
        if authorized.local_artifact_id:
            payload["local_artifact_id"] = authorized.local_artifact_id
            payload.update(
                {
                    "canonical_resource_id": authorized.canonical_resource_id,
                    "canonical_view_id": authorized.canonical_view_id,
                    "canonical_view_revision": authorized.canonical_view_revision,
                    "artifact_view_id": authorized.artifact_view_id,
                    "artifact_view_revision": authorized.artifact_view_revision,
                    "route_scope": authorized.route_scope,
                }
            )
        return payload

    def _audit(
        self,
        action: str,
        actor: str,
        resource_id: str,
        decision: str,
        reason: str,
        payload: dict[str, Any] | None = None,
    ) -> None:
        AuditLog(self.paths).record(
            "owner_sidecar",
            actor_user_id=actor,
            action=action,
            decision=decision,
            reason=reason,
            resource_id=resource_id,
            payload=payload or {},
        )


def required_text(capability: dict[str, Any], key: str) -> str:
    value = capability.get(key)
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise OwnerReadCapabilityError(f"owner_read_capability_{key}_invalid")
    return value


def strict_int(value: Any, reason: str) -> int:
    if not isinstance(value, int) or isinstance(value, bool):
        raise OwnerReadCapabilityError(reason)
    return value


def capability_resource_id(capability: Any) -> str:
    if not isinstance(capability, dict):
        return ""
    value = capability.get("canonical_resource_id", "")
    return str(value)[:300]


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
