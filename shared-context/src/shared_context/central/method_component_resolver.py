from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from ..contracts.governance import AuthenticatedPrincipal
from ..contracts.models import Identity
from ..contracts.query import validate_search_query
from ..contracts.utils import to_plain
from .artifact_registry import AuthenticatedArtifactPrincipal, CentralArtifactRegistry
from .broker import TeamBroker


COMPONENT_READ_OPERATIONS = ("summary", "search", "line_range", "full_text")
COMPONENT_RESOLUTION_OPERATIONS = frozenset(
    {"availability", *COMPONENT_READ_OPERATIONS}
)


class CentralMethodComponentResolver:
    """Resolve Handbook component contracts through the canonical Artifact plane."""

    def __init__(
        self,
        artifact_registry: CentralArtifactRegistry,
        broker: TeamBroker,
        artifact_principal: Callable[
            [AuthenticatedPrincipal], AuthenticatedArtifactPrincipal
        ],
    ) -> None:
        self.artifact_registry = artifact_registry
        self.broker = broker
        self.artifact_principal = artifact_principal

    def resolve(
        self,
        principal: AuthenticatedPrincipal,
        component_ref: Mapping[str, Any],
        *,
        operation: str,
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> Mapping[str, Any]:
        if operation not in COMPONENT_RESOLUTION_OPERATIONS:
            raise ValueError("component_resolution_operation_invalid")
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="component_resolution_query",
            )
        if operation in {"line_range", "full_text"} and (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or start_line < 1
            or isinstance(line_count, bool)
            or not isinstance(line_count, int)
            or not 1 <= line_count <= 500
        ):
            raise ValueError("component_resolution_line_range_invalid")
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or not 1 <= max_results <= 50
        ):
            raise ValueError("component_resolution_max_results_invalid")
        target = component_ref.get("component_target", {})
        strategy = str(component_ref.get("content_strategy", ""))
        if strategy == "local_only":
            return {
                "availability_state": "permission_required",
                "source_boundary": "local_only",
            }
        if strategy != "owner_read_through":
            return {
                "availability_state": "missing",
                "source_boundary": "invalid_content_strategy",
            }
        if not isinstance(target, Mapping):
            return {"availability_state": "missing", "source_boundary": "invalid_target"}
        if target.get("kind") != "canonical_artifact_view":
            return {
                "availability_state": "permission_required"
                if target.get("kind") == "endpoint_scoped_binding_ref"
                else "missing",
                "source_boundary": str(target.get("kind", "unresolved_contract_ref")),
            }
        canonical_id = str(target.get("canonical_artifact_resource_id", ""))
        canonical_view_id = str(
            target.get("canonical_artifact_view_id", "")
        )
        canonical_view_revision = int(
            target.get("canonical_view_revision", 0) or 0
        )
        route_scope = str(target.get("route_scope", ""))
        governed_scope_ref = str(target.get("governed_scope_ref", ""))
        expected_revision = int(
            component_ref.get(
                "expected_canonical_artifact_record_revision", 0
            )
            or 0
        )
        expected_digest = str(
            component_ref.get("expected_full_content_digest", "")
        )
        if (
            not canonical_id
            or not canonical_view_id
            or canonical_view_revision < 1
            or not route_scope
            or not governed_scope_ref
            or expected_revision < 1
            or not expected_digest.startswith("sha256:")
        ):
            return {
                "availability_state": "missing",
                "source_boundary": "incomplete_canonical_artifact_contract",
            }
        artifact_principal = self.artifact_principal(principal)
        requested_operations = (
            COMPONENT_READ_OPERATIONS
            if operation == "availability"
            else (operation,)
        )
        decisions = [
            (
                requested_operation,
                self.artifact_registry.select_current_read_binding(
                    canonical_view_id,
                    artifact_principal,
                    requested_operation,
                    expected_full_content_digest=expected_digest,
                    expected_record_revision=expected_revision,
                    expected_canonical_view_revision=canonical_view_revision,
                ),
            )
            for requested_operation in requested_operations
        ]
        allowed = [item for item in decisions if item[1].allowed]
        if not allowed:
            reasons = [item[1].reason for item in decisions]
            reason = next(
                (value for value in reasons if "offline" in value),
                reasons[0],
            )
            return {
                "availability_state": self._decision_state(reason),
                "available_read_operations": [],
                "source_boundary": f"canonical_artifact:{reason}",
            }
        online_allowed = [
            (
                item_operation,
                item_decision,
                self.broker.owner_endpoint_availability(
                    item_decision.owner_endpoint_id,
                    item_decision.owner_user_id,
                ),
            )
            for item_operation, item_decision in allowed
        ]
        online_allowed = [item for item in online_allowed if item[2].get("available")]
        if operation == "availability" and online_allowed:
            requested_operation, decision, endpoint = online_allowed[0]
        else:
            requested_operation, decision = allowed[0]
            endpoint = self.broker.owner_endpoint_availability(
                decision.owner_endpoint_id,
                decision.owner_user_id,
            )
        exact = {
            "artifact_record_revision": int(decision.canonical_record_revision),
            "full_content_digest": decision.full_content_digest,
            "canonical_artifact_resource_id": decision.canonical_resource_id,
            "canonical_artifact_view_id": decision.canonical_view_id,
            "canonical_artifact_view_revision": int(
                decision.canonical_view_revision
            ),
            "artifact_view_id": decision.artifact_view_id,
            "artifact_view_revision": int(decision.artifact_view_revision),
            "route_scope": decision.route_scope,
        }
        if (
            decision.canonical_resource_id != canonical_id
            or decision.canonical_view_id != canonical_view_id
            or int(decision.canonical_view_revision)
            != canonical_view_revision
            or decision.route_scope != route_scope
            or decision.governed_scope_ref != governed_scope_ref
        ):
            return {
                "availability_state": "stale",
                **exact,
                "source_boundary": "canonical_artifact:exact_view_mismatch",
            }
        if not endpoint.get("available"):
            return {
                "availability_state": "owner_offline",
                **exact,
                **(
                    {"available_read_operations": []}
                    if operation == "availability"
                    else {}
                ),
                "source_boundary": f"owner_read_through:{endpoint.get('reason', '')}",
            }
        if operation == "availability":
            available_operations = [item[0] for item in online_allowed]
            if not available_operations:
                return {
                    "availability_state": "owner_offline",
                    **exact,
                    "available_read_operations": [],
                    "source_boundary": "owner_read_through:owner_endpoint_unavailable",
                }
            return {
                "availability_state": "available",
                **exact,
                "available_read_operations": available_operations,
                "source_boundary": "owner_read_through_probe",
            }
        result = self.broker.read_authorized_artifact_binding(
            to_plain(decision),
            Identity(
                user_id=principal.user_id,
                local_device_id=principal.endpoint_id,
                team_id=principal.team_id,
            ),
            operation=requested_operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
            progressive=True,
        )
        status = str(result.get("status", ""))
        if status == "readable_now":
            read_payload_fields = {
                "content",
                "loaded_mode",
                "operation",
                "truncated",
                "source_complete",
                "content_complete",
                "at_source_end",
                "total_lines",
                "next_start_line",
                "returned_bytes",
                "source_total_bytes",
                "start_line",
                "end_line",
                "line_count",
                "lines",
                "range_complete",
                "continuation_required",
                "must_not_infer_source_end",
                "query",
                "matches",
                "match_count",
                "total_match_count",
                "search_complete",
                "must_not_infer_no_more_matches",
            }
            return {
                "availability_state": "available",
                **exact,
                "available_read_operations": [requested_operation],
                **{
                    key: value
                    for key, value in result.items()
                    if key in read_payload_fields
                },
                "source_boundary": str(
                    result.get("source_boundary", "owner_side_read_through")
                ),
            }
        reason = str(result.get("reason", status))
        return {
            "availability_state": self._read_state(status, reason),
            **exact,
            "source_boundary": f"owner_read_through:{reason}",
        }

    @staticmethod
    def _decision_state(reason: str) -> str:
        if "stale" in reason:
            return "stale"
        if "offline" in reason:
            return "owner_offline"
        if reason in {
            "artifact_not_active",
            "artifact_not_found",
            "artifact_view_not_active",
        }:
            return "missing"
        return "permission_required"

    @staticmethod
    def _read_state(status: str, reason: str) -> str:
        normalized = f"{status}:{reason}".casefold()
        if "offline" in normalized or "unavailable" in normalized:
            return "owner_offline"
        if any(token in normalized for token in ("stale", "digest", "version", "binding_mismatch")):
            return "stale"
        if status in {"not_found", "missing"}:
            return "missing"
        return "permission_required"
