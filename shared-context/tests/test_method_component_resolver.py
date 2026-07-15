from __future__ import annotations

import pytest

from shared_context.central.artifact_registry import CentralReadDecision
from shared_context.central.method_component_resolver import (
    CentralMethodComponentResolver,
)
from shared_context.contracts.governance import AuthenticatedPrincipal


class OperationScopedRegistry:
    def __init__(self, allowed_operation: str) -> None:
        self.allowed_operation = allowed_operation
        self.calls: list[str] = []

    def select_current_read_binding(
        self,
        canonical_view_id,
        principal,
        operation,
        **kwargs,
    ) -> CentralReadDecision:
        del canonical_view_id, principal, kwargs
        self.calls.append(operation)
        if operation != self.allowed_operation:
            return CentralReadDecision(
                False,
                "artifact_read_through_grant_missing",
            )
        return CentralReadDecision(
            True,
            "allowed",
            source_binding_id="binding-a",
            owner_user_id="gz1001",
            owner_endpoint_id="owner-endpoint",
            full_content_digest="sha256:" + "a" * 64,
            local_artifact_id="lart-a",
            local_binding_id="local-binding-a",
            local_record_revision=4,
            source_binding_revision=3,
            governed_scope_ref="scope-owner-gz1001",
            grant_scope_ref="scope-project-a",
            acl_version="1",
            canonical_record_revision=7,
            scope_lifecycle_epoch=1,
            grant_id="grant-a",
            grant_revision=2,
            canonical_view_id="cview-a",
            canonical_view_revision=5,
            artifact_view_id="aview-a",
            artifact_view_revision=6,
            route_scope="user_distillation",
            canonical_resource_id="cart-a",
        )


class RecordingBroker:
    def __init__(self) -> None:
        self.read_calls: list[dict] = []

    def owner_endpoint_availability(self, endpoint_id, owner_user_id):
        assert endpoint_id == "owner-endpoint"
        assert owner_user_id == "gz1001"
        return {"available": True}

    def read_authorized_artifact_binding(
        self,
        binding,
        requester,
        **kwargs,
    ):
        del binding, requester
        self.read_calls.append(dict(kwargs))
        return {
            "status": "readable_now",
            "operation": kwargs["operation"],
            "loaded_mode": kwargs["operation"],
            "content": f"authorized:{kwargs['operation']}",
            "content_hash": "sha256:" + "a" * 64,
            "source_boundary": "owner_side_read_through",
        }


def component_ref() -> dict:
    return {
        "content_strategy": "owner_read_through",
        "expected_canonical_artifact_record_revision": 7,
        "expected_full_content_digest": "sha256:" + "a" * 64,
        "component_target": {
            "kind": "canonical_artifact_view",
            "canonical_artifact_resource_id": "cart-a",
            "canonical_artifact_view_id": "cview-a",
            "canonical_view_revision": 5,
            "route_scope": "user_distillation",
            "governed_scope_ref": "scope-owner-gz1001",
        },
    }


def resolver_for(operation: str):
    registry = OperationScopedRegistry(operation)
    broker = RecordingBroker()
    resolver = CentralMethodComponentResolver(
        registry,
        broker,
        lambda principal: principal,
    )
    return resolver, registry, broker


@pytest.mark.parametrize(
    ("operation", "kwargs"),
    [
        ("summary", {}),
        ("search", {"query": "workflow", "max_results": 3}),
        ("line_range", {"start_line": 2, "line_count": 4}),
        ("full_text", {}),
    ],
)
def test_component_read_uses_only_the_explicitly_granted_operation(
    operation: str,
    kwargs: dict,
) -> None:
    resolver, registry, broker = resolver_for(operation)

    result = resolver.resolve(
        AuthenticatedPrincipal("gz2002", "member-endpoint", "team-a"),
        component_ref(),
        operation=operation,
        **kwargs,
    )

    assert result["availability_state"] == "available"
    assert result["content"] == f"authorized:{operation}"
    assert result["available_read_operations"] == [operation]
    assert registry.calls == [operation]
    assert broker.read_calls[0]["operation"] == operation
    assert broker.read_calls[0]["query"] == kwargs.get("query", "")
    assert broker.read_calls[0]["start_line"] == kwargs.get("start_line", 1)
    assert broker.read_calls[0]["line_count"] == kwargs.get("line_count", 80)
    assert broker.read_calls[0]["max_results"] == kwargs.get("max_results", 20)


@pytest.mark.parametrize(
    "allowed_operation",
    ["summary", "search", "line_range", "full_text"],
)
def test_component_availability_accepts_any_minimal_operation_grant_without_reading(
    allowed_operation: str,
) -> None:
    resolver, registry, broker = resolver_for(allowed_operation)

    result = resolver.resolve(
        AuthenticatedPrincipal("gz2002", "member-endpoint", "team-a"),
        component_ref(),
        operation="availability",
    )

    assert result["availability_state"] == "available"
    assert result["available_read_operations"] == [allowed_operation]
    assert registry.calls == ["summary", "search", "line_range", "full_text"]
    assert broker.read_calls == []


def test_component_read_does_not_upgrade_a_summary_only_grant_to_full_text() -> None:
    resolver, registry, broker = resolver_for("summary")

    result = resolver.resolve(
        AuthenticatedPrincipal("gz2002", "member-endpoint", "team-a"),
        component_ref(),
        operation="full_text",
    )

    assert result["availability_state"] == "permission_required"
    assert result["available_read_operations"] == []
    assert registry.calls == ["full_text"]
    assert broker.read_calls == []
