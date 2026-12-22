from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import sqlite3

import pytest

from helpers import start_broker, stop_server
from test_central_artifact_registry_v2 import (
    acknowledge_publish_grant,
    publish_payload,
    submit_inline,
)
from test_design_canonical_llm import _process, _proposal

from shared_context.central.artifact_registry import (
    AuthenticatedArtifactPrincipal,
    CentralArtifactConflict,
    CentralArtifactRegistry,
    command_payload_hash,
)
from shared_context.central.design_member_resolver import CentralDesignMemberResolver
from shared_context.contracts.design_member import safe_design_member_binding_display
from shared_context.contracts.models import Identity
from shared_context.contracts.utils import sha256_text
from helpers import call_mcp_tool
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.generated_assets import proposal_payload_hash
from shared_context.plugin.artifact_registry import artifact_route_view_id


MEMBER_DIGEST = sha256_text("artifact")


def _page_metadata(
    content: str,
    *,
    start_line: int,
    end_line: int,
    total_lines: int,
    at_source_end: bool,
) -> dict:
    return {
        "truncated": not at_source_end,
        "source_complete": True,
        "content_complete": start_line == 1 and at_source_end,
        "at_source_end": at_source_end,
        "total_lines": total_lines,
        "next_start_line": 0 if at_source_end else end_line + 1,
        "returned_bytes": len(content.encode("utf-8")),
        "source_total_bytes": len(content.encode("utf-8")),
    }


def _full_text_metadata(content: str) -> dict:
    total_lines = len(content.splitlines())
    return {
        **_page_metadata(
            content,
            start_line=1,
            end_line=total_lines,
            total_lines=total_lines,
            at_source_end=True,
        ),
        "start_line": 1,
        "end_line": total_lines,
        "continuation_required": False,
        "must_not_infer_source_end": False,
    }


def _gz_proposal(scope_ref: str, acl_version: int, lifecycle_epoch: int, **kwargs) -> dict:
    value = _proposal(**kwargs)

    def replace(item):
        if isinstance(item, dict):
            return {key: replace(member) for key, member in item.items()}
        if isinstance(item, list):
            return [replace(member) for member in item]
        if isinstance(item, str):
            return item.replace("owner:u1", "owner:gz1001").replace(
                "user:u1", "user:gz1001"
            ).replace("u1", "gz1001")
        return item

    result = replace(value)
    result["governed_scope_ref"] = scope_ref
    result["expected_acl_version"] = acl_version
    result["observed_scope_lifecycle_epoch"] = lifecycle_epoch
    manifest = result["route_payload"]["manifest"]
    design_object = result["route_payload"]["design_object"]
    for scoped in (manifest, design_object):
        scoped["governed_scope_ref"] = scope_ref
        scoped["scope_acl_version"] = acl_version
        scoped["scope_lifecycle_epoch"] = lifecycle_epoch
    member = manifest["artifact_members"][0]
    member["governed_scope_ref"] = scope_ref
    member["artifact_ref"]["artifact_view_id"] = artifact_route_view_id(
        "lart_workflow",
        "design_thinking",
        scope_ref,
    )
    result["proposal_payload_hash"] = ""
    result["proposal_payload_hash"] = proposal_payload_hash(result)
    return result


def _design_member_manifest(scope_ref: str) -> dict:
    return {
        "description": "Damage pipeline implementation detail.",
        "artifact_role": "design_artifact_member",
        "binding_display": "docs/combat/damage-pipeline.md",
        "repo_fingerprint": "repo:test",
        "governed_scope_type": "owner_private_professional",
        "governed_scope_id": "gz1001",
        "governed_scope_ref": scope_ref,
        "scope_acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "design_domain": "technology",
        "object_kind": "module",
        "object_level": "child_detail",
        "design_object_key": "team-workflow.damage-pipeline",
        "parent_object_key": "team-workflow",
        "canonical_name": "Damage Pipeline Detail",
        "summary": "Exact damage pipeline design.",
        "module_terms": ["damage-pipeline-unique", "damage settlement"],
        "document_role": "subsystem_spec",
        "lifecycle_state": "current",
        "full_version_digest": MEMBER_DIGEST,
        "does_not_include_raw_text": True,
    }


def _canonical_decision(_payload: dict) -> dict:
    return {
        "decision": "new",
        "target_candidate_id": "",
        "merged_content": "",
        "normalized": {"summary": "Canonical parent workflow"},
        "search_projection": {
            "subject": "Team workflow",
            "summary": "Canonical parent workflow",
            "evolution_excerpt": "Introduced workflow.",
            "module_terms": ["parent-only-term"],
            "tags": ["workflow"],
            "intents": ["current_solution"],
            "question_types": ["module_change_reason"],
        },
        "stale_base_action": "conflict",
        "reason": "New canonical Design Note.",
    }


def _seed_member_and_parent(server, monkeypatch: pytest.MonkeyPatch):
    governance = server.governance_control_plane
    client = HttpTeamBrokerClient(
        f"http://127.0.0.1:{server.server_port}",
        token="broker-token",
    )
    registered = client.register_owner_endpoint(
        "e1",
        "gz1001",
        "team",
        url="http://127.0.0.1:9",
        token="endpoint-secret",
    )
    assert registered["status"] == "ok", registered
    principal = governance.endpoint_credentials.principal_for_registered_endpoint(
        "e1"
    )
    artifact_principal = governance.artifact_principal(principal)
    owner_scope = governance.scope_directory.resolve_owner_private_scope(
        principal
    )
    scope_ref = owner_scope.scope_ref
    payload = publish_payload(
        user="gz1001",
        endpoint="e1",
        local_id="lart_workflow",
        local_binding_id="bind-a",
        digest=MEMBER_DIGEST,
        visibility="private",
        scope="",
        route_scope="design_thinking",
        view_scope_ref=scope_ref,
        key="damage-pipeline-member",
        title="Damage Pipeline Detail",
        read_operations=("summary", "search", "line_range", "full_text"),
    )
    payload["manifest"].update(_design_member_manifest(scope_ref))
    artifact_receipt = submit_inline(
        governance.artifact_registry,
        "publish-design-member",
        payload,
        artifact_principal,
    )
    acknowledge_publish_grant(
        governance.artifact_registry,
        artifact_principal,
        canonical_view_id=artifact_receipt["canonical_view_id"],
    )

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        _canonical_decision,
    )
    parent_receipt = _process(
        governance.proposal_engine,
        principal,
        _gz_proposal(
            scope_ref,
            owner_scope.acl_version,
            owner_scope.lifecycle_epoch,
            proposal_id="design-member-parent",
            content="# Parent\n\nCanonical parent body.\n",
            local_revision=1,
        ),
    )
    canonical_id = str(parent_receipt["canonical_resource_id"])
    member_search = client.search_resources(
        Identity("gz1001", "e1", "team"),
        query="damage pipeline unique",
        scope="private",
        limit=5,
        rerank="off",
    )
    assert canonical_id not in {
        str(item.get("resource_id", ""))
        for item in member_search["resources"]
    }
    search = client.search_resources(
        Identity("gz1001", "e1", "team"),
        query="Team workflow",
        scope="private",
        limit=5,
        rerank="off",
    )
    selected = next(
        item for item in search["resources"] if item["resource_id"] == canonical_id
    )
    return (
        governance,
        client,
        principal,
        artifact_principal,
        artifact_receipt,
        selected,
        scope_ref,
    )


def test_design_member_http_search_progressive_read_and_fail_closed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    server = start_broker(tmp_path / "central-team")
    try:
        (
            governance,
            client,
            _principal,
            _artifact_principal,
            artifact_receipt,
            selected,
            scope_ref,
        ) = _seed_member_and_parent(server, monkeypatch)
        members = selected["design_artifact_members"]
        assert selected["design_artifact_member_count"] == 1
        assert selected["design_artifact_members_truncated"] is False
        assert members == [
            {
                "canonical_resource_id": artifact_receipt[
                    "canonical_resource_id"
                ],
                "canonical_view_id": artifact_receipt[
                    "canonical_view_id"
                ],
                "full_version_digest": MEMBER_DIGEST,
                "governed_scope_ref": scope_ref,
                "title": "Damage Pipeline Detail",
                "document_role": "subsystem_spec",
                "binding_display": "docs/combat/damage-pipeline.md",
                "module_terms": [
                    "damage-pipeline-unique",
                    "damage settlement",
                ],
            }
        ]
        selector = dict(selected["exact_selector"])
        cview = str(members[0]["canonical_view_id"])

        availability = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": selector,
                "member_canonical_view_id": cview,
                "operation": "availability",
            }
        )
        assert availability["status"] == "ok", availability
        assert availability["parent_exact_selector"] == selector
        assert availability["member"] == members[0]
        assert availability["artifact_exact_selector"] == {
            "selector_version": "exact_resource_selector.v1",
            "plane": "artifact",
            "resource_id": cview,
            "canonical_resource_id": artifact_receipt[
                "canonical_resource_id"
            ],
            "canonical_view_id": cview,
            "canonical_record_revision": artifact_receipt[
                "accepted_canonical_record_revision"
            ],
            "canonical_view_revision": artifact_receipt[
                "accepted_canonical_view_revision"
            ],
            "content_digest": MEMBER_DIGEST,
            "scope_ref": scope_ref,
        }
        assert availability["result"]["availability_state"] == "available"
        assert availability["result"]["content_loaded"] is False
        assert "content" not in availability["result"]
        assert availability["parent_body_read"] is False

        def fake_owner_read(_binding, _requester, *, operation: str, **_kwargs):
            content = "# Damage Pipeline\n\nMEMBER_BODY_ONLY_TOKEN"
            return {
                "status": "readable_now",
                "resource_id": _binding["canonical_view_id"],
                "content_hash": MEMBER_DIGEST,
                "operation": operation,
                "loaded_mode": operation,
                "content": content,
                "source_boundary": "owner_side_read_through",
                **_full_text_metadata(content),
            }

        monkeypatch.setattr(
            governance.broker,
            "read_authorized_artifact_binding",
            fake_owner_read,
        )
        read = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": selector,
                "member_canonical_view_id": cview,
                "operation": "full_text",
            }
        )
        assert read["status"] == "ok", read
        assert read["result"]["status"] == "readable_now"
        assert read["result"]["resource_id"] == cview
        assert "MEMBER_BODY_ONLY_TOKEN" in read["result"]["content"]

        stale_selector = deepcopy(selector)
        stale_selector["content_digest"] = sha256_text("stale-parent")
        stale = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": stale_selector,
                "member_canonical_view_id": cview,
                "operation": "availability",
            }
        )
        assert stale["status"] == "stale"
        assert stale["result"]["content_loaded"] is False
        assert "content" not in stale["result"]

        governance.broker.set_owner_endpoint_status("e1", "offline")
        offline = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": selector,
                "member_canonical_view_id": cview,
                "operation": "availability",
            }
        )
        assert offline["result"]["availability_state"] == "owner_offline"
        assert "content" not in offline["result"]
        governance.broker.set_owner_endpoint_status("e1", "online")

        with sqlite3.connect(governance.artifact_registry.db_path) as db:
            db.execute(
                "UPDATE artifact_read_grants SET state='withdrawn' "
                "WHERE canonical_view_id=?",
                (cview,),
            )
            db.commit()
        withdrawn = client.resolve_design_artifact_member(
            {
                "parent_exact_selector": selector,
                "member_canonical_view_id": cview,
                "operation": "full_text",
            }
        )
        assert withdrawn["result"]["availability_state"] == (
            "permission_required"
        )
        assert "content" not in withdrawn["result"]
    finally:
        stop_server(server)


class _EchoTeam:
    def __init__(self, result: dict) -> None:
        self.result = result

    def resolve_design_artifact_member(self, _request: dict) -> dict:
        return deepcopy(self.result)


def test_design_member_sidecar_and_mcp_strict_echo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    parent = {
        "selector_version": "exact_resource_selector.v1",
        "plane": "generated",
        "resource_id": "canonical_parent",
        "canonical_resource_id": "canonical_parent",
        "canonical_revision": 1,
        "content_digest": sha256_text("parent"),
        "scope_ref": "",
        "grant_id": "",
    }
    cview = "cview_member"
    member = {
        "canonical_resource_id": "cart_member",
        "canonical_view_id": cview,
        "full_version_digest": MEMBER_DIGEST,
        "governed_scope_ref": "owner:u1",
        "title": "Damage Pipeline Detail",
        "document_role": "subsystem_spec",
        "binding_display": "docs/combat/damage-pipeline.md",
        "module_terms": ["damage-pipeline-unique"],
    }
    artifact_selector = {
        "selector_version": "exact_resource_selector.v1",
        "plane": "artifact",
        "resource_id": cview,
        "canonical_resource_id": "cart_member",
        "canonical_view_id": cview,
        "canonical_record_revision": 1,
        "canonical_view_revision": 1,
        "content_digest": MEMBER_DIGEST,
        "scope_ref": "owner:u1",
    }
    response = {
        "status": "ok",
        "parent_exact_selector": parent,
        "member": member,
        "artifact_exact_selector": artifact_selector,
        "operation": "full_text",
        "result": {
            "status": "readable_now",
            "availability_state": "available",
            "resource_id": cview,
            "operation": "full_text",
            "content_hash": MEMBER_DIGEST,
            "content": "MEMBER_BODY_ONLY_TOKEN",
            "loaded_mode": "full_text",
            "source_boundary": "owner_side_read_through",
            "content_loaded": True,
            **_full_text_metadata("MEMBER_BODY_ONLY_TOKEN"),
        },
        "parent_body_read": False,
    }
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team")
    sidecar.team = _EchoTeam(response)
    accepted = sidecar.resolve_design_artifact_member(
        parent,
        cview,
        operation="full_text",
    )
    assert accepted["result"]["content"] == "MEMBER_BODY_ONLY_TOKEN"

    bad = deepcopy(response)
    bad["artifact_exact_selector"]["content_digest"] = sha256_text(
        "wrong-member"
    )
    sidecar.team = _EchoTeam(bad)
    rejected = sidecar.resolve_design_artifact_member(
        parent,
        cview,
        operation="full_text",
    )
    assert rejected["status"] == "stale"
    assert rejected["reason"] == "design_member_exact_echo_mismatch"
    assert "content" not in rejected["result"]

    leaky = {
        "status": "needs_permission",
        "reason": "permission withdrawn",
        "parent_exact_selector": parent,
        "member_canonical_view_id": cview,
        "operation": "availability",
        "result": {
            "status": "needs_permission",
            "availability_state": "permission_required",
            "reason": "permission withdrawn",
            "resource_id": cview,
            "operation": "availability",
            "content_loaded": False,
            "matches": [
                {"line_number": 1, "text": "DENIED_MEMBER_BODY_TOKEN"}
            ],
        },
        "parent_body_read": False,
    }
    sidecar.team = _EchoTeam(leaky)
    denied = sidecar.resolve_design_artifact_member(
        parent,
        cview,
        operation="availability",
    )
    assert denied["status"] == "stale"
    assert set(denied) == {
        "status",
        "reason",
        "parent_exact_selector",
        "member_canonical_view_id",
        "operation",
        "result",
        "parent_body_read",
    }
    assert set(denied["result"]) == {
        "status",
        "availability_state",
        "reason",
        "resource_id",
        "operation",
        "content_loaded",
    }
    assert "DENIED_MEMBER_BODY_TOKEN" not in str(denied)

    unsafe_display = deepcopy(response)
    unsafe_display["member"]["binding_display"] = "../secret.md"
    sidecar.team = _EchoTeam(unsafe_display)
    unsafe = sidecar.resolve_design_artifact_member(
        parent,
        cview,
        operation="full_text",
    )
    assert unsafe["status"] == "stale"
    assert "secret.md" not in str(unsafe)

    sidecar.team = _EchoTeam(response)
    monkeypatch.setattr("shared_context.mcp.server.sidecar", lambda: sidecar)
    result = call_mcp_tool(
        "read_context",
        {
            "selector": parent,
            "member_canonical_view_id": cview,
            "operation": "member",
        },
    )
    assert result["result"]["content"] == (
        "MEMBER_BODY_ONLY_TOKEN"
    )


@pytest.mark.parametrize(
    "display",
    [
        "../secret.md",
        "docs/../secret.md",
        "docs/./secret.md",
        "docs//secret.md",
        "https://example.invalid/secret.md",
        "file:C:/secret.md",
        "docs/%2e%2e/secret.md",
        "docs%2f..%2fsecret.md",
        "docs/%252e%252e/secret.md",
        "//server/share/secret.md",
        r"\\server\share\secret.md",
    ],
)
def test_design_member_binding_display_rejects_ambiguous_paths(
    display: str,
) -> None:
    assert safe_design_member_binding_display(display) == ""


def test_design_artifact_ingress_rejects_unsafe_member_display_before_command(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    payload = publish_payload(
        user="gz1001",
        endpoint="e1",
        visibility="private",
        scope="",
        route_scope="design_thinking",
        view_scope_ref="owner:gz1001",
    )
    payload["manifest"].update(_design_member_manifest("owner:gz1001"))
    payload["manifest"]["binding_display"] = "docs/%252e%252e/secret.md"
    actor = AuthenticatedArtifactPrincipal("gz1001", "e1")
    with pytest.raises(
        CentralArtifactConflict,
        match="design_artifact_unsafe_binding_display_forbidden",
    ):
        registry.submit_command(
            "unsafe-design-display",
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            actor,
        )


@pytest.mark.parametrize(
    ("operation", "request_args", "raw"),
    [
        (
            "summary",
            {},
            {
                "status": "readable_now",
                "resource_id": "cview_member",
                "operation": "summary",
                "loaded_mode": "summary",
                "content": "summary",
                "content_hash": MEMBER_DIGEST,
                "source_boundary": "owner_side_read_through",
            },
        ),
        (
            "full_text",
            {"start_line": 2, "line_count": 2},
            {
                "status": "readable_now",
                "resource_id": "cview_member",
                "operation": "full_text",
                "loaded_mode": "full_text",
                "content": "body",
                "content_hash": MEMBER_DIGEST,
                "source_boundary": "owner_side_read_through",
                **_page_metadata(
                    "body",
                    start_line=2,
                    end_line=2,
                    total_lines=4,
                    at_source_end=False,
                ),
                "start_line": 2,
                "end_line": 2,
                "continuation_required": True,
                "must_not_infer_source_end": True,
            },
        ),
        (
            "search",
            {"query": "workflow", "max_results": 3},
            {
                "status": "readable_now",
                "resource_id": "cview_member",
                "operation": "search",
                "loaded_mode": "search",
                "query": "workflow",
                "matches": [{"line_number": 2, "text": "workflow"}],
                "match_count": 1,
                "content": "2: workflow",
                "content_hash": MEMBER_DIGEST,
                "source_boundary": "owner_side_read_through",
                **_page_metadata(
                    "2: workflow",
                    start_line=1,
                    end_line=2,
                    total_lines=2,
                    at_source_end=True,
                ),
                "total_match_count": 1,
                "search_complete": True,
                "must_not_infer_no_more_matches": False,
            },
        ),
        (
            "line_range",
            {"start_line": 2, "line_count": 4},
            {
                "status": "readable_now",
                "resource_id": "cview_member",
                "operation": "line_range",
                "loaded_mode": "line_range",
                "start_line": 2,
                "end_line": 3,
                "line_count": 2,
                "lines": [
                    {"line_number": 2, "text": "two"},
                    {"line_number": 3, "text": "three"},
                ],
                "content": "2: two\n3: three",
                "content_hash": MEMBER_DIGEST,
                "source_boundary": "owner_side_read_through",
                **_page_metadata(
                    "2: two\n3: three",
                    start_line=2,
                    end_line=3,
                    total_lines=3,
                    at_source_end=True,
                ),
                "range_complete": True,
                "must_not_infer_source_end": False,
            },
        ),
    ],
)
def test_design_member_owner_read_response_is_operation_specific_and_closed(
    operation: str,
    request_args: dict,
    raw: dict,
) -> None:
    result = CentralDesignMemberResolver._closed_owner_read_result(
        raw,
        member_canonical_view_id="cview_member",
        operation=operation,
        content_digest=MEMBER_DIGEST,
        query=str(request_args.get("query", "")),
        start_line=int(request_args.get("start_line", 1)),
        line_count=int(request_args.get("line_count", 80)),
        max_results=int(request_args.get("max_results", 20)),
    )
    assert result is not None
    assert result["content_loaded"] is True
    if operation == "full_text":
        def with_range_flag(flag):
            return CentralDesignMemberResolver._closed_owner_read_result(
                {**raw, "range_complete": flag},
                member_canonical_view_id="cview_member", operation=operation,
                content_digest=MEMBER_DIGEST, query="", max_results=20, **request_args,
            )
        assert with_range_flag(False) == result
        assert with_range_flag("unexpected") is None

    wrong_echo = deepcopy(raw)
    wrong_echo["resource_id"] = "cview_other"
    assert (
        CentralDesignMemberResolver._closed_owner_read_result(
            wrong_echo,
            member_canonical_view_id="cview_member",
            operation=operation,
            content_digest=MEMBER_DIGEST,
            query=str(request_args.get("query", "")),
            start_line=int(request_args.get("start_line", 1)),
            line_count=int(request_args.get("line_count", 80)),
            max_results=int(request_args.get("max_results", 20)),
        )
        is None
    )


def test_design_member_denied_owner_response_cannot_carry_body_fields() -> None:
    denied = {
        "status": "needs_permission",
        "resource_id": "cview_member",
        "operation": "search",
        "reason": "permission withdrawn",
        "matches": [{"line_number": 1, "text": "SECRET"}],
    }
    assert (
        CentralDesignMemberResolver._closed_owner_read_result(
            denied,
            member_canonical_view_id="cview_member",
            operation="search",
            content_digest=MEMBER_DIGEST,
            query="secret",
            start_line=1,
            line_count=80,
            max_results=20,
        )
        is None
    )


def test_design_member_denied_owner_reason_is_normalized_not_forwarded() -> None:
    denied = {
        "status": "needs_permission",
        "resource_id": "cview_member",
        "operation": "full_text",
        "reason": "DENIED_MEMBER_BODY_TOKEN",
    }
    result = CentralDesignMemberResolver._closed_owner_read_result(
        denied,
        member_canonical_view_id="cview_member",
        operation="full_text",
        content_digest=MEMBER_DIGEST,
        query="",
        start_line=1,
        line_count=80,
        max_results=20,
    )
    assert result == {
        "status": "needs_permission",
        "reason": "design_member_owner_read_not_authorized",
    }
    assert "DENIED_MEMBER_BODY_TOKEN" not in str(result)


def test_design_member_owner_success_is_bounded_before_forwarding() -> None:
    oversized = {
        "status": "readable_now",
        "resource_id": "cview_member",
        "operation": "full_text",
        "content_hash": MEMBER_DIGEST,
        "content": "x" * 262_145,
        "loaded_mode": "full_text",
        "source_boundary": "owner_side_read_through",
    }
    assert (
        CentralDesignMemberResolver._closed_owner_read_result(
            oversized,
            member_canonical_view_id="cview_member",
            operation="full_text",
            content_digest=MEMBER_DIGEST,
            query="",
            start_line=1,
            line_count=80,
            max_results=20,
        )
        is None
    )
