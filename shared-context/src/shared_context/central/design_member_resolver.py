from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..contracts.design_member import (
    DESIGN_MEMBER_OPERATIONS,
    validate_design_member_read_result,
)
from ..contracts.governance import AuthenticatedPrincipal
from ..contracts.models import Identity
from ..contracts.query import validate_search_query
from ..contracts.selectors import validate_exact_resource_selector
from ..contracts.utils import to_plain
from .artifact_registry import (
    READ_OPERATIONS,
    AuthenticatedArtifactPrincipal,
    CentralArtifactRegistry,
    CentralReadDecision,
)
from .broker import TeamBroker
from .designs_vault import (
    CentralDesignVaultRepository as CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    GeneratedAssetConflictError,
)

_OWNER_READ_RAW_BASE_FIELDS = frozenset(
    {
        "status",
        "resource_id",
        "operation",
        "content_hash",
        "content",
        "loaded_mode",
        "reason",
        "source_boundary",
        "does_not_expose_path",
    }
)
_OWNER_READ_PROGRESSIVE_BASE_FIELDS = frozenset(
    {
        "truncated",
        "source_complete",
        "content_complete",
        "at_source_end",
        "total_lines",
        "next_start_line",
        "returned_bytes",
        "source_total_bytes",
    }
)
_OWNER_READ_RAW_FIELDS = {
    "summary": _OWNER_READ_RAW_BASE_FIELDS,
    "full_text": _OWNER_READ_RAW_BASE_FIELDS
    | _OWNER_READ_PROGRESSIVE_BASE_FIELDS
    | frozenset(
        {
            "start_line",
            "end_line",
            "range_complete",
            "continuation_required",
            "must_not_infer_source_end",
        }
    ),
    "search": _OWNER_READ_RAW_BASE_FIELDS
    | _OWNER_READ_PROGRESSIVE_BASE_FIELDS
    | frozenset(
        {
            "query",
            "matches",
            "match_count",
            "total_match_count",
            "search_complete",
            "must_not_infer_no_more_matches",
        }
    ),
    "line_range": _OWNER_READ_RAW_BASE_FIELDS
    | _OWNER_READ_PROGRESSIVE_BASE_FIELDS
    | frozenset(
        {
            "start_line",
            "end_line",
            "line_count",
            "lines",
            "range_complete",
            "must_not_infer_source_end",
        }
    ),
}
_OWNER_READ_FAILURE_METADATA_FIELDS = frozenset(
    {
        "retryable",
        "retry_after_seconds",
        "indexed_summary_available",
        "next_action",
    }
)
_OWNER_READ_BODY_FIELDS = frozenset(
    {"content", "query", "matches", "lines"}
)


class CentralDesignMemberResolver:
    """Progressively disclose one exact Artifact member of a Design Note."""

    def __init__(
        self,
        generated: CentralGeneratedAssetRepository,
        artifacts: CentralArtifactRegistry,
        broker: TeamBroker,
        artifact_principal: Callable[
            [AuthenticatedPrincipal], AuthenticatedArtifactPrincipal
        ],
    ) -> None:
        self.generated = generated
        self.artifacts = artifacts
        self.broker = broker
        self.artifact_principal = artifact_principal

    def resolve(
        self,
        principal: AuthenticatedPrincipal,
        *,
        parent_exact_selector: Mapping[str, Any],
        member_canonical_view_id: str,
        operation: str,
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> dict[str, Any]:
        if operation not in DESIGN_MEMBER_OPERATIONS:
            raise ValueError("design_member_operation_invalid")
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="design_member_query",
            )
        if operation in {"line_range", "full_text"} and (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or start_line < 1
            or isinstance(line_count, bool)
            or not isinstance(line_count, int)
            or not 1 <= line_count <= 500
        ):
            raise ValueError("design_member_line_range_invalid")
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or not 1 <= max_results <= 50
        ):
            raise ValueError("design_member_max_results_invalid")
        validated_parent = validate_exact_resource_selector(
            parent_exact_selector,
            expected_resource_id=str(
                parent_exact_selector.get("resource_id", "")
            ),
        )
        if validated_parent["plane"] != "generated":
            raise ValueError("design_member_parent_generated_selector_required")

        try:
            parent = self.generated.resolve_exact_design_artifact_member(
                principal,
                parent_exact_selector=validated_parent,
                member_canonical_view_id=member_canonical_view_id,
            )
        except GeneratedAssetConflictError as exc:
            return self._closed_failure(
                "stale",
                "design_member_parent_stale",
                validated_parent,
                member_canonical_view_id,
                operation,
            )
        except GeneratedAssetAuthorizationError as exc:
            if str(exc) != "design_member_not_found_in_parent":
                return self._closed_failure(
                    "needs_permission",
                    "design_member_parent_permission_required",
                    validated_parent,
                    member_canonical_view_id,
                    operation,
                )
            # Allow same-group design artifact siblings folded under the same
            # (governed_scope_ref, design_domain, design_object_key), strictly
            # verified against caller's artifact ACL below.
            parent_manifest = self.generated.get_manifest(
                str(validated_parent["canonical_resource_id"])
            )
            artifact_principal_check = self.artifact_principal(principal)
            sibling_proj = self.artifacts.get_visible_resource(
                member_canonical_view_id,
                artifact_principal_check,
                canonical_view_id=member_canonical_view_id,
            )
            if not isinstance(parent_manifest, Mapping) or not isinstance(sibling_proj, Mapping):
                return self._closed_failure(
                    "needs_permission",
                    "design_member_parent_permission_required",
                    validated_parent,
                    member_canonical_view_id,
                    operation,
                )
            sib_meta = dict((sibling_proj.get("source") or {}).get("metadata") or {})
            parent_obj_key = str(parent_manifest.get("design_object_key") or "").strip()
            parent_scope_ref = str(parent_manifest.get("governed_scope_ref") or "").strip()
            same_group = (
                str(sib_meta.get("route_scope") or "") == "design_thinking"
                and str(sib_meta.get("governed_scope_ref") or "") == parent_scope_ref
                and bool(parent_obj_key)
                and (
                    str(sib_meta.get("design_object_key") or "").strip()
                    == parent_obj_key
                    or (
                        str(sib_meta.get("artifact_role") or "")
                        == "design_artifact_member"
                        and str(sib_meta.get("parent_object_key") or "").strip()
                        == parent_obj_key
                    )
                )
            )
            if not same_group and parent_scope_ref:
                parent_member_vids = [
                    str(
                        m.get("canonical_view_id")
                        or dict(m.get("artifact_ref") or {}).get("artifact_view_id")
                        or ""
                    )
                    for m in (parent_manifest.get("artifact_members") or [])
                    if isinstance(m, Mapping)
                ]
                if parent_member_vids:
                    linked_members = self.artifacts.list_design_members_for_parent(
                        artifact_principal_check,
                        governed_scope_ref=parent_scope_ref,
                        parent_object_key=parent_obj_key,
                        parent_canonical_view_ids=parent_member_vids,
                    )
                    same_group = any(
                        str(item.get("canonical_view_id") or "")
                        == member_canonical_view_id
                        for item in linked_members
                    )
            if not same_group:
                return self._closed_failure(
                    "needs_permission",
                    "design_member_parent_permission_required",
                    validated_parent,
                    member_canonical_view_id,
                    operation,
                )
            parent = {
                "parent": parent_manifest,
                "member": {
                    "canonical_resource_id": str(sib_meta.get("canonical_resource_id") or ""),
                    "canonical_view_id": str(sib_meta.get("canonical_view_id") or member_canonical_view_id),
                    "full_version_digest": str(sib_meta.get("full_content_digest") or ""),
                    "governed_scope_ref": str(sib_meta.get("governed_scope_ref") or ""),
                    "title": str(sibling_proj.get("title") or sib_meta.get("title") or ""),
                    "document_role": str(sib_meta.get("document_role") or "unknown"),
                    "binding_display": str(
                        (sibling_proj.get("source") or {}).get("path_display")
                        or sib_meta.get("binding_display")
                        or ""
                    ),
                    "module_terms": [
                        str(item) for item in (sib_meta.get("module_terms") or [])
                    ][:30],
                },
            }

        member = dict(parent["member"])
        artifact_principal = self.artifact_principal(principal)
        projection = self.artifacts.get_visible_resource(
            member_canonical_view_id,
            artifact_principal,
            canonical_view_id=member_canonical_view_id,
        )
        if not isinstance(projection, Mapping):
            return self._closed_failure(
                "needs_permission",
                "design_member_artifact_not_visible",
                validated_parent,
                member_canonical_view_id,
                operation,
            )
        source = projection.get("source")
        metadata = (
            dict(source.get("metadata", {}))
            if isinstance(source, Mapping)
            else {}
        )
        artifact_selector_value = {
            "selector_version": "exact_resource_selector.v1",
            "plane": "artifact",
            "resource_id": member_canonical_view_id,
            "canonical_resource_id": str(
                metadata.get("canonical_resource_id", "")
            ),
            "canonical_view_id": str(
                metadata.get("canonical_view_id", "")
            ),
            "canonical_record_revision": int(
                metadata.get("canonical_record_revision", 0) or 0
            ),
            "canonical_view_revision": int(
                metadata.get("canonical_view_revision", 0) or 0
            ),
            "content_digest": str(
                metadata.get("full_content_digest", "")
            ),
            "scope_ref": str(metadata.get("governed_scope_ref", "")),
        }
        try:
            artifact_selector = validate_exact_resource_selector(
                artifact_selector_value,
                expected_resource_id=member_canonical_view_id,
            )
        except (TypeError, ValueError):
            return self._closed_failure(
                "stale",
                "design_member_artifact_exact_selector_invalid",
                validated_parent,
                member_canonical_view_id,
                operation,
            )
        if (
            str(metadata.get("route_scope", "")) != "design_thinking"
            or artifact_selector["canonical_resource_id"]
            != member.get("canonical_resource_id")
            or artifact_selector["canonical_view_id"]
            != member.get("canonical_view_id")
            or artifact_selector["scope_ref"]
            != member.get("governed_scope_ref")
        ):
            return self._closed_failure(
                "stale",
                "design_member_artifact_exact_contract_mismatch",
                validated_parent,
                member_canonical_view_id,
                operation,
            )
        # If the linked source Markdown was updated and re-indexed in
        # artifact_registry before a new design evolution commit rewrites
        # artifact_members[].full_version_digest, follow the live authorized
        # artifact digest for the exact same (canonical_resource_id,
        # canonical_view_id, scope_ref, route_scope) while keeping parent
        # exact_selector, ACL/read grants, and owner-side hash checks strict.
        live_digest = str(artifact_selector.get("content_digest") or "")
        if live_digest and live_digest != str(member.get("full_version_digest") or ""):
            member["full_version_digest"] = live_digest

        if operation == "availability":
            decisions = [
                (
                    item,
                    self._select_binding(
                        artifact_principal,
                        artifact_selector,
                        item,
                    ),
                )
                for item in sorted(READ_OPERATIONS)
            ]
            allowed = [(item, decision) for item, decision in decisions if decision.allowed]
            if not allowed:
                reason = self._strongest_reason(
                    [decision.reason for _, decision in decisions]
                )
                status = self._decision_status(reason)
                return self._resolved_failure(
                    status,
                    self._artifact_failure_reason(status),
                    validated_parent,
                    member,
                    artifact_selector,
                    operation,
                )
            online = [
                (item, decision)
                for item, decision in allowed
                if self.broker.owner_endpoint_availability(
                    decision.owner_endpoint_id,
                    decision.owner_user_id,
                ).get("available")
            ]
            if not online:
                return self._resolved_failure(
                    "owner_offline",
                    "design_member_artifact_owner_offline",
                    validated_parent,
                    member,
                    artifact_selector,
                    operation,
                )
            return self._envelope(
                validated_parent,
                member,
                artifact_selector,
                operation,
                {
                    "status": "available",
                    "availability_state": "available",
                    "operation": "availability",
                    "resource_id": member_canonical_view_id,
                    "available_read_operations": [item for item, _ in online],
                    "content_loaded": False,
                },
            )

        decision = self._select_binding(
            artifact_principal,
            artifact_selector,
            operation,
        )
        if not decision.allowed:
            status = self._decision_status(decision.reason)
            return self._resolved_failure(
                status,
                self._artifact_failure_reason(status),
                validated_parent,
                member,
                artifact_selector,
                operation,
            )
        raw = self.broker.read_authorized_artifact_binding(
            to_plain(decision),
            Identity(
                user_id=principal.user_id,
                local_device_id=principal.endpoint_id,
                team_id=principal.team_id,
            ),
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
            progressive=True,
        )
        raw_result = dict(raw)
        result = self._closed_owner_read_result(
            raw_result,
            member_canonical_view_id=member_canonical_view_id,
            operation=operation,
            content_digest=str(artifact_selector["content_digest"]),
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        )
        if result is None:
            return self._resolved_failure(
                "stale",
                "design_member_owner_read_response_invalid",
                validated_parent,
                member,
                artifact_selector,
                operation,
            )
        if result["status"] != "readable_now":
            return self._resolved_failure(
                self._canonical_read_failure_status(
                    str(result["status"]),
                    str(result["reason"]),
                ),
                str(result["reason"]),
                validated_parent,
                member,
                artifact_selector,
                operation,
            )
        return self._envelope(
            validated_parent,
            member,
            artifact_selector,
            operation,
            result,
        )

    @staticmethod
    def _closed_owner_read_result(
        raw: Mapping[str, Any],
        *,
        member_canonical_view_id: str,
        operation: str,
        content_digest: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ) -> dict[str, Any] | None:
        """Close the owner endpoint response before it crosses Central.

        Successful reads must echo the exact binding and operation-specific
        slice.  Failures retain status metadata only; body-bearing fields are
        never forwarded to the caller.
        """

        status = str(raw.get("status", ""))
        allowed_fields = _OWNER_READ_RAW_FIELDS[operation]
        if status != "readable_now":
            allowed_fields = allowed_fields | _OWNER_READ_FAILURE_METADATA_FIELDS
        if set(raw) - allowed_fields:
            return None
        if operation == "full_text" and "range_complete" in raw and not isinstance(raw["range_complete"], bool):
            return None
        if status != "readable_now":
            if any(raw.get(field) for field in _OWNER_READ_BODY_FIELDS):
                return None
            echoed_operation = str(raw.get("operation", ""))
            loaded_mode = str(raw.get("loaded_mode", ""))
            source_boundary = str(raw.get("source_boundary", ""))
            if (
                echoed_operation
                and echoed_operation != operation
                or loaded_mode
                and loaded_mode != operation
                or source_boundary
                and source_boundary != "owner_side_read_through"
            ):
                return None
            canonical_status = (
                CentralDesignMemberResolver._canonical_read_failure_status(
                    status,
                    str(raw.get("reason", "")),
                )
            )
            return {
                "status": canonical_status,
                "reason": CentralDesignMemberResolver._owner_read_failure_reason(
                    canonical_status
                ),
            }

        echoed_operation = str(raw.get("operation", ""))
        loaded_mode = str(raw.get("loaded_mode", ""))
        if (
            raw.get("resource_id") != member_canonical_view_id
            or loaded_mode != operation
            or (
                operation in {"search", "line_range"}
                and echoed_operation != operation
            )
            or (echoed_operation and echoed_operation != operation)
        ):
            return None
        candidate: dict[str, Any] = {
            "status": "readable_now",
            "availability_state": "available",
            "resource_id": member_canonical_view_id,
            "operation": operation,
            "content_hash": raw.get("content_hash"),
            "content": raw.get("content"),
            "loaded_mode": loaded_mode,
            "source_boundary": raw.get("source_boundary"),
            "content_loaded": True,
        }
        if operation != "summary":
            candidate.update(
                {
                    key: raw.get(key)
                    for key in _OWNER_READ_PROGRESSIVE_BASE_FIELDS
                }
            )
        if operation == "search":
            candidate.update(
                {
                    "query": raw.get("query"),
                    "matches": raw.get("matches"),
                    "match_count": raw.get("match_count"),
                    "total_match_count": raw.get("total_match_count"),
                    "search_complete": raw.get("search_complete"),
                    "must_not_infer_no_more_matches": raw.get(
                        "must_not_infer_no_more_matches"
                    ),
                }
            )
        elif operation == "line_range":
            candidate.update(
                {
                    "start_line": raw.get("start_line"),
                    "end_line": raw.get("end_line"),
                    "line_count": raw.get("line_count"),
                    "lines": raw.get("lines"),
                    "range_complete": raw.get("range_complete"),
                    "must_not_infer_source_end": raw.get(
                        "must_not_infer_source_end"
                    ),
                }
            )
        elif operation == "full_text":
            candidate.update(
                {
                    "start_line": raw.get("start_line"),
                    "end_line": raw.get("end_line"),
                    "continuation_required": raw.get(
                        "continuation_required"
                    ),
                    "must_not_infer_source_end": raw.get(
                        "must_not_infer_source_end"
                    ),
                }
            )
        if not validate_design_member_read_result(
            candidate,
            member_canonical_view_id=member_canonical_view_id,
            operation=operation,
            content_digest=content_digest,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        ):
            return None
        return candidate

    def _select_binding(
        self,
        principal: AuthenticatedArtifactPrincipal,
        selector: Mapping[str, Any],
        operation: str,
    ) -> CentralReadDecision:
        return self.artifacts.select_current_read_binding(
            str(selector["canonical_view_id"]),
            principal,
            operation,
            expected_full_content_digest=str(selector["content_digest"]),
            expected_record_revision=int(
                selector["canonical_record_revision"]
            ),
            expected_canonical_view_revision=int(
                selector["canonical_view_revision"]
            ),
        )

    @staticmethod
    def _envelope(
        parent: Mapping[str, Any],
        member: Mapping[str, Any],
        artifact_selector: Mapping[str, Any],
        operation: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "parent_exact_selector": dict(parent),
            "member": dict(member),
            "artifact_exact_selector": dict(artifact_selector),
            "operation": operation,
            "result": dict(result),
            "parent_body_read": False,
        }

    @classmethod
    def _resolved_failure(
        cls,
        status: str,
        reason: str,
        parent: Mapping[str, Any],
        member: Mapping[str, Any],
        artifact_selector: Mapping[str, Any],
        operation: str,
    ) -> dict[str, Any]:
        return cls._envelope(
            parent,
            member,
            artifact_selector,
            operation,
            {
                "status": status,
                "availability_state": cls._availability_state(status),
                "reason": reason,
                "resource_id": str(member.get("canonical_view_id", "")),
                "operation": operation,
                "content_loaded": False,
            },
        )

    @staticmethod
    def _closed_failure(
        status: str,
        reason: str,
        parent: Mapping[str, Any],
        member_canonical_view_id: str,
        operation: str,
    ) -> dict[str, Any]:
        result = {
            "status": status,
            "availability_state": CentralDesignMemberResolver._availability_state(
                status
            ),
            "reason": reason,
            "resource_id": member_canonical_view_id,
            "operation": operation,
            "content_loaded": False,
        }
        response: dict[str, Any] = {
            "status": status,
            "reason": reason,
            "parent_exact_selector": dict(parent),
            "member_canonical_view_id": member_canonical_view_id,
            "operation": operation,
            "result": result,
            "parent_body_read": False,
        }
        return response

    @staticmethod
    def _availability_state(status: str) -> str:
        return {
            "needs_permission": "permission_required",
            "stale": "stale",
            "owner_offline": "owner_offline",
            "missing": "missing",
        }.get(status, "permission_required")

    @staticmethod
    def _decision_status(reason: str) -> str:
        normalized = reason.casefold()
        if "stale" in normalized or "digest" in normalized or "revision" in normalized:
            return "stale"
        if "offline" in normalized:
            return "owner_offline"
        if "not_active" in normalized or "not_found" in normalized:
            return "missing"
        return "needs_permission"

    @staticmethod
    def _canonical_read_failure_status(status: str, reason: str) -> str:
        normalized = f"{status}:{reason}".casefold()
        if "offline" in normalized or "unavailable" in normalized:
            return "owner_offline"
        if any(
            token in normalized
            for token in ("stale", "digest", "revision", "binding_mismatch")
        ):
            return "stale"
        if status in {"missing", "not_found"}:
            return "missing"
        return "needs_permission"

    @staticmethod
    def _artifact_failure_reason(status: str) -> str:
        return {
            "stale": "design_member_artifact_binding_stale",
            "owner_offline": "design_member_artifact_owner_offline",
            "missing": "design_member_artifact_missing",
        }.get(status, "design_member_artifact_permission_required")

    @staticmethod
    def _owner_read_failure_reason(status: str) -> str:
        return {
            "stale": "design_member_owner_read_binding_stale",
            "owner_offline": "design_member_owner_endpoint_offline",
            "missing": "design_member_owner_read_missing",
        }.get(status, "design_member_owner_read_not_authorized")

    @staticmethod
    def _strongest_reason(reasons: list[str]) -> str:
        for token in ("stale", "offline", "not_active", "not_found"):
            for reason in reasons:
                if token in reason.casefold():
                    return reason
        return reasons[0] if reasons else "artifact_read_through_grant_missing"


__all__ = ["CentralDesignMemberResolver", "DESIGN_MEMBER_OPERATIONS"]
