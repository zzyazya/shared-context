from __future__ import annotations

from copy import deepcopy
from dataclasses import replace
from types import SimpleNamespace
from uuid import uuid4

import pytest

from helpers import call_mcp_tool, start_broker, stop_server
import shared_context.mcp.server as mcp_server
from shared_context.contracts.design_subject_resolution import (
    build_design_subject_frontier_candidate,
    design_subject_unavailable_response,
)
from shared_context.contracts.models import (
    AccessPolicy, ContentIndex, ContentStrategy, Identity, ResourceManifest, ResourceSource,
)
from shared_context.plugin.assist_runtime.application.consumption_kernel import ConsumptionKernel
from shared_context.plugin.assist_runtime.application.assist_orchestrator import (
    AssistOrchestrator, _workspace_path_fingerprint,
)
from shared_context.plugin.assist_runtime.application.agent_delivery import project_consumption_envelope
from shared_context.plugin.assist_runtime.domain.consumption_envelope import ConsumptionEnvelope, EvidenceClaimsPayload
from shared_context.plugin.sidecar import LocalSidecar, design_identity_projection_for_exact_read
from test_assist_route_consumption_contracts import _design_binding, make_claim
from test_design_member_disclosure import _seed_member_and_parent, _full_text_metadata, MEMBER_DIGEST


def test_historical_assist_note_exposes_and_reads_its_pinned_document(tmp_path, monkeypatch):
    server = start_broker(tmp_path / "team")
    server.maintenance_stop_event.set()
    try:
        governance, client, principal, _, _, selected, _ = _seed_member_and_parent(server, monkeypatch)
        identity = Identity(principal.user_id, principal.endpoint_id, principal.team_id)
        sidecar = LocalSidecar(tmp_path / "home", tmp_path / "local-team")
        sidecar.team = client
        monkeypatch.setattr(sidecar.state, "get_identity", lambda: identity)
        consumer = tmp_path / "consumer"
        consumer.mkdir()
        sidecar.state.enable_workspace(consumer, workspace_id="consumer")
        monkeypatch.setattr(mcp_server, "sidecar", lambda: sidecar)
        member_id = selected["design_artifact_members"][0]["canonical_view_id"]
        body = "# Damage Pipeline\n\nPINNED_MEMBER_BODY"
        owner_calls = []

        def read_owner(_binding, _requester, *, operation, **_kwargs):
            owner_calls.append(operation)
            return {
                "status": "readable_now", "resource_id": member_id,
                "operation": operation, "content": body, "content_hash": MEMBER_DIGEST,
                "loaded_mode": operation, "source_boundary": "owner_side_read_through",
                "does_not_expose_path": True, **_full_text_metadata(body),
            }

        monkeypatch.setattr(governance.broker, "read_authorized_artifact_binding", read_owner)
        request_id = str(uuid4())
        binding = replace(
            _design_binding(1), resource_id=selected["resource_id"],
            resource_kind="design_evolution", exact_selector=selected["exact_selector"],
            usage_role="historical", subject_coverage=(),
        )
        claim = make_claim(
            selector=binding.exact_selector, fragment_locator=binding.fragment_locator,
            claim="Historical parent workflow.", role="historical",
            boundaries=("Historical source, not a current requirement.",), must_not_claim=(),
        )
        envelope = ConsumptionEnvelope(
            envelope_id="historical_parent", profile_id="design_decision.v1",
            payload_type="evidence_claims", evidence_binding_ids=(binding.binding_id,),
            capability="explain", output_target="Read original documents",
            authority_domain="design_decision", freshness="historical", confidence="high",
            applies_to=("parent",), action_delta="Read the historical parent.",
            must_not_claim=("Historical source is not a current requirement.",),
            conflict_keys=(), invalidation_keys=("selector_stale",),
            payload=EvidenceClaimsPayload(claims=(claim,), action_guidance=()),
        )
        sources = AssistOrchestrator._source_reads(
            envelope, (binding,), request_id=request_id, workspace_path=str(consumer)
        )
        delivered = project_consumption_envelope(envelope, source_reads=sources)
        read_arguments = delivered["payload"]["claims"][0]["source_read"]["arguments"]
        snapshot = SimpleNamespace(
            task_id="test_task", task_generation=1, status="active",
            workspace_path_fingerprint=_workspace_path_fingerprint(str(consumer)),
            context_lease=SimpleNamespace(bindings=(binding,)),
        )
        receipt = SimpleNamespace(
            aggregate_snapshot=snapshot,
            summary=SimpleNamespace(result_payload={
                "schema": "assist_checkpoint_result.v5", "consumption_envelopes": [delivered],
            }),
        )
        monkeypatch.setattr(sidecar.assist_orchestrator, "store", SimpleNamespace(
            get_idempotency_receipt=lambda value: receipt if value == request_id else None,
            load_latest=lambda _task: snapshot,
        ))
        note = call_mcp_tool("read_context", read_arguments)
        assert note["status"] == "readable_now", note
        linked = note["linked_documents"]
        assert linked["status"] == "linked"
        document = linked["items"][0]
        assert document["relative_path"] == "docs/combat/damage-pipeline.md"
        assert document["source_read"]["arguments"]["assist_source"]["member_canonical_view_id"] == member_id
        assert document["source_read"]["tool"] == "read_context"
        original = call_mcp_tool("read_context", document["source_read"]["arguments"])
        assert original["status"] == "readable_now", original
        assert original["content"] == body
        assert original["source_freshness"] == "historical"
        assert "Historical source is not a current requirement." in original["must_not_claim"]
        assert owner_calls == ["full_text"]
        forged = deepcopy(document["source_read"]["arguments"])
        forged["assist_source"]["member_canonical_view_id"] = "cview_not_attached"
        denied = call_mcp_tool("read_context", forged)
        assert denied["status"] in {"needs_permission", "stale"}, denied
        assert owner_calls == ["full_text"]
    finally:
        stop_server(server)


@pytest.mark.parametrize("truncated,total,status", [(False, 0, "none_recorded"), (True, 3, "partial")])
def test_empty_design_links_are_not_read_errors(truncated, total, status):
    resource = ResourceManifest(
        resource_id="note", resource_type="design_evolution", title="Note", owner_user_id="gz1001",
        space="personal", visibility="private", content_strategy=ContentStrategy(mode="owner_read_through"),
        access=AccessPolicy(), content_index=ContentIndex(summary="Note"),
        source=ResourceSource(source_type="generated_route_asset", metadata={
            "artifact_members": [], "artifact_member_count": total, "artifact_members_truncated": truncated,
        }),
    )
    linked = LocalSidecar._design_linked_documents(resource, {"plane": "generated"})
    assert linked["status"] == status
    assert linked["items"] == []
    assert linked["truncated"] is truncated
    assert ("未登记独立文档" in linked["message"]) is (not truncated)


def test_named_frontier_and_exact_read_use_identical_unicode_aliases():
    selector = {
        "selector_version": "exact_resource_selector.v1", "plane": "generated",
        "resource_id": "canonical_note", "canonical_resource_id": "canonical_note",
        "canonical_revision": 1, "content_digest": "sha256:" + "a" * 64,
        "scope_ref": "scope_source", "grant_id": "grant_source",
    }
    resource = ResourceManifest(
        resource_id="canonical_note", resource_type="design_evolution", title="Source", owner_user_id="gz1001",
        space="personal", visibility="private", content_strategy=ContentStrategy(mode="owner_read_through"),
        access=AccessPolicy(), content_index=ContentIndex(summary="Source"),
        source=ResourceSource(source_type="generated_route_asset", last_known_hash=selector["content_digest"], metadata={
            "identity_kind": "canonical_generated_asset", "canonical_resource_id": "canonical_note",
            "exact_canonical_revision": 1, "exact_canonical_content_hash": selector["content_digest"],
            "governed_scope_ref": "scope_source", "grant_id": "grant_source",
            "design_object_key": "source-design", "canonical_name": "Source Design",
            "object_aliases": ["房间／场景沙子模块", "  Source   Design  "],
        }),
    )
    expected = build_design_subject_frontier_candidate(
        resource_id=resource.resource_id, resource_kind=resource.resource_type,
        exact_selector=selector, governed_scope_ref="scope_source",
        canonical_object_key="source-design", canonical_name="Source Design",
        governed_aliases=resource.source.metadata["object_aliases"],
        snapshot_fence_digest="sha256:" + "b" * 64,
    )["identity_projection"]
    assert design_identity_projection_for_exact_read(resource, selector) == expected


@pytest.mark.parametrize("explanation,checkpoint,expected", [(True, "replan", True), (False, "replan", False), (True, "verify", False)])
def test_only_explanation_reuses_prior_design_scope_hints(explanation, checkpoint, expected):
    selector = {"resource_id": "note", "scope_ref": "scope_source"}
    binding = SimpleNamespace(
        route_scope="design_thinking", state="invalid", exact_selector=selector,
        subject_coverage=[SimpleNamespace(canonical_name="Source Design", identity_value="Source Design")],
    )
    declaration = SimpleNamespace(
        checkpoint_type=checkpoint,
        consumption_request=SimpleNamespace(
            is_explanation_only=explanation,
            required_subjects=[SimpleNamespace(authority_domain="design_decision", identity_value="Source Design")],
        ),
    )
    actual = ConsumptionKernel._design_reference_selectors(
        declaration, SimpleNamespace(context_lease=SimpleNamespace(bindings=[binding]))
    )
    assert actual == ((selector,) if expected else ())


@pytest.mark.parametrize("denied", [False, True])
def test_named_followup_rechecks_source_scope_without_registering_workspace(tmp_path, monkeypatch, denied):
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001")
    consumer = tmp_path / "consumer"
    consumer.mkdir()
    sidecar.state.enable_workspace(consumer, workspace_id="consumer")
    selector = {"resource_id": "note", "scope_ref": "scope_source"}
    resource = SimpleNamespace(
        resource_type="design_evolution",
        source=SimpleNamespace(metadata={"canonical_name": "Source Design", "object_aliases": []}),
    )
    monkeypatch.setattr(sidecar, "_resolve_selected_resource", lambda *_args, **_kwargs: (
        (None, {"status": "needs_permission"}, selector) if denied else (resource, None, selector)
    ))
    monkeypatch.setattr(sidecar.scope_directory, "get_governed_scope", lambda _scope: SimpleNamespace(
        scope_type="project", lifecycle_status="active", subject_id="source-project",
        identity_fact_refs=["project:source-project", "workspace:source-workspace"],
    ))
    observed = []

    def resolve(_identity, workspace, *, subjects):
        observed.append(workspace.workspace_id)
        return design_subject_unavailable_response(subjects, reason="fixture", retryable=False)

    monkeypatch.setattr(sidecar.team, "resolve_design_subjects", resolve)
    sidecar.resolve_design_subjects_for_assist(
        subjects=("Source Design",), workspace_path=str(consumer), reference_selectors=(selector,)
    )
    assert observed == ([] if denied else ["source-workspace"])
    assert sidecar.state.find_workspace(workspace_id="source-workspace") is None
