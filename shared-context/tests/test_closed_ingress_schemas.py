from __future__ import annotations

from copy import deepcopy
import json
from pathlib import Path
import threading
from urllib.request import Request, urlopen

import pytest

from shared_context.central.artifact_registry import (
    AuthenticatedArtifactPrincipal,
    CentralArtifactConflict,
    CentralArtifactRegistry,
    command_payload_hash,
)
from shared_context.central.broker import TeamBroker
from shared_context.central.http_server import make_broker_server
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetValidationError,
    GeneratedProposalEngine,
    GeneratedRouteDecision,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.serde import manifest_from_dict
from shared_context.contracts.utils import sha256_text
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceSource,
)
from shared_context.plugin.artifact_registry import artifact_route_view_id
from shared_context.central.design_strategy import (
    DesignGeneratedRouteStrategy,
)
from shared_context.plugin.generated_assets import proposal_payload_hash
from shared_context.plugin.sidecar import LocalSidecar


def post_json(
    url: str,
    payload: dict,
    *,
    bearer: str,
    endpoint_id: str = "",
    endpoint_secret: str = "",
) -> dict:
    headers = {
        "Authorization": f"Bearer {bearer}",
        "Content-Type": "application/json",
    }
    if endpoint_id:
        headers["X-Shared-Context-Endpoint"] = endpoint_id
        headers["X-Shared-Context-Endpoint-Token"] = endpoint_secret
    request = Request(
        url,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urlopen(request, timeout=10) as response:
        return json.loads(response.read().decode("utf-8"))


def design_proposal(
    owner_user_id: str = "u1",
    origin_endpoint_id: str = "e1",
) -> dict:
    content = "# Team workflow\n\nA governed design evolution.\n"
    content_hash = sha256_text(content)
    scope_ref = f"owner:{owner_user_id}"
    local_artifact_id = "lart_workflow"
    artifact_view_id = "aview_" + sha256_text(
        f"{local_artifact_id}:design_thinking:{scope_ref}"
    ).removeprefix("sha256:")[:32]
    evidence_hash = sha256_text("bound-evidence")
    design_object = {
        "design_domain": "technology",
        "object_kind": "architecture",
        "object_level": "framework",
        "standalone_value": "high",
        "parent_object_key": "",
        "design_object_key": "team-workflow",
        "canonical_name": "Team workflow",
        "governed_scope_type": "owner_private_professional",
        "governed_scope_id": owner_user_id,
        "governed_scope_ref": scope_ref,
        "scope_acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "binding_evidence_hashes": [evidence_hash],
    }
    manifest = {
        "manifest_kind": "generated_route_asset",
        "identity_kind": "local_generated_asset",
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "resource_ref": "local-design-a",
        "owner_user_id": owner_user_id,
        "title": "Team workflow",
        "description": "A durable workflow design.",
        "summary": "A durable workflow design.",
        "tags": ["workflow"],
        "intents": ["current_solution"],
        "governed_scope_type": design_object["governed_scope_type"],
        "governed_scope_id": design_object["governed_scope_id"],
        "governed_scope_ref": scope_ref,
        "scope_acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "design_domain": "technology",
        "object_kind": "architecture",
        "object_level": "framework",
        "standalone_value": "high",
        "parent_object_key": "",
        "design_object_key": "team-workflow",
        "canonical_name": "Team workflow",
        "object_aliases": [],
        "binding_evidence_hashes": [evidence_hash],
        "source_workspace_ids": [],
        "source_refs": [],
        "source_episode_refs": [],
        "artifact_refs": ["docs/workflow.md"],
        "artifact_members": [
            {
                "artifact_ref": {
                    "identity_kind": "local_artifact",
                    "artifact_id": local_artifact_id,
                    "artifact_view_id": artifact_view_id,
                },
                "full_version_digest": sha256_text("artifact"),
                "governed_scope_ref": scope_ref,
                "binding_display": "docs/workflow.md",
                "title": "Workflow",
                "document_role": "primary",
                "module_terms": ["workflow"],
            }
        ],
        "module_terms": ["workflow"],
        "evolution_excerpt": "Introduced the governed workflow.",
        "revision_ref": {
            "local_revision": 1,
            "local_content_hash": content_hash,
        },
        "allowed_load_modes": ["summary", "search", "line_range", "full_text"],
        "discover_principals": [f"user:{owner_user_id}"],
        "read_principals": [f"user:{owner_user_id}"],
    }
    proposal = {
        "proposal_id": "design-proposal-a",
        "proposal_payload_hash": "",
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "owner_user_id": owner_user_id,
        "origin_endpoint_id": origin_endpoint_id,
        "local_resource_id": "local-design-a",
        "local_revision": 1,
        "local_content_hash": content_hash,
        "canonical_resource_id": "",
        "base_canonical_revision": 0,
        "base_canonical_content_hash": "",
        "governed_scope_ref": scope_ref,
        "expected_acl_version": 1,
        "observed_scope_lifecycle_epoch": 1,
        "proposed_content_body": content,
        "route_payload": {
            "manifest": manifest,
            "change_kind": "create",
            "design_object": design_object,
        },
        "source_fingerprints": [],
        "governance_run_id": "run-a",
        "submitted_at": "2026-07-14T00:00:00+00:00",
    }
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)
    return proposal


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.__setitem__("raw_chat", "secret"),
        lambda value: value["route_payload"].__setitem__(
            "raw_chat", "secret"
        ),
        lambda value: value["route_payload"]["manifest"].__setitem__(
            "absolute_path", "C:/secret/design.md"
        ),
        lambda value: value["route_payload"]["manifest"][
            "artifact_members"
        ][0].__setitem__("reasoning", "hidden chain"),
    ],
)
def test_design_closed_schema_rejects_unknown_fields_before_pending(
    tmp_path: Path, mutate
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = CentralGeneratedAssetRepository(paths)
    engine = GeneratedProposalEngine(
        repository,
        {"design_thinking": DesignGeneratedRouteStrategy()},
    )
    proposal = deepcopy(design_proposal())
    mutate(proposal)
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)

    with pytest.raises(GeneratedAssetValidationError):
        engine.submit(AuthenticatedPrincipal("u1", "e1", "team"), proposal)

    pending = paths.team_root / "proposals" / "design_thinking" / "pending"
    assert not list(pending.glob("*.json")) if pending.exists() else True


def test_design_product_is_domain_not_a_governed_scope_type(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    engine = GeneratedProposalEngine(
        CentralGeneratedAssetRepository(paths),
        {"design_thinking": DesignGeneratedRouteStrategy()},
    )
    proposal = design_proposal()
    proposal["route_payload"]["design_object"][
        "governed_scope_type"
    ] = "product"
    proposal["route_payload"]["manifest"][
        "governed_scope_type"
    ] = "product"
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)

    with pytest.raises(
        GeneratedAssetValidationError,
        match="design_proposal_scope_type_invalid",
    ):
        engine.submit(
            AuthenticatedPrincipal("u1", "e1", "team"), proposal
        )


def artifact_payload() -> dict:
    route_scope = "project_context_assets"
    scope_ref = "workspace:w"
    local_id = "lart-a"
    return {
        "operation": "publish_manifest",
        "local_artifact_id": local_id,
        "local_binding_id": "bind-a",
        "local_record_revision": 1,
        "full_content_digest": sha256_text("artifact"),
        "bytes_hashed": 8,
        "file_size": 8,
        "canonical_resource_id": "",
        "base_canonical_record_revision": 0,
        "base_canonical_content_digest": "",
        "principal_user_id": "u1",
        "principal_endpoint_id": "e1",
        "visibility": "project",
        "scope_ref": scope_ref,
        "canonical_key": "workspace-file-a",
        "artifact_view_id": artifact_route_view_id(
            local_id, route_scope, scope_ref
        ),
        "artifact_view_revision": 1,
        "route_scope": route_scope,
        "view_scope_ref": scope_ref,
        "manifest": {
            "schema_version": "artifact_manifest.v1",
            "resource_type": "context_asset",
            "route_scope": route_scope,
            "title": "Project context",
            "description": "Safe summary",
            "content_index": {
                "summary": "Safe summary",
                "tags": [],
                "intents": [],
                "examples": [],
            },
        },
        "read_operations": ["summary"],
        "read_principals": ["u1"],
        "read_scopes": [scope_ref],
        "acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "does_not_include_raw_text": True,
    }


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value.__setitem__("raw_chat", "secret"),
        lambda value: value["manifest"].__setitem__(
            "absolute_path", "C:/secret/AGENTS.md"
        ),
        lambda value: value["manifest"]["content_index"].__setitem__(
            "reasoning", "hidden chain"
        ),
    ],
)
def test_artifact_closed_schema_rejects_unknown_fields_before_command_row(
    tmp_path: Path, mutate
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    principal = AuthenticatedArtifactPrincipal(
        "u1",
        "e1",
        frozenset({"workspace:w"}),
        scope_acl_versions={"workspace:w": 1},
        scope_lifecycle_epochs={"workspace:w": 1},
    )
    payload = deepcopy(artifact_payload())
    mutate(payload)

    with pytest.raises(CentralArtifactConflict):
        registry.submit_command(
            "closed-schema-command",
            command_payload_hash(payload),
            "publish_manifest",
            payload,
            principal,
        )
    with pytest.raises(CentralArtifactConflict, match="not_found"):
        registry.get_status("closed-schema-command", principal)


def test_fresh_design_canonical_is_searchable_and_exactly_readable(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = CentralGeneratedAssetRepository(paths)
    principal = AuthenticatedPrincipal("u1", "e1", "team")
    proposal = design_proposal()
    decision = GeneratedRouteDecision(
        route_decision_code="new",
        content=proposal["proposed_content_body"],
        manifest=dict(proposal["route_payload"]["manifest"]),
        search_projection={
            "subject": "Team workflow",
            "summary": "A durable workflow design.",
            "evolution_excerpt": "Introduced the governed workflow.",
            "module_terms": ["workflow"],
            "tags": ["workflow"],
            "intents": ["current_solution"],
            "question_types": ["current_solution"],
        },
    )

    receipt = repository.commit_revision(principal, proposal, decision)
    search = repository.search_resources(
        principal,
        query="workflow",
        route_scopes=("design_thinking",),
    )

    assert [item["resource_id"] for item in search["resources"]] == [
        receipt["canonical_resource_id"]
    ]
    result = search["resources"][0]
    metadata = result["source"]["metadata"]
    assert metadata["identity_kind"] == "canonical_generated_asset"
    assert metadata["exact_canonical_revision"] == receipt[
        "accepted_canonical_revision"
    ]
    assert metadata["exact_canonical_content_hash"] == receipt[
        "accepted_canonical_content_hash"
    ]
    visible = repository.get_visible_resource(
        principal,
        receipt["canonical_resource_id"],
    )
    assert visible is not None
    assert visible["resource_id"] == result["resource_id"]
    assert visible["source"]["metadata"] == metadata
    read = repository.read(
        principal,
        receipt["canonical_resource_id"],
        exact_revision=metadata["exact_canonical_revision"],
        operation="full_text",
    )
    assert read["content"] == proposal["proposed_content_body"]
    assert read["content_hash"] == metadata[
        "exact_canonical_content_hash"
    ]
    outsider = AuthenticatedPrincipal("u2", "e2", "team")
    assert repository.search_resources(
        outsider,
        query="workflow",
        route_scopes=("design_thinking",),
    )["resources"] == []


def test_generated_design_chinese_sentence_search_and_read_are_bounded(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = CentralGeneratedAssetRepository(paths)
    principal = AuthenticatedPrincipal("u1", "e1", "team")
    proposal = design_proposal()
    content = (
        "# 战斗系统\n\n"
        "## 当前摘要\n\n战斗系统采用事件驱动架构，因为要隔离状态写入。\n\n"
        "## 演进过程\n\n伤害结算模块改成流水线，因为要避免状态交叉写入。\n"
    )
    content_hash = sha256_text(content)
    proposal["proposed_content_body"] = content
    proposal["local_content_hash"] = content_hash
    proposal["route_payload"]["manifest"]["title"] = "战斗系统"
    proposal["route_payload"]["manifest"]["summary"] = (
        "战斗系统采用事件驱动架构，因为要隔离状态写入。"
    )
    proposal["route_payload"]["manifest"]["revision_ref"] = {
        "local_revision": 1,
        "local_content_hash": content_hash,
    }
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)
    receipt = repository.commit_revision(
        principal,
        proposal,
        GeneratedRouteDecision(
            route_decision_code="new",
            content=content,
            manifest=dict(proposal["route_payload"]["manifest"]),
            search_projection={
                "subject": "战斗系统",
                "summary": "战斗系统采用事件驱动架构，因为要隔离状态写入。",
                "evolution_excerpt": (
                    "伤害结算模块改成流水线，因为要避免状态交叉写入。"
                ),
                "module_terms": ["伤害结算"],
                "tags": ["战斗"],
                "intents": ["模块改动原因"],
                "question_types": ["module_change_reason"],
            },
        ),
    )

    searched = repository.search_resources(
        principal,
        query="当前战斗系统的伤害结算模块为什么改动",
        route_scopes=("design_thinking",),
    )

    assert searched["index_kind"] == "generated_route_search.v9"
    assert [item["resource_id"] for item in searched["resources"]] == [
        receipt["canonical_resource_id"]
    ]
    for soul_question in (
        "当前战斗系统方案是怎么样的",
        "当前战斗系统方案为什么这么设计",
        "当前战斗系统中伤害结算模块为什么改动",
    ):
        answer_candidates = repository.search_resources(
            principal,
            query=soul_question,
            route_scopes=("design_thinking",),
        )
        assert [
            item["resource_id"]
            for item in answer_candidates["resources"]
        ] == [receipt["canonical_resource_id"]]
    result = searched["resources"][0]
    assert result["exact_selector"] == {
        "selector_version": "exact_resource_selector.v1",
        "plane": "generated",
        "resource_id": receipt["canonical_resource_id"],
        "canonical_resource_id": receipt["canonical_resource_id"],
        "canonical_revision": receipt["accepted_canonical_revision"],
        "content_digest": receipt["accepted_canonical_content_hash"],
        "scope_ref": "",
        "grant_id": "",
    }
    visible = repository.get_visible_resource(
        principal,
        receipt["canonical_resource_id"],
    )
    assert visible is not None
    assert "exact_selector" not in visible
    read = repository.read(
        principal,
        receipt["canonical_resource_id"],
        exact_revision=receipt["accepted_canonical_revision"],
        operation="search",
        query="战斗系统的伤害结算模块为什么改动",
    )
    assert "伤害结算模块改成流水线" in read["content"]
    current_summary = repository.read(
        principal,
        receipt["canonical_resource_id"],
        exact_revision=receipt["accepted_canonical_revision"],
        operation="summary",
    )
    rationale = repository.read(
        principal,
        receipt["canonical_resource_id"],
        exact_revision=receipt["accepted_canonical_revision"],
        operation="search",
        query="战斗系统方案为什么这么设计",
    )
    assert "事件驱动架构" in current_summary["content"]
    assert "隔离状态写入" in rationale["content"]


def test_sidecar_reads_generated_search_result_by_exact_revision(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "central-local", tmp_path / "central-team")
    repository = CentralGeneratedAssetRepository(paths)
    principal = AuthenticatedPrincipal("u1", "e1", "team")
    proposal = design_proposal()
    receipt = repository.commit_revision(
        principal,
        proposal,
        GeneratedRouteDecision(
            route_decision_code="new",
            content=proposal["proposed_content_body"],
            manifest=dict(proposal["route_payload"]["manifest"]),
            search_projection={
                "subject": "Team workflow",
                "summary": "A durable workflow design.",
                "tags": ["workflow"],
                "intents": ["current_solution"],
            },
        ),
    )
    searched = repository.search_resources(
        principal,
        query="workflow",
        route_scopes=("design_thinking",),
    )
    projection = searched["resources"][0]
    selector = dict(projection["exact_selector"])

    class GeneratedReader:
        def read_generated_asset(self, request: dict) -> dict:
            return repository.read(
                principal,
                str(request["canonical_resource_id"]),
                exact_revision=int(request["exact_revision"]),
                operation=str(request["operation"]),
                scope_ref=str(request.get("scope_ref", "")),
                grant_id=str(request.get("grant_id", "")),
                query=str(request.get("query", "")),
                start_line=int(request.get("start_line", 1)),
                line_count=int(request.get("line_count", 80)),
            )

    sidecar = LocalSidecar(tmp_path / "sidecar", tmp_path / "unused-team")
    sidecar.team = GeneratedReader()  # type: ignore[assignment]
    visible = repository.get_visible_resource(
        principal,
        receipt["canonical_resource_id"],
    )
    assert visible is not None
    resource = manifest_from_dict(visible)
    result = sidecar._read_resource_slice(
        resource,
        Identity("u1", "e1", team_id="team"),
        None,
        operation="full_text",
        query="",
        start_line=1,
        line_count=80,
        max_results=20,
        exact_selector=selector,
    )

    assert result["status"] == "readable_now"
    assert result["content"] == proposal["proposed_content_body"]
    assert result["resolved_revision"] == 1
    resource.source.metadata["exact_canonical_revision"] = 2
    stale = sidecar._read_resource_slice(
        resource,
        Identity("u1", "e1", team_id="team"),
        None,
        operation="full_text",
        query="",
        start_line=1,
        line_count=80,
        max_results=20,
        exact_selector=selector,
    )
    assert stale["status"] == "stale"

    resource.source.metadata["exact_canonical_revision"] = 1

    class TamperedGeneratedReader:
        def __init__(self, field: str, value: object) -> None:
            self.field = field
            self.value = value

        def read_generated_asset(self, request: dict) -> dict:
            response = repository.read(
                principal,
                str(request["canonical_resource_id"]),
                exact_revision=int(request["exact_revision"]),
                operation=str(request["operation"]),
                scope_ref=str(request.get("scope_ref", "")),
                grant_id=str(request.get("grant_id", "")),
                query=str(request.get("query", "")),
                start_line=int(request.get("start_line", 1)),
                line_count=int(request.get("line_count", 80)),
            )
            response[self.field] = self.value
            return response

    for field, value in (
        ("canonical_resource_id", "canonical_wrong"),
        ("resolved_revision", 2),
        ("content_hash", sha256_text("wrong")),
        ("scope_ref", "project:wrong"),
        ("grant_id", "grant_wrong"),
        ("operation", "summary"),
        ("unexpected_body", "GENERATED_BODY_SMUGGLE_TOKEN"),
    ):
        sidecar.team = TamperedGeneratedReader(field, value)  # type: ignore[assignment]
        rejected = sidecar._read_resource_slice(
            resource,
            Identity("u1", "e1", team_id="team"),
            None,
            operation="full_text",
            query="",
            start_line=1,
            line_count=80,
            max_results=20,
            exact_selector=selector,
        )
        assert rejected["status"] == "stale"
        assert rejected["reason"] == (
            "canonical_generated_exact_selector_mismatch"
        )
        assert "GENERATED_BODY_SMUGGLE_TOKEN" not in str(rejected)

    class DeniedGeneratedReader:
        def read_generated_asset(self, _request: dict) -> dict:
            return {
                "status": "needs_permission",
                "reason": "permission_required",
                "content": "DENIED_GENERATED_BODY_TOKEN",
            }

    sidecar.team = DeniedGeneratedReader()  # type: ignore[assignment]
    denied = sidecar._read_resource_slice(
        resource,
        Identity("u1", "e1", team_id="team"),
        None,
        operation="full_text",
        query="",
        start_line=1,
        line_count=80,
        max_results=20,
        exact_selector=selector,
    )
    assert denied["status"] == "stale"
    assert "DENIED_GENERATED_BODY_TOKEN" not in str(denied)


def test_fresh_generated_design_flows_through_main_http_search_and_exact_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    team = tmp_path / "team"
    server = make_broker_server(
        "127.0.0.1",
        0,
        team,
        token="broker-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    endpoint_id = "endpoint-owner"
    endpoint_secret = "endpoint-secret"
    owner_user_id = "gz1001"
    team_id = "team-a"
    try:
        governance = server.governance_control_plane  # type: ignore[attr-defined]
        registered = post_json(
            base_url + "/owner-endpoints/register",
            {
                "endpoint_id": endpoint_id,
                "owner_user_id": owner_user_id,
                "team_id": team_id,
                "token": endpoint_secret,
                "status": "online",
            },
            bearer="broker-token",
        )
        assert registered["status"] == "ok"

        principal = AuthenticatedPrincipal(
            owner_user_id,
            endpoint_id,
            team_id,
        )
        proposal = design_proposal(owner_user_id, endpoint_id)
        receipt = governance.generated_repository.commit_revision(
            principal,
            proposal,
            GeneratedRouteDecision(
                route_decision_code="new",
                content=proposal["proposed_content_body"],
                manifest=dict(proposal["route_payload"]["manifest"]),
                search_projection={
                    "subject": "Team workflow",
                    "summary": "A durable workflow design.",
                    "tags": ["workflow"],
                    "intents": ["current_solution"],
                },
            ),
        )
        canonical_id = receipt["canonical_resource_id"]
        canonical_before = deepcopy(
            governance.generated_repository.get_manifest(canonical_id)
        )
        actor = Identity(
            owner_user_id,
            endpoint_id,
            team_id=team_id,
        )
        shadow = ResourceManifest(
            resource_id=canonical_id,
            resource_type="workflow",
            title="GENERIC SHADOW MUST NEVER WIN",
            owner_user_id=owner_user_id,
            space="team",
            visibility="team",
            source=ResourceSource(
                source_type="synthetic_catalog_resource",
                owner_endpoint_id=endpoint_id,
                last_known_hash=sha256_text("generic-shadow"),
            ),
            content_strategy=ContentStrategy(
                mode="reference_only",
                snapshot_policy="summary_only",
            ),
            access=AccessPolicy(
                discover=[f"user:{owner_user_id}", f"team:{team_id}"],
                read=[f"user:{owner_user_id}", f"team:{team_id}"],
                publish_state="shared",
            ),
            content_index=ContentIndex(
                summary="GENERIC SHADOW MUST NEVER WIN",
                tags=["workflow"],
                intents=["current_solution"],
            ),
            status="shared",
        )
        generic_broker = TeamBroker(team)
        rejected_shadow = generic_broker.publish_resource(shadow, actor)
        assert rejected_shadow["status"] == "rejected"
        assert rejected_shadow["reason"] == (
            "generated_asset_proposal_required"
        )
        # Simulate a storage-level bypass.  The Generic and Generated planes
        # must remain physically separate, and the HTTP merge must still
        # prefer the authorized canonical projection.
        generic_broker.registry.upsert_resource(shadow, actor)
        assert governance.generated_repository.get_manifest(canonical_id) == (
            canonical_before
        )
        monkeypatch.setattr(
            governance.generated_repository,
            "_catalog",
            lambda _route_scope: (_ for _ in ()).throw(
                AssertionError("interactive_generated_search_scanned_catalog")
            ),
        )
        auth = {
            "bearer": "broker-token",
            "endpoint_id": endpoint_id,
            "endpoint_secret": endpoint_secret,
        }
        search = post_json(
            base_url + "/resources/search",
            {
                "identity": {
                    "user_id": owner_user_id,
                    "local_device_id": endpoint_id,
                    "team_id": team_id,
                },
                "workspace": None,
                "query": "workflow",
                "scope": "all",
                "limit": 10,
                "rerank": "auto",
            },
            **auth,
        )
        result = next(
            item
            for item in search["resources"]
            if item["resource_id"] == canonical_id
        )
        assert result["title"] == "Team workflow"
        assert result["title"] != shadow.title
        assert search["search_engine"].endswith(
            "canonical_artifact_and_generated_registry"
        )
        metadata = result["source"]["metadata"]
        fetched = post_json(
            base_url + "/resources/get",
            {
                "resource_id": canonical_id,
                "identity": {
                    "user_id": owner_user_id,
                    "local_device_id": endpoint_id,
                    "team_id": team_id,
                },
                "workspace": None,
                "exact_selector": result["exact_selector"],
            },
            **auth,
        )
        assert fetched["resource"]["source"]["metadata"] == metadata
        read = post_json(
            base_url + "/generated/read",
            {
                "canonical_resource_id": canonical_id,
                "exact_revision": metadata["exact_canonical_revision"],
                "operation": "full_text",
                "scope_ref": metadata["governed_scope_ref"],
                "grant_id": metadata["grant_id"],
            },
            **auth,
        )
        assert read["status"] == "readable_now"
        assert read["content"] == proposal["proposed_content_body"]
        assert read["content_hash"] == metadata[
            "exact_canonical_content_hash"
        ]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
