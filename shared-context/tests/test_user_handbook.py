from __future__ import annotations

import json
from pathlib import Path
import sqlite3
import threading
from typing import Any, Mapping
from urllib.error import HTTPError
from uuid import uuid4

import pytest
import shared_context.central.user_handbook as handbook_module


from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.http_server import make_broker_server
from shared_context.central.steward_llm import central_handbook_rerank
from shared_context.central.registry import project_path
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetConflictError,
    GeneratedProposalEngine,
    generated_command_payload_hash,
)
from shared_context.central.user_handbook import (
    HANDBOOK_INDEX_SCHEMA,
    HANDBOOK_SEARCH_CANDIDATE_BUDGET,
    HandbookQuery,
    UserCollaborationHandbook,
    UserHandbookAuthorizationError,
    UserHandbookConflictError,
    _handbook_document_id,
    _handbook_search_sqlite_bytes,
    _handbook_shared_scope_partition,
    purge_user_handbook_index,
)
from shared_context.central.user_knowledge import UserKnowledgeGeneratedStrategy
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
    GovernedScopeRecord,
    USER_OWNER_SYNC_CONTRACT,
)
from shared_context.contracts.models import ProjectMaintainer, ProjectRecord
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.http_client import post_json
from shared_context.contracts.storage import JsonStore
from shared_context.contracts.utils import sha256_text
from helpers import call_fastmcp_tool
from shared_context.plugin.central_client import HttpTeamBrokerClient
from shared_context.plugin.generated_assets.proposals import proposal_payload_hash
from shared_context.plugin.sidecar import LocalSidecar


def principal(user_id: str, endpoint_id: str) -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(user_id, endpoint_id, "team-a")


def canonical_projection(payload: Mapping[str, Any]) -> dict[str, Any]:
    manifest = dict(payload["proposal"]["manifest"])
    return {
        "title": str(manifest["title"]),
        "summary": str(manifest["summary"]),
        "person_specific_delta": str(manifest["person_specific_delta"]),
        "domain_tags": list(manifest.get("domain_tags", [])),
        "transferable_application_contexts": list(
            manifest.get("transferable_application_contexts", [])
        ),
        "origin_examples": list(manifest.get("origin_examples", [])),
        "problem_types": list(manifest.get("problem_types", [])),
        "question_types": list(manifest.get("question_types", [])),
        "future_use_questions": list(
            manifest.get("future_use_questions", [])
        ),
    }


def setup_handbook(tmp_path: Path, *, reranker=None, component_resolver=None):
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)

    def analyzer(
        payload: Mapping[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert max_completion_tokens == 2_000
        current = payload.get("current") or {}
        candidates = list(payload.get("candidates", []))
        selected = str(current.get("canonical_resource_id", ""))
        proposed = dict(payload.get("proposal", {}))
        proposed_manifest = dict(proposed.get("manifest", {}))
        proposed_anchor = " ".join(
            str(proposed_manifest.get("candidate_anchor", "")).casefold().split()
        )
        proposed_domain = str(proposed_manifest.get("work_domain", ""))
        proposed_type = str(proposed.get("resource_type", ""))
        if not selected:
            selected = next(
                (
                    str(candidate.get("canonical_resource_id", ""))
                    for candidate in candidates
                    if " ".join(str(candidate.get("candidate_anchor", "")).casefold().split())
                    == proposed_anchor
                    and str(candidate.get("work_domain", "")) == proposed_domain
                    and str(candidate.get("resource_type", "")) == proposed_type
                ),
                "",
            )
        return {
            "decision": "evolve" if selected else "new",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": selected,
            "canonical_content": payload["proposal"]["proposed_content_body"],
            "canonical_projection": canonical_projection(payload),
            "reason": "test deterministic decision",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    handbook = UserCollaborationHandbook(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        reranker=reranker,
        component_resolver=component_resolver,
    )
    return paths, directory, repository, engine, handbook


def active_handbook_sqlite(paths: ContextPaths) -> Path:
    state = JsonStore(paths).read_json(
        paths.team_root / "indexes" / "user-handbook" / "state.json",
        {},
    )
    generation_id = str(state["generation_id"])
    return (
        paths.team_root
        / "indexes"
        / "user-handbook"
        / "generations"
        / generation_id
        / "postings.sqlite3"
    )


def handbook_index_document_ids(paths: ContextPaths) -> set[str]:
    connection = sqlite3.connect(active_handbook_sqlite(paths))
    try:
        return {
            str(json.loads(str(row[0]))["canonical_resource_id"])
            for row in connection.execute(
                "SELECT entry_json FROM documents"
            )
        }
    finally:
        connection.close()


def handbook_index_documents(paths: ContextPaths) -> list[dict[str, Any]]:
    connection = sqlite3.connect(active_handbook_sqlite(paths))
    try:
        return [
            json.loads(str(row[0]))
            for row in connection.execute(
                "SELECT entry_json FROM documents ORDER BY document_id"
            )
        ]
    finally:
        connection.close()


def mutate_handbook_index_document(
    paths: ContextPaths,
    canonical_resource_id: str,
    mutate,
) -> None:
    connection = sqlite3.connect(active_handbook_sqlite(paths))
    try:
        selected: tuple[str, dict[str, Any]] | None = None
        for document_id, entry_json in connection.execute(
            "SELECT document_id, entry_json FROM documents"
        ):
            value = json.loads(str(entry_json))
            if value.get("canonical_resource_id") == canonical_resource_id:
                selected = (str(document_id), value)
                break
        assert selected is not None
        document_id, value = selected
        mutate(value)
        connection.execute(
            "UPDATE documents SET entry_json = ? WHERE document_id = ?",
            (
                json.dumps(value, ensure_ascii=False, separators=(",", ":")),
                document_id,
            ),
        )
        connection.commit()
    finally:
        connection.close()


def user_proposal(
    directory: GovernedScopeDirectory,
    *,
    proposal_id: str,
    owner: AuthenticatedPrincipal,
    local_id: str,
    resource_type: str,
    title: str,
    summary: str,
    content: str,
    anchor: str,
    work_domain: str,
    problem_types: list[str],
    question_types: list[str],
    transferable_application_contexts: list[str] | None = None,
    origin_examples: list[str] | None = None,
    components: list[dict[str, Any]] | None = None,
    canonical_resource_id: str = "",
    base_revision: int = 0,
    base_hash: str = "",
) -> dict[str, Any]:
    owner_scope = directory.resolve_owner_team_handbook_scope(owner)
    applicable_scopes = [
        item
        for item in directory.list_authorized_governed_scopes(
            owner,
            "propose",
            limit=100,
        )["items"]
        if str(item["scope_ref"]) != owner_scope.scope_ref
    ]
    value: dict[str, Any] = {
        "proposal_id": proposal_id,
        "route_scope": "user_distillation",
        "local_resource_id": local_id,
        "local_revision": 1,
        "local_content_hash": sha256_text(content),
        "proposed_content_body": content,
        "resource_type": resource_type,
        "owner_user_id": owner.user_id,
        "origin_endpoint_id": owner.endpoint_id,
        "canonical_resource_id": canonical_resource_id,
        "base_canonical_revision": base_revision,
        "base_canonical_content_hash": base_hash,
        "route_payload": {
            "schema_version": "user_knowledge_change.v2",
            "acl_partition": {
                "kind": "project",
                "scope_ref": owner_scope.scope_ref,
                "acl_version": owner_scope.acl_version,
                "lifecycle_epoch": owner_scope.lifecycle_epoch,
                "access_principals": [],
            },
            "manifest": {
                "title": title,
                "summary": summary,
                "person_specific_delta": (
                    f"这是 owner 对“{title}”的个人工作含义与行动约束，不是通用知识。"
                ),
                "work_domain": work_domain,
                "candidate_anchor": anchor,
                "governed_scope_applications": [
                    {
                        "scope_ref": owner_scope.scope_ref,
                        "scope_role": "primary",
                        "transfer_basis": "route_team_publication",
                        "safety_generalization_hash": sha256_text(
                            f"route3-team:{owner.team_id}:{owner.user_id}"
                        ),
                    },
                    *[
                        {
                            "scope_ref": str(item["scope_ref"]),
                            "scope_role": "applicable",
                            "transfer_basis": "explicit_owner_transfer",
                            "safety_generalization_hash": sha256_text(
                                f"safe-generalization:{proposal_id}:{item['scope_ref']}"
                            ),
                        }
                        for item in applicable_scopes
                    ],
                ],
                "domain_tags": [work_domain],
                "transferable_application_contexts": (
                    transferable_application_contexts or []
                ),
                "origin_examples": origin_examples
                or [f"{title} 的工作实践"],
                "problem_types": problem_types,
                "question_types": question_types,
                "future_use_questions": [f"未来如何使用 {title}？"],
                "claim_basis": "observed_pattern",
                "confirmation_state": "inferred",
                "maintenance_state": "clean",
            },
            "candidate_match_keys": {
                "anchor": anchor,
                "domain": work_domain,
                "problem_types": problem_types,
                "question_types": question_types,
                "transferable_application_contexts": (
                    transferable_application_contexts or []
                ),
                "future_use_questions": [f"未来如何使用 {title}？"],
            },
            "change_kind": "evolve" if canonical_resource_id else "create",
            "claim_basis": "observed_pattern",
            "owner_action": "none",
            "scope_application_attestations": [
                {
                    "scope_ref": owner_scope.scope_ref,
                    "scope_role": "primary",
                    "transfer_basis": "route_team_publication",
                    "safety_generalization_hash": sha256_text(
                        f"route3-team:{owner.team_id}:{owner.user_id}"
                    ),
                    "expected_acl_version": owner_scope.acl_version,
                    "observed_scope_lifecycle_epoch": owner_scope.lifecycle_epoch,
                    "coverage_digest": sha256_text(proposal_id),
                    "evidence_count": 2,
                    "evidence_mode": "demonstrated_workflow",
                },
                *[
                    {
                        "scope_ref": str(item["scope_ref"]),
                        "scope_role": "applicable",
                        "transfer_basis": "explicit_owner_transfer",
                        "safety_generalization_hash": sha256_text(
                            f"safe-generalization:{proposal_id}:{item['scope_ref']}"
                        ),
                        "expected_acl_version": int(item["acl_version"]),
                        "observed_scope_lifecycle_epoch": int(
                            item["lifecycle_epoch"]
                        ),
                        "coverage_digest": sha256_text(proposal_id),
                        "evidence_count": 2,
                        "evidence_mode": "explicit_owner_statement",
                    }
                    for item in applicable_scopes
                ],
            ],
            "coverage_digest": sha256_text(proposal_id),
            "evidence_count": 2,
            "evidence_mode": "demonstrated_workflow",
            "relation_refs": [],
            "method_component_refs": components or [],
        },
        "source_fingerprints": [sha256_text(proposal_id)],
        "governance_run_id": proposal_id,
        "submitted_at": "2026-07-14T10:00:00+08:00",
    }
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    return value


def process(
    engine: GeneratedProposalEngine,
    owner: AuthenticatedPrincipal,
    value: dict[str, Any],
    *,
    enable_route: bool = True,
) -> dict[str, Any]:
    strategy = engine.strategies["user_distillation"]
    if enable_route:
        strategy.route_permissions.set_enabled(owner, True)
    assert engine.submit(owner, value)["status"] == "proposal_submitted"
    claimed = engine.claim("user_distillation", f"worker-{uuid4().hex}", limit=1)
    selected = next(item for item in claimed if item["proposal"]["proposal_id"] == value["proposal_id"])
    return engine.process(
        owner,
        value["proposal_id"],
        route_scope="user_distillation",
        lease_token=selected["status"]["lease_token"],
    )


def project_scope(
    directory: GovernedScopeDirectory,
    owner: AuthenticatedPrincipal,
    teammate: AuthenticatedPrincipal,
) -> GovernedScopeRecord:
    return GovernedScopeProjector(directory).project_project_record(
        ProjectRecord(
            project_id="project-alpha",
            display_name="Project Alpha",
            created_by=owner.user_id,
            maintainers=[
                ProjectMaintainer(user_id=owner.user_id),
                ProjectMaintainer(user_id=teammate.user_id),
            ],
            access_principals=[f"team:{owner.team_id}"],
        )
    )


def control(
    repository: CentralGeneratedAssetRepository,
    owner: AuthenticatedPrincipal,
    canonical_id: str,
    operation: str,
    *,
    exact_revision: int = 0,
    scope: GovernedScopeRecord | None = None,
    grant_id: str = "",
) -> dict[str, Any]:
    manifest = repository.get_manifest(canonical_id)
    heads = repository.get_heads(canonical_id)
    command: dict[str, Any] = {
        "command_id": f"{operation}_{uuid4().hex}",
        "canonical_resource_id": canonical_id,
        "operation": operation,
        "route_scope": "user_distillation",
        "expected_head_generation": int(heads.get("generation", 0)),
        "expected_lifecycle_epoch": int(manifest.get("lifecycle_epoch", 1)),
    }
    if operation in {"revoke", "delete"} and not exact_revision:
        current = active_scope_grant(repository, canonical_id)
        exact_revision = int(current["canonical_revision"])
    if exact_revision:
        metadata = repository.get_revision_metadata(canonical_id, exact_revision)
        command.update(
            {
                "exact_canonical_revision": exact_revision,
                "exact_canonical_content_hash": metadata["canonical_content_hash"],
            }
        )
    if scope is not None:
        command.update(
            {
                "scope_ref": scope.scope_ref,
                "expected_acl_version": scope.acl_version,
                "expected_scope_lifecycle_epoch": scope.lifecycle_epoch,
                "access_principals": sorted(scope.access_principals),
            }
        )
    if grant_id:
        command["grant_id"] = grant_id
    command["command_payload_hash"] = generated_command_payload_hash(command)
    return repository.apply_control_transition(owner, command)


def active_scope_grant(
    repository: CentralGeneratedAssetRepository,
    canonical_id: str,
    *,
    scope_ref: str = "",
) -> dict[str, Any]:
    manifest = repository.get_manifest(canonical_id)
    partition_scope = str(
        dict(manifest.get("acl_partition", {})).get("scope_ref", "")
    )
    expected_scope = scope_ref or partition_scope
    matching = [
        (str(grant_id), dict(value))
        for grant_id, value in dict(
            repository.get_heads(canonical_id).get("latest_shared", {})
        ).items()
        if isinstance(value, Mapping)
        and value.get("scope_ref") == expected_scope
        and value.get("state") in {"active", "needs_refresh"}
    ]
    assert len(matching) == 1
    grant_id, grant = matching[0]
    return {
        **grant,
        "grant_id": grant_id,
        "scope_ref": expected_scope,
    }


@pytest.mark.parametrize(
    ("current_field", "removed_field"),
    [
        ("exact_revision", "canonical_revision"),
        ("content_hash", "canonical_content_hash"),
    ],
)
def test_handbook_rejects_removed_publication_grant_revision_aliases(
    tmp_path: Path,
    monkeypatch,
    current_field: str,
    removed_field: str,
) -> None:
    _paths, directory, repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    scope = directory.resolve_owner_team_handbook_scope(owner)
    created = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id=f"removed-grant-alias-{current_field}",
            owner=owner,
            local_id=f"local-removed-grant-alias-{current_field}",
            resource_type="user_lexicon_entry",
            title="心流",
            summary="连续且低摩擦的工作节奏。",
            content="# 心流\n\n连续且低摩擦的工作节奏。",
            anchor="心流",
            work_domain="production_collaboration",
            problem_types=["communication_friction"],
            question_types=["interpret_expression"],
        ),
    )
    canonical_id = created["canonical_resource_id"]
    revision = created["accepted_canonical_revision"]
    content_hash = created["accepted_canonical_content_hash"]
    control(repository, owner, canonical_id, "confirm", exact_revision=revision)
    shared = active_scope_grant(repository, canonical_id)
    persisted_access = repository.get_revision_access(
        canonical_id,
        revision,
    )
    assert persisted_access is not None
    persisted_grant = dict(
        persisted_access["publication_grants"][shared["grant_id"]]
    )
    assert persisted_grant[current_field]
    assert removed_field not in persisted_grant
    original_get_revision_access = repository.get_revision_access

    def revision_access_with_removed_alias(
        resource_id: str,
        exact_revision: int,
    ) -> dict[str, Any] | None:
        access = original_get_revision_access(resource_id, exact_revision)
        if access is None:
            return None
        forged = dict(access)
        grants = {
            str(grant_id): dict(grant)
            for grant_id, grant in dict(
                forged.get("publication_grants", {})
            ).items()
        }
        grant = grants[shared["grant_id"]]
        grant[removed_field] = grant[current_field]
        forged["publication_grants"] = grants
        return forged

    monkeypatch.setattr(
        repository,
        "get_revision_access",
        revision_access_with_removed_alias,
    )
    handbook.maintenance_rebuild_if_needed()

    search_result = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("心流",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    assert search_result["status"] == "unknown"

    with pytest.raises(
        UserHandbookAuthorizationError,
        match="handbook_publication_grant_unknown_fields",
    ):
        handbook.read_exact(
            teammate,
            canonical_id,
            exact_revision=revision,
            expected_content_hash=content_hash,
            scope_ref=scope.scope_ref,
            grant_id=shared["grant_id"],
        )


class SpyReranker:
    def __init__(self) -> None:
        self.calls: list[list[dict[str, Any]]] = []

    def __call__(self, _query: Mapping[str, Any], candidates: list[dict[str, Any]]):
        self.calls.append(candidates)
        return {
            "resource_ids": [
                item["candidate_ref_id"] for item in reversed(candidates)
            ],
            "ranking_resolution": "semantic_applied",
            "semantic_applied": True,
            "deterministic_fallback": False,
            "deadline_exhausted": False,
            "reason": "test_semantic_rerank",
        }


def test_ambiguous_search_without_reranker_is_explicit_deterministic_fallback(
    tmp_path: Path,
) -> None:
    _, directory, _, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    for index, title in enumerate(("方案评审法", "交付评审法"), start=1):
        process(
            engine,
            owner,
            user_proposal(
                directory,
                proposal_id=f"fallback-method-{index}",
                owner=owner,
                local_id=f"local-fallback-method-{index}",
                resource_type="user_method_playbook",
                title=title,
                summary="用证据、影响和回退条件评审当前方案。",
                content=f"# {title}\n\n先核对证据，再判断影响和回退。",
                anchor=f"fallback review method {index}",
                work_domain="technology",
                problem_types=["delivery_review"],
                question_types=["apply_method"],
                transferable_application_contexts=["AMBIGUOUS_REVIEW_METHOD"],
            ),
        )
    handbook.maintenance_rebuild_if_needed()

    result = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            text="AMBIGUOUS_REVIEW_METHOD 怎么用于当前任务",
        ),
    )

    assert result["status"] == "partial"
    assert result["rerank_status"] == "not_configured"
    assert result["reranker_invoked"] is False
    assert result["ranking_resolution"] == "deterministic_fallback"
    assert result["semantic_applied"] is False
    assert result["deterministic_fallback"] is True
    assert result["deadline_exhausted"] is False
    assert result["retryable"] is False
    assert result["clarification_questions"]


def test_transferable_context_recalls_generalized_card_by_future_work_scene(
    tmp_path: Path,
) -> None:
    _, directory, _, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="method-by-application-context",
            owner=owner,
            local_id="local-generalized-method",
            resource_type="user_method_playbook",
            title="低心智画像质量评估法",
            summary="按行动价值筛选并复查长期工作知识。",
            content=(
                "# 低心智画像质量评估法\n\n"
                "先筛选会改变协作者行动的知识，再复查噪音和缺口。"
            ),
            anchor="low cognitive handbook quality review",
            work_domain="production_collaboration",
            problem_types=["knowledge_quality"],
            question_types=["apply_method"],
            transferable_application_contexts=[
                "跨项目用户知识治理",
                "团队协作方法沉淀",
            ],
            origin_examples=["共享上下文", "用户蒸馏 Route", "Route 3"],
        ),
    )
    handbook.maintenance_rebuild_if_needed()

    result = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("跨项目用户知识治理",),
        ),
    )

    assert result["status"] == "ok"
    assert result["results"][0]["title"] == "低心智画像质量评估法"
    assert "跨项目用户知识治理" in result["results"][0][
        "transferable_application_contexts"
    ]


def test_origin_examples_are_visible_metadata_but_not_primary_recall_terms(
    tmp_path: Path,
) -> None:
    _, directory, _, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="origin-example-not-recall",
            owner=owner,
            local_id="local-origin-example-not-recall",
            resource_type="user_method_playbook",
            title="低心智知识质量评估法",
            summary="按行动价值和人物差异筛选长期工作知识。",
            content="# 低心智知识质量评估法\n\n先判断人物差异，再验证行动增量。",
            anchor="low cognitive knowledge quality review",
            work_domain="production_collaboration",
            problem_types=["knowledge_quality"],
            question_types=["apply_method"],
            transferable_application_contexts=["团队知识质量治理"],
            origin_examples=["共享上下文", "Route 3"],
        ),
    )
    handbook.maintenance_rebuild_if_needed()

    by_origin = handbook.search(
        teammate,
        HandbookQuery(owner_user_id=owner.user_id, terms=("Route 3",)),
    )
    by_transferable_context = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("团队知识质量治理",),
        ),
    )

    assert by_origin["status"] == "unknown"
    assert by_transferable_context["status"] == "ok"
    assert by_transferable_context["results"][0]["origin_examples"] == [
        "共享上下文",
        "Route 3",
    ]


def test_route_permission_defaults_cards_to_team_and_filters_when_disabled(tmp_path: Path) -> None:
    spy = SpyReranker()
    paths, directory, repository, engine, handbook = setup_handbook(tmp_path, reranker=spy)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    scope = directory.resolve_owner_team_handbook_scope(owner)
    lexicon = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="lexicon-a",
            owner=owner,
            local_id="local-lexicon",
            resource_type="user_lexicon_entry",
            title="心流",
            summary="心流指连续而低摩擦的工作节奏。",
            content="# 心流\n\n连续而低摩擦的工作节奏。",
            anchor="心流",
            work_domain="production_collaboration",
            problem_types=["communication_friction"],
            question_types=["interpret_expression"],
        ),
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="private-method",
            owner=owner,
            local_id="local-private",
            resource_type="user_method_playbook",
            title="私有发布流程",
            summary="仅 owner 可见。",
            content="# PRIVATE_ONLY_TOKEN\n\n私有方法。",
            anchor="private only",
            work_domain="technology",
                problem_types=["private_problem"],
                question_types=["apply_method"],
                transferable_application_contexts=["private_only_token"],
        ),
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="lexicon-b",
            owner=owner,
            local_id="local-lexicon-b",
            resource_type="user_lexicon_entry",
            title="心流",
            summary="判断当前工作是否仍处在低摩擦心流节奏。",
            content="# 心流\n\n观察切换和阻塞。",
            anchor="另一种心流语境",
            work_domain="production_collaboration",
            problem_types=["communication_friction"],
            question_types=["interpret_expression"],
        ),
    )
    handbook.maintenance_rebuild_if_needed()

    owner_result = handbook.search(
        owner,
        HandbookQuery(
            owner_user_id=owner.user_id,
            question_type="interpret_expression",
            terms=("心流",),
        ),
    )
    teammate_before_share = handbook.search(
        teammate,
        HandbookQuery(owner_user_id=owner.user_id, terms=("心流",)),
    )
    owner_cross_member_private = handbook.search(
        owner,
        HandbookQuery(owner_user_id="", terms=("private_only_token",)),
    )

    assert owner_result["status"] == "ok"
    assert owner_result["results"][0]["inferred"] is True
    assert owner_result["results"][0]["inferred_notice"]
    assert teammate_before_share["status"] == "ok"
    assert owner_cross_member_private["status"] == "ok"
    default_team_selector = teammate_before_share["results"][0][
        "handbook_read_selector"
    ]

    engine.strategies["user_distillation"].route_permissions.set_enabled(
        owner,
        False,
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="queued-before-route-disabled",
            owner=owner,
            local_id="local-dormant-method",
            resource_type="user_method_playbook",
            title="证据收敛复查法",
            summary="先收敛证据，再复查噪音和缺口。",
            content="# 证据收敛复查法\n\n先收敛证据，再复查噪音和缺口。",
            anchor="dormant route publication",
            work_domain="production_collaboration",
            problem_types=["dormant_route_publication"],
            question_types=["apply_method"],
        ),
        enable_route=False,
    )
    handbook.maintenance_rebuild_if_needed()
    hidden = handbook.search(
        teammate,
        HandbookQuery(owner_user_id=owner.user_id, terms=("心流",)),
    )
    owner_still_visible = handbook.search(
        owner,
        HandbookQuery(owner_user_id=owner.user_id, terms=("心流",)),
    )
    assert hidden["status"] == "unknown"
    assert owner_still_visible["status"] == "ok"
    with pytest.raises(
        UserHandbookAuthorizationError,
        match="owner_disabled_user_distillation_route",
    ):
        handbook.read_exact(
            teammate,
            default_team_selector["canonical_resource_id"],
            exact_revision=default_team_selector["exact_revision"],
            expected_content_hash=default_team_selector[
                "expected_content_hash"
            ],
            scope_ref=default_team_selector["scope_ref"],
            grant_id=default_team_selector["grant_id"],
        )
    engine.strategies["user_distillation"].route_permissions.set_enabled(
        owner,
        True,
    )
    restored = handbook.read_exact(
        teammate,
        default_team_selector["canonical_resource_id"],
        exact_revision=default_team_selector["exact_revision"],
        expected_content_hash=default_team_selector[
            "expected_content_hash"
        ],
        scope_ref=default_team_selector["scope_ref"],
        grant_id=default_team_selector["grant_id"],
    )
    assert restored["status"] == "readable_now"
    assert "连续而低摩擦" in restored["content"]
    recovered_queued_card = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            problem_types=("dormant_route_publication",),
        ),
    )
    assert recovered_queued_card["status"] == "ok"
    assert recovered_queued_card["results"][0]["title"] == "证据收敛复查法"

    canonical_id = default_team_selector["canonical_resource_id"]
    revision = default_team_selector["exact_revision"]
    content_hash = default_team_selector["expected_content_hash"]
    grant_id = default_team_selector["grant_id"]
    scope_ref = default_team_selector["scope_ref"]
    handbook.maintenance_rebuild_if_needed()
    teammate_after_share = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("心流",),
            governed_scope_ref=scope_ref,
        ),
    )

    assert teammate_after_share["status"] == "ok"
    card = next(
        item
        for item in teammate_after_share["results"]
        if item["canonical_resource_id"] == canonical_id
        and item["resolved_revision"] == revision
    )
    assert card["canonical_resource_id"] == canonical_id
    assert card["resolved_revision"] == revision
    assert card["confirmation_state"] == "inferred"
    assert card["inferred"] is True
    assert card["inferred_notice"] == "system_inferred_from_work_evidence"
    assert card["grant_id"] == grant_id
    assert card["grant_state"] == "active"
    inferred_read = handbook.read_exact(
        teammate,
        canonical_id,
        exact_revision=revision,
        expected_content_hash=content_hash,
        scope_ref=scope_ref,
        grant_id=grant_id,
    )
    assert "连续而低摩擦" in inferred_read["content"]
    assert inferred_read["confirmation_state"] == "inferred"
    # Exact read does not spend another Central LLM call.
    calls_before_read = len(spy.calls)
    assert calls_before_read >= 1

    calls_before_revoke = len(spy.calls)
    control(repository, owner, canonical_id, "revoke", exact_revision=revision)
    handbook.maintenance_rebuild_if_needed()
    revoked = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("心流",),
            governed_scope_ref=scope_ref,
        ),
    )
    if revoked["status"] == "ok":
        assert all(
            item["canonical_resource_id"] != canonical_id
            for item in revoked["results"]
        )
    else:
        assert revoked["status"] == "unknown"
    assert len(spy.calls) == calls_before_revoke
    handbook.rebuild_index()
    assert canonical_id not in handbook_index_document_ids(paths)


def test_shared_search_tracks_automatic_owner_team_grant_and_state_matrix(
    tmp_path: Path,
) -> None:
    spy = SpyReranker()
    _, directory, repository, engine, handbook = setup_handbook(tmp_path, reranker=spy)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    scope = directory.resolve_owner_team_handbook_scope(owner)
    first = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="method-v1",
            owner=owner,
            local_id="local-method",
            resource_type="user_method_playbook",
            title="调研方法",
            summary="先横向比较，再纵向验证。",
            content="# 调研方法\n\nOLD_CONFIRMED_METHOD 先横向比较，再纵向验证。",
            anchor="research method",
            work_domain="technology",
                problem_types=["technology_research"],
                question_types=["apply_method"],
                transferable_application_contexts=["old_confirmed_method"],
        ),
    )
    canonical_id = first["canonical_resource_id"]
    revision_one = first["accepted_canonical_revision"]
    hash_one = first["accepted_canonical_content_hash"]
    control(repository, owner, canonical_id, "confirm", exact_revision=revision_one)
    shared_one = active_scope_grant(repository, canonical_id)

    second = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="method-v2",
            owner=owner,
            local_id="local-method",
            resource_type="user_method_playbook",
            title="新调研方法",
            summary="自动发布的新版本。",
            content="# 新方法\n\nCURRENT_TEAM_METHOD_TOKEN 已进入 owner-team Handbook。",
            anchor="research method",
            work_domain="technology",
                problem_types=["technology_research"],
                question_types=["apply_method"],
                transferable_application_contexts=[
                    "current_team_method_token"
                ],
            canonical_resource_id=canonical_id,
            base_revision=revision_one,
            base_hash=hash_one,
        ),
    )
    assert second["accepted_canonical_revision"] == 2
    revision_two = int(second["accepted_canonical_revision"])
    hash_two = str(second["accepted_canonical_content_hash"])
    shared_two = active_scope_grant(repository, canonical_id)
    assert shared_two["grant_id"] == shared_one["grant_id"]
    assert int(shared_two["canonical_revision"]) == revision_two
    old_access = repository.get_revision_access(canonical_id, revision_one)
    assert old_access is not None
    assert old_access["publication_grants"][shared_one["grant_id"]][
        "state"
    ] == "withdrawn"
    feed_high = int(repository._feed_state("user_distillation")["high_watermark"])
    repository.compact_change_feed(
        "user_distillation",
        retain_from_cursor=feed_high + 1,
    )
    handbook.invalidate_owner(owner.user_id)
    handbook.maintenance_rebuild_if_needed()

    teammate_old = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("old_confirmed_method",),
            work_domains=("technology",),
            problem_types=("technology_research",),
            question_types=("apply_method",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    teammate_current = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("current_team_method_token",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    owner_current = handbook.search(
        owner,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("current_team_method_token",),
        ),
    )

    assert teammate_old["status"] == "unknown"
    assert teammate_current["results"][0]["resolved_revision"] == revision_two
    assert owner_current["results"][0]["resolved_revision"] == revision_two
    assert owner_current["results"][0]["inferred"] is True

    control(
        repository,
        owner,
        canonical_id,
        "mark_needs_refresh",
        exact_revision=revision_two,
        scope=scope,
        grant_id=shared_two["grant_id"],
    )
    calls_before_stale_search = len(spy.calls)
    handbook.maintenance_rebuild_if_needed()
    default_stale = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("current_team_method_token",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    explicit_stale = handbook.read_exact(
        teammate,
        canonical_id,
        exact_revision=revision_two,
        expected_content_hash=hash_two,
        scope_ref=scope.scope_ref,
        grant_id=shared_two["grant_id"],
    )

    assert default_stale["status"] == "unknown"
    assert len(spy.calls) == calls_before_stale_search
    assert explicit_stale["status"] == "readable_now"
    assert explicit_stale["grant_state"] == "needs_refresh"
    assert explicit_stale["stale_warning"] == "published_revision_needs_refresh"

    control(
        repository,
        owner,
        canonical_id,
        "mark_clean",
        exact_revision=revision_two,
        scope=scope,
        grant_id=shared_two["grant_id"],
    )
    handbook.maintenance_rebuild_if_needed()
    restored_search = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("current_team_method_token",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    assert restored_search["status"] == "ok"
    assert restored_search["results"][0]["resolved_revision"] == revision_two


def test_reusing_scope_grant_moves_exact_head_and_withdraws_old_revision_access(
    tmp_path: Path,
) -> None:
    _, directory, repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    scope = directory.resolve_owner_team_handbook_scope(owner)
    first = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="grant-move-v1",
            owner=owner,
            local_id="local-grant-move",
            resource_type="user_method_playbook",
            title="架构方法 v1",
            summary="第一版。",
            content="# 架构方法\n\nGRANT_MOVE_V1",
            anchor="grant move method",
            work_domain="technology",
                problem_types=["architecture_design"],
                question_types=["apply_method"],
                transferable_application_contexts=["grant_move_v1"],
        ),
    )
    canonical_id = first["canonical_resource_id"]
    revision_one = first["accepted_canonical_revision"]
    hash_one = first["accepted_canonical_content_hash"]
    control(repository, owner, canonical_id, "confirm", exact_revision=revision_one)
    shared_one = active_scope_grant(repository, canonical_id)
    second = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="grant-move-v2",
            owner=owner,
            local_id="local-grant-move",
            resource_type="user_method_playbook",
            title="架构方法 v2",
            summary="第二版。",
            content="# 架构方法\n\nGRANT_MOVE_V2",
            anchor="grant move method",
            work_domain="technology",
                problem_types=["architecture_design"],
                question_types=["apply_method"],
                transferable_application_contexts=["grant_move_v2"],
            canonical_resource_id=canonical_id,
            base_revision=revision_one,
            base_hash=hash_one,
        ),
    )
    revision_two = second["accepted_canonical_revision"]
    hash_two = second["accepted_canonical_content_hash"]
    control(repository, owner, canonical_id, "confirm", exact_revision=revision_two)
    shared_two = active_scope_grant(repository, canonical_id)
    handbook.maintenance_rebuild_if_needed()

    assert shared_two["grant_id"] == shared_one["grant_id"]
    old_access = repository.get_revision_access(canonical_id, revision_one)
    assert old_access["publication_grants"][shared_one["grant_id"]]["state"] == "withdrawn"
    with pytest.raises(
        UserHandbookConflictError,
        match="current_shared_head_stale",
    ):
        handbook.read_exact(
            teammate,
            canonical_id,
            exact_revision=revision_one,
            expected_content_hash=hash_one,
            scope_ref=scope.scope_ref,
            grant_id=shared_one["grant_id"],
        )
    current = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("grant_move_v2",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    assert current["results"][0]["resolved_revision"] == revision_two
    assert current["results"][0]["content_hash"] == hash_two


def test_owner_team_grant_maintenance_cannot_expand_to_project_scopes(
    tmp_path: Path,
) -> None:
    _, directory, repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    teammate = principal("gz1002", "member-a")
    project_alpha = project_scope(directory, owner, teammate)
    project_beta = GovernedScopeProjector(directory).project_project_record(
        ProjectRecord(
            project_id="project-beta",
            display_name="Project Beta",
            created_by=owner.user_id,
            maintainers=[
                ProjectMaintainer(user_id=owner.user_id),
                ProjectMaintainer(user_id=teammate.user_id),
            ],
            access_principals=[f"team:{owner.team_id}"],
        )
    )
    created = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="scope-maintenance",
            owner=owner,
            local_id="local-scope-maintenance",
            resource_type="user_method_playbook",
            title="分 Scope 方法",
            summary="两个项目独立维护。",
            content="# 分 Scope 方法\n\nSCOPE_ISOLATED_METHOD",
            anchor="scope isolated method",
            work_domain="technology",
                problem_types=["scope_isolation"],
                question_types=["apply_method"],
                transferable_application_contexts=[
                    "scope_isolated_method"
                ],
        ),
    )
    canonical_id = created["canonical_resource_id"]
    revision = created["accepted_canonical_revision"]
    content_hash = created["accepted_canonical_content_hash"]
    control(repository, owner, canonical_id, "confirm", exact_revision=revision)
    scope = directory.resolve_owner_team_handbook_scope(owner)
    grant = active_scope_grant(repository, canonical_id)
    assert grant["scope_ref"] == scope.scope_ref
    assert grant["scope_ref"] not in {
        project_alpha.scope_ref,
        project_beta.scope_ref,
    }
    control(
        repository,
        owner,
        canonical_id,
        "mark_needs_refresh",
        exact_revision=revision,
        scope=scope,
        grant_id=grant["grant_id"],
    )
    handbook.maintenance_rebuild_if_needed()

    stale_search = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("scope_isolated_method",),
            governed_scope_ref=scope.scope_ref,
        ),
    )
    foreign_search = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("scope_isolated_method",),
            governed_scope_ref=project_alpha.scope_ref,
        ),
    )
    stale = handbook.read_exact(
        teammate,
        canonical_id,
        exact_revision=revision,
        expected_content_hash=content_hash,
        scope_ref=scope.scope_ref,
        grant_id=grant["grant_id"],
    )
    control(
        repository,
        owner,
        canonical_id,
        "mark_clean",
        exact_revision=revision,
        scope=scope,
        grant_id=grant["grant_id"],
    )
    handbook.maintenance_rebuild_if_needed()
    clean = handbook.read_exact(
        teammate,
        canonical_id,
        exact_revision=revision,
        expected_content_hash=content_hash,
        scope_ref=scope.scope_ref,
        grant_id=grant["grant_id"],
    )
    clean_search = handbook.search(
        teammate,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("scope_isolated_method",),
            governed_scope_ref=scope.scope_ref,
        ),
    )

    assert stale_search["status"] == "unknown"
    assert foreign_search["status"] == "unknown"
    assert stale["grant_state"] == "needs_refresh"
    assert stale["maintenance_state"] == "needs_refresh"
    assert stale["stale_warning"] == "published_revision_needs_refresh"
    assert clean["grant_state"] == "active"
    assert clean["maintenance_state"] == "clean"
    assert clean_search["status"] == "ok"


def method_components() -> list[dict[str, Any]]:
    return [
        {
            "component_ref_id": "component-plan",
            "step_key": "plan",
            "component_slot_key": "learning-plan",
            "component_role": "learning_plan_template",
            "component_kind": "markdown",
            "requiredness": "required",
            "purpose": "建立学习计划",
            "input_contract": "技术主题",
            "output_contract": "学习计划",
            "quality_contract": "覆盖目标和验收",
            "substitution_contract": "申请最小访问",
            "expected_canonical_artifact_record_revision": 3,
            "expected_full_content_digest": "sha256:" + "a" * 64,
            "content_strategy": "owner_read_through",
            "component_target": {
                "kind": "canonical_artifact_view",
                "canonical_artifact_resource_id": "artifact-plan",
                "canonical_artifact_view_id": "cview_plan",
                "canonical_view_revision": 1,
                "route_scope": "user_distillation",
                "governed_scope_ref": "scope-owner-gz1001",
            },
        },
        {
            "component_ref_id": "component-share",
            "step_key": "share",
            "component_slot_key": "sharing-workflow",
            "component_role": "sharing_workflow",
            "component_kind": "workflow",
            "requiredness": "replaceable",
            "purpose": "输出分享方案",
            "input_contract": "学习成果",
            "output_contract": "分享方案",
            "quality_contract": "可演讲",
            "substitution_contract": "生成等价工作流",
            "expected_canonical_artifact_record_revision": 2,
            "expected_full_content_digest": "sha256:" + "b" * 64,
            "content_strategy": "owner_read_through",
            "component_target": {
                "kind": "canonical_artifact_view",
                "canonical_artifact_resource_id": "artifact-share",
                "canonical_artifact_view_id": "cview_share",
                "canonical_view_revision": 1,
                "route_scope": "user_distillation",
                "governed_scope_ref": "scope-owner-gz1001",
            },
        },
    ]


class FakeComponentResolver:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str, str]] = []

    def resolve(
        self,
        principal,
        component_ref,
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ):
        del query, start_line, line_count, max_results
        component_id = str(component_ref["component_ref_id"])
        self.calls.append((component_id, operation, principal.user_id))
        if component_id == "component-plan":
            return {
                "availability_state": "available",
                "artifact_record_revision": 3,
                "full_content_digest": "sha256:" + "a" * 64,
                **(
                    {"content": "# Learning Plan Template"}
                    if operation != "availability"
                    else {"available_read_operations": ["full_text"]}
                ),
                "source_boundary": "central_artifact",
            }
        return {
            "availability_state": "available",
            "artifact_record_revision": 2,
            "full_content_digest": "sha256:" + "c" * 64,
            "content": "stale content must be discarded",
        }


def test_dimension_top_k_index_rebuild_and_lazy_component_resolution(tmp_path: Path) -> None:
    resolver = FakeComponentResolver()
    paths, directory, _, engine, handbook = setup_handbook(
        tmp_path,
        component_resolver=resolver,
    )
    owner = principal("gz1001", "owner-a")
    created = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="learning-method",
            owner=owner,
            local_id="local-learning",
            resource_type="user_method_playbook",
            title="技术学习方法",
            summary="从技术摸底到学习计划和分享。",
            content="# 技术学习方法\n\nLEARNING_METHOD_TOKEN 从调研到分享。",
            anchor="technical learning",
            work_domain="technology",
                problem_types=["learn_new_framework"],
                question_types=["apply_method"],
                transferable_application_contexts=[
                    "learning_method_token"
                ],
            components=method_components(),
        ),
    )
    canonical_id = created["canonical_resource_id"]
    exact_revision = created["accepted_canonical_revision"]
    exact_content_hash = created["accepted_canonical_content_hash"]
    query = HandbookQuery(
        owner_user_id=owner.user_id,
        question_type="apply_method",
        resource_types=("user_method_playbook",),
        work_domains=("technology",),
        terms=("learning_method_token",),
        problem_types=("learn_new_framework",),
        question_types=("apply_method",),
        component_roles=("learning_plan_template",),
    )
    handbook.maintenance_rebuild_if_needed()

    result = handbook.search(owner, query, limit=1)

    assert result["status"] == "ok"
    assert result["results"][0]["canonical_resource_id"] == canonical_id
    assert result["results"][0]["method_components"][0]["availability_checked"] is False
    assert result["candidate_scan_budget"] == HANDBOOK_SEARCH_CANDIDATE_BUDGET
    assert result["candidate_scanned"] == 1
    assert result["candidate_total_hint"] >= 1
    assert result["truncated"] is False
    assert result["index_kind"] == HANDBOOK_INDEX_SCHEMA
    assert resolver.calls == []
    selector = result["results"][0]

    state_path = paths.team_root / "indexes" / "user-handbook" / "state.json"

    def corrupt_hash(value: dict[str, Any]) -> None:
        value["revision"]["canonical_content_hash"] = (
            "sha256:" + "f" * 64
        )

    mutate_handbook_index_document(paths, canonical_id, corrupt_hash)
    assert handbook.search(owner, query)["status"] == "unknown"

    invalidated = handbook.invalidate_owner(owner.user_id)
    assert invalidated["removed"] is True
    assert not state_path.exists()
    rebuilt_search = handbook.search(owner, query)
    assert rebuilt_search["status"] == "unknown"
    handbook.maintenance_rebuild_if_needed()
    rebuilt_search = handbook.search(owner, query)
    assert rebuilt_search["status"] == "ok"
    assert state_path.exists()

    # A derived index is only a recall accelerator.  Even a same-generation
    # tamper must not change which components belong to an exact card revision.
    def corrupt_components(value: dict[str, Any]) -> None:
        value["revision"]["method_component_refs"] = [
            {
                "component_ref_id": "forged-index-component",
                "step_key": "plan",
                "component_role": "supporting_tool",
            }
        ]

    mutate_handbook_index_document(paths, canonical_id, corrupt_components)
    canonical_search = handbook.search(owner, query)
    assert canonical_search["status"] == "ok"
    assert canonical_search["results"][0]["method_components"][0][
        "component_ref_id"
    ] == "component-plan"

    with pytest.raises(
        ValueError,
        match="handbook_expected_content_hash_required",
    ):
        handbook.resolve_step_components(
            owner,
            canonical_id,
            exact_revision=exact_revision,
            step_key="plan",
            operation="availability",
        )

    plan_probe = handbook.resolve_step_components(
        owner,
        canonical_id,
        exact_revision=exact_revision,
        expected_content_hash=exact_content_hash,
        step_key="plan",
        operation="availability",
        scope_ref=selector["scope_ref"],
        grant_id=selector["grant_id"],
    )
    assert [item[0] for item in resolver.calls] == ["component-plan"]
    assert plan_probe["components"][0]["availability_state"] == "available"
    assert plan_probe["components"][0]["content_loaded"] is False
    assert "content" not in plan_probe["components"][0]

    plan_content = handbook.resolve_step_components(
        owner,
        canonical_id,
        exact_revision=exact_revision,
        expected_content_hash=exact_content_hash,
        step_key="plan",
        operation="full_text",
        scope_ref=selector["scope_ref"],
        grant_id=selector["grant_id"],
    )
    assert plan_content["components"][0]["content_loaded"] is True
    assert "Learning Plan" in plan_content["components"][0]["content"]

    stale = handbook.resolve_step_components(
        owner,
        canonical_id,
        exact_revision=exact_revision,
        expected_content_hash=exact_content_hash,
        step_key="share",
        operation="full_text",
        scope_ref=selector["scope_ref"],
        grant_id=selector["grant_id"],
    )
    assert stale["components"][0]["availability_state"] == "stale"
    assert stale["components"][0]["next_action"] == "use_substitution_contract"
    assert stale["components"][0]["content_loaded"] is False
    assert "content" not in stale["components"][0]

    no_transport = UserCollaborationHandbook(
        paths,
        generated_repository=handbook.repository,
        scope_directory=directory,
    )
    owner_offline = no_transport.resolve_step_components(
        owner,
        canonical_id,
        exact_revision=exact_revision,
        expected_content_hash=exact_content_hash,
        step_key="share",
        operation="full_text",
        scope_ref=selector["scope_ref"],
        grant_id=selector["grant_id"],
    )
    assert owner_offline["components"][0]["availability_state"] == "owner_offline"
    assert owner_offline["components"][0]["content_loaded"] is False


def test_same_body_component_upgrade_creates_exact_handbook_revision(
    tmp_path: Path,
) -> None:
    resolver = FakeComponentResolver()
    _paths, directory, repository, engine, handbook = setup_handbook(
        tmp_path,
        component_resolver=resolver,
    )
    owner = principal("gz1001", "owner-a")
    exact_component = method_components()[0]
    endpoint_component = {
        **{
            key: value
            for key, value in exact_component.items()
            if key
            not in {
                "component_target",
                "expected_canonical_artifact_record_revision",
                "expected_full_content_digest",
                "content_strategy",
            }
        },
        "component_target": {
            "kind": "endpoint_scoped_binding_ref",
            "binding_ref": "endpoint-binding-plan",
        },
        "expected_canonical_artifact_record_revision": 0,
        "expected_full_content_digest": "",
        "content_strategy": "local_only",
    }
    content = "# 技术学习方法\n\nSAME_BODY_COMPONENT_UPGRADE 从调研到分享。"
    first_value = user_proposal(
        directory,
        proposal_id="component-endpoint-binding",
        owner=owner,
        local_id="local-component-endpoint-binding",
        resource_type="user_method_playbook",
        title="技术学习方法",
        summary="从技术摸底到学习计划和分享。",
        content=content,
        anchor="same body component upgrade",
        work_domain="technology",
        problem_types=["learn_new_framework"],
        question_types=["apply_method"],
        transferable_application_contexts=[
            "same_body_component_upgrade"
        ],
        components=[endpoint_component],
    )
    created = process(engine, owner, first_value)
    canonical_id = created["canonical_resource_id"]
    first_hash = created["accepted_canonical_content_hash"]

    upgraded_value = user_proposal(
        directory,
        proposal_id="component-canonical-view",
        owner=owner,
        local_id="local-component-canonical-view",
        resource_type="user_method_playbook",
        title="技术学习方法",
        summary="从技术摸底到学习计划和分享。",
        content=content,
        anchor="same body component upgrade",
        work_domain="technology",
        problem_types=["learn_new_framework"],
        question_types=["apply_method"],
        transferable_application_contexts=[
            "same_body_component_upgrade"
        ],
        components=[exact_component],
        canonical_resource_id=canonical_id,
        base_revision=1,
        base_hash=first_hash,
    )
    first_route = first_value["route_payload"]
    upgraded_route = upgraded_value["route_payload"]
    upgraded_route["coverage_digest"] = first_route["coverage_digest"]
    upgraded_route["evidence_count"] = first_route["evidence_count"]
    upgraded_route["evidence_mode"] = first_route["evidence_mode"]
    upgraded_route["scope_application_attestations"] = first_route[
        "scope_application_attestations"
    ]
    upgraded_value["source_fingerprints"] = list(
        first_value["source_fingerprints"]
    )
    upgraded_value["proposal_payload_hash"] = proposal_payload_hash(
        upgraded_value
    )
    upgraded = process(engine, owner, upgraded_value)
    handbook.maintenance_rebuild_if_needed()

    assert upgraded["accepted_canonical_revision"] == 2
    assert upgraded["accepted_canonical_content_hash"] == first_hash
    first_metadata = repository.get_revision_metadata(canonical_id, 1)
    upgraded_metadata = repository.get_revision_metadata(canonical_id, 2)
    assert first_metadata is not None and upgraded_metadata is not None
    assert first_metadata["revision_manifest_snapshot"][
        "method_component_refs"
    ][0]["component_target"]["kind"] == "endpoint_scoped_binding_ref"
    assert upgraded_metadata["revision_manifest_snapshot"][
        "method_component_refs"
    ][0]["component_target"] == exact_component["component_target"]

    found = handbook.search(
        owner,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("same_body_component_upgrade",),
            component_roles=("learning_plan_template",),
        ),
        limit=1,
    )
    assert found["status"] == "ok"
    assert found["results"][0]["resolved_revision"] == 2
    selector = found["results"][0]
    indexed = [
        item
        for item in handbook_index_documents(_paths)
        if item["canonical_resource_id"] == canonical_id
    ]
    assert [item["indexed_revision"] for item in indexed] == [2]
    with pytest.raises(
        UserHandbookConflictError,
        match="current_shared_head_stale",
    ):
        handbook.read_exact(
            owner,
            canonical_id,
            exact_revision=1,
            expected_content_hash=first_hash,
            scope_ref=selector["scope_ref"],
            grant_id=selector["grant_id"],
        )
    resolved = handbook.resolve_step_components(
        owner,
        canonical_id,
        exact_revision=2,
        expected_content_hash=first_hash,
        step_key="plan",
        operation="full_text",
        scope_ref=selector["scope_ref"],
        grant_id=selector["grant_id"],
    )
    assert resolved["components"][0]["availability_state"] == "available"
    assert resolved["components"][0]["content_loaded"] is True
    assert "Learning Plan" in resolved["components"][0]["content"]


def test_handbook_materializes_only_current_head_after_fifty_historical_revisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_USER_DAILY_CALLS", "100")
    monkeypatch.setenv(
        "SHARED_CONTEXT_CENTRAL_USER_DAILY_INPUT_TOKENS",
        "1000000",
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_CENTRAL_USER_DAILY_OUTPUT_TOKENS",
        "200000",
    )
    paths, directory, repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    first_content = "# Long history\n\nHISTORICAL_REVISION_01"
    current = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="long-history-01",
            owner=owner,
            local_id="local-long-history-01",
            resource_type="user_method_playbook",
            title="Long history method",
            summary="Revision 1 of a long-lived method.",
            content=first_content,
            anchor="long history method",
            work_domain="technology",
            problem_types=["long_lived_method"],
            question_types=["apply_method"],
        ),
    )
    canonical_id = str(current["canonical_resource_id"])
    first_hash = str(current["accepted_canonical_content_hash"])
    for revision in range(2, 51):
        current = process(
            engine,
            owner,
            user_proposal(
                directory,
                proposal_id=f"long-history-{revision:02d}",
                owner=owner,
                local_id=f"local-long-history-{revision:02d}",
                resource_type="user_method_playbook",
                title="Long history method",
                summary=f"Revision {revision} of a long-lived method.",
                content=(
                    "# Long history\n\n"
                    f"CURRENT_HISTORY_TOKEN_{revision:02d}"
                ),
                anchor="long history method",
                work_domain="technology",
                problem_types=["long_lived_method"],
                question_types=["apply_method"],
                transferable_application_contexts=[
                    f"current_history_token_{revision:02d}"
                ],
                canonical_resource_id=canonical_id,
                base_revision=int(current["accepted_canonical_revision"]),
                base_hash=str(current["accepted_canonical_content_hash"]),
            ),
        )
    assert current["accepted_canonical_revision"] == 50

    rebuilt = handbook.rebuild_index()
    indexed = [
        item
        for item in handbook_index_documents(paths)
        if item["canonical_resource_id"] == canonical_id
    ]
    assert rebuilt["document_count"] == 1
    assert [item["indexed_revision"] for item in indexed] == [50]
    found = handbook.search(
        owner,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("current_history_token_50",),
        ),
    )
    assert found["status"] == "ok"
    assert found["results"][0]["resolved_revision"] == 50
    selector = active_scope_grant(repository, canonical_id)
    with pytest.raises(
        UserHandbookConflictError,
        match="current_shared_head_stale",
    ):
        handbook.read_exact(
            owner,
            canonical_id,
            exact_revision=1,
            expected_content_hash=first_hash,
            scope_ref=selector["scope_ref"],
            grant_id=selector["grant_id"],
        )


def test_handbook_search_has_fixed_candidate_budget_and_prunes_old_generations(
    tmp_path: Path,
) -> None:
    paths, directory, _, _, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    scope = directory.resolve_owner_team_handbook_scope(owner)
    partition = _handbook_shared_scope_partition(
        scope.scope_ref,
        scope.acl_version,
        scope.lifecycle_epoch,
        owner_user_id=owner.user_id,
    )
    assert partition
    documents: list[dict[str, Any]] = []
    for index in range(300):
        resource_id = f"fake-card-{index:04d}"
        content_hash = sha256_text(resource_id)
        documents.append(
            {
                "document_id": _handbook_document_id(resource_id, 1),
                "canonical_resource_id": resource_id,
                "owner_user_id": owner.user_id,
                "resource_type": "user_lexicon_entry",
                "indexed_revision": 1,
                "indexed_content_hash": content_hash,
                "partition_keys": [partition],
                "revision": {
                    "canonical_revision": 1,
                    "canonical_content_hash": content_hash,
                    "summary": "bounded candidate",
                    "title": "bounded candidate",
                    "work_domain": "technology",
                    "domain_tags": ["technology"],
                    "surface_terms": ["bounded_token"],
                    "problem_types": [],
                    "question_types": ["interpret_expression"],
                    "future_use_questions": [],
                    "method_component_refs": [],
                    "lexical_terms": ["bounded_token"],
                },
            }
        )
    generation_id = "handbook_" + "a" * 32
    sqlite_path = (
        paths.team_root
        / "indexes"
        / "user-handbook"
        / "generations"
        / generation_id
        / "postings.sqlite3"
    )
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_path.write_bytes(
        _handbook_search_sqlite_bytes(
            generation_id=generation_id,
            documents=documents,
        )
    )
    JsonStore(paths).write_json(
        paths.team_root / "indexes" / "user-handbook" / "state.json",
        {
            "schema_version": HANDBOOK_INDEX_SCHEMA,
            "generation_id": generation_id,
            "source_high_watermark": 0,
            "source_feed_high_watermark": 0,
            "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
        },
    )

    result = handbook.search(
        owner,
        HandbookQuery(owner_user_id=owner.user_id, terms=("bounded_token",)),
    )

    assert result["status"] == "unknown"
    assert result["candidate_scan_budget"] == HANDBOOK_SEARCH_CANDIDATE_BUDGET
    assert result["candidate_scanned"] == HANDBOOK_SEARCH_CANDIDATE_BUDGET
    assert result["candidate_total_hint"] == 300
    assert result["truncated"] is True

    for _ in range(6):
        handbook.rebuild_index()
    generation_root = (
        paths.team_root / "indexes" / "user-handbook" / "generations"
    )
    generations = [path for path in generation_root.iterdir() if path.is_dir()]
    active = JsonStore(paths).read_json(handbook.index_state_path, {})[
        "generation_id"
    ]
    assert len(generations) <= 3
    assert (generation_root / active / "postings.sqlite3").is_file()


def test_handbook_cross_owner_recall_ignores_hidden_scope_candidates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, _, _, _, handbook = setup_handbook(tmp_path)
    documents: list[dict[str, Any]] = []
    for index in range(HANDBOOK_SEARCH_CANDIDATE_BUDGET + 1):
        resource_id = f"hidden-card-{index:04d}"
        content_hash = sha256_text(resource_id)
        documents.append(
            {
                "document_id": _handbook_document_id(resource_id, 1),
                "canonical_resource_id": resource_id,
                "owner_user_id": "hidden-owner",
                "resource_type": "user_lexicon_entry",
                "indexed_revision": 1,
                "indexed_content_hash": content_hash,
                "partition_keys": [
                    _handbook_shared_scope_partition(
                        "hidden-scope", 1, 1
                    )
                ],
                "revision": {
                    "canonical_revision": 1,
                    "canonical_content_hash": content_hash,
                    "summary": "bounded candidate",
                    "title": "bounded candidate",
                    "work_domain": "technology",
                    "domain_tags": ["technology"],
                    "surface_terms": ["bounded_token"],
                    "problem_types": [],
                    "question_types": ["interpret_expression"],
                    "future_use_questions": [],
                    "method_component_refs": [],
                    "lexical_terms": ["bounded_token"],
                },
            }
        )
    visible_id = "zz-visible-card"
    visible_hash = sha256_text(visible_id)
    visible_document_id = _handbook_document_id(visible_id, 1)
    documents.append(
        {
            "document_id": visible_document_id,
            "canonical_resource_id": visible_id,
            "owner_user_id": "visible-owner",
            "resource_type": "user_lexicon_entry",
            "indexed_revision": 1,
            "indexed_content_hash": visible_hash,
            "partition_keys": [
                _handbook_shared_scope_partition(
                    "visible-scope", 1, 1
                )
            ],
            "revision": {
                "canonical_revision": 1,
                "canonical_content_hash": visible_hash,
                "summary": "bounded candidate",
                "title": "bounded candidate",
                "work_domain": "technology",
                "domain_tags": ["technology"],
                "surface_terms": ["bounded_token"],
                "problem_types": [],
                "question_types": ["interpret_expression"],
                "future_use_questions": [],
                "method_component_refs": [],
                "lexical_terms": ["bounded_token"],
            },
        }
    )
    generation_id = "handbook_" + "b" * 32
    sqlite_path = (
        paths.team_root
        / "indexes"
        / "user-handbook"
        / "generations"
        / generation_id
        / "postings.sqlite3"
    )
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_path.write_bytes(
        _handbook_search_sqlite_bytes(
            generation_id=generation_id,
            documents=documents,
        )
    )
    JsonStore(paths).write_json(
        paths.team_root / "indexes" / "user-handbook" / "state.json",
        {
            "schema_version": HANDBOOK_INDEX_SCHEMA,
            "generation_id": generation_id,
            "source_high_watermark": 0,
            "source_feed_high_watermark": 0,
            "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
        },
    )
    monkeypatch.setattr(
        handbook.scope_directory,
        "collect_authorized_governed_scopes",
        lambda *_args, **_kwargs: {
            "items": [
                {
                    "scope_ref": "visible-scope",
                    "acl_version": 1,
                    "lifecycle_epoch": 1,
                }
            ]
        },
    )

    recalled = handbook._handbook_candidates(
        principal("requester", "endpoint-requester"),
        HandbookQuery(owner_user_id="", terms=("bounded_token",)),
    )

    assert [item["document_id"] for item in recalled["entries"]] == [
        visible_document_id
    ]
    assert recalled["candidate_scanned"] == 1
    assert recalled["candidate_total_hint"] == 1
    assert recalled["truncated"] is False


def test_handbook_current_scope_version_excludes_stale_candidates_before_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, _, _, _, handbook = setup_handbook(tmp_path)

    def document(resource_id: str, partition: str) -> dict[str, Any]:
        content_hash = sha256_text(resource_id)
        return {
            "document_id": _handbook_document_id(resource_id, 1),
            "canonical_resource_id": resource_id,
            "owner_user_id": "owner",
            "resource_type": "user_lexicon_entry",
            "indexed_revision": 1,
            "indexed_content_hash": content_hash,
            "partition_keys": [partition],
            "revision": {
                "canonical_revision": 1,
                "canonical_content_hash": content_hash,
                "summary": "versioned scope candidate",
                "title": "versioned scope candidate",
                "work_domain": "technology",
                "domain_tags": ["technology"],
                "surface_terms": ["versioned_token"],
                "problem_types": [],
                "question_types": ["interpret_expression"],
                "future_use_questions": [],
                "method_component_refs": [],
                "lexical_terms": ["versioned_token"],
            },
        }

    stale_partition = _handbook_shared_scope_partition(
        "scope-a", 1, 1
    )
    current_partition = _handbook_shared_scope_partition(
        "scope-a", 2, 3
    )
    documents = [
        document(f"stale-card-{index:04d}", stale_partition)
        for index in range(HANDBOOK_SEARCH_CANDIDATE_BUDGET + 1)
    ]
    current_id = "zz-current-card"
    current_document = document(current_id, current_partition)
    documents.append(current_document)
    generation_id = "handbook_" + "c" * 32
    sqlite_path = (
        paths.team_root
        / "indexes"
        / "user-handbook"
        / "generations"
        / generation_id
        / "postings.sqlite3"
    )
    sqlite_path.parent.mkdir(parents=True, exist_ok=True)
    sqlite_path.write_bytes(
        _handbook_search_sqlite_bytes(
            generation_id=generation_id,
            documents=documents,
        )
    )
    JsonStore(paths).write_json(
        handbook.index_state_path,
        {
            "schema_version": HANDBOOK_INDEX_SCHEMA,
            "generation_id": generation_id,
            "source_high_watermark": 0,
            "source_feed_high_watermark": 0,
            "candidate_scan_budget": HANDBOOK_SEARCH_CANDIDATE_BUDGET,
        },
    )
    monkeypatch.setattr(
        handbook.scope_directory,
        "collect_authorized_governed_scopes",
        lambda *_args, **_kwargs: {
            "items": [
                {
                    "scope_ref": "scope-a",
                    "acl_version": 2,
                    "lifecycle_epoch": 3,
                }
            ]
        },
    )

    recalled = handbook._handbook_candidates(
        principal("requester", "endpoint-requester"),
        HandbookQuery(owner_user_id="", terms=("versioned_token",)),
    )

    assert [item["document_id"] for item in recalled["entries"]] == [
        current_document["document_id"]
    ]
    assert recalled["candidate_scanned"] == 1
    assert recalled["candidate_total_hint"] == 1
    assert recalled["truncated"] is False


def test_handbook_rebuild_isolates_bad_and_oversized_current_revisions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, directory, repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")

    def create(proposal_id: str, title: str, token: str) -> dict[str, Any]:
        return process(
            engine,
            owner,
            user_proposal(
                directory,
                proposal_id=proposal_id,
                owner=owner,
                local_id=f"local-{proposal_id}",
                resource_type="user_method_playbook",
                title=title,
                summary=f"{title} summary",
                content=f"# {title}\n\n{token}",
                anchor=proposal_id,
                work_domain="technology",
                problem_types=["index_isolation"],
                question_types=["apply_method"],
                transferable_application_contexts=[token],
            ),
        )

    bad = create("bad-revision", "Bad revision", "BAD_REVISION_TOKEN")
    oversized = create(
        "oversized-revision",
        "Oversized revision",
        "OVERSIZED_REVISION_TOKEN",
    )
    good = create("good-revision", "Good revision", "GOOD_REVISION_TOKEN")
    bad_id = str(bad["canonical_resource_id"])
    oversized_id = str(oversized["canonical_resource_id"])
    good_id = str(good["canonical_resource_id"])

    original_metadata = repository.get_revision_metadata
    original_projection = handbook._index_revision_projection

    def isolated_metadata(resource_id: str, exact_revision: int):
        if resource_id == bad_id:
            raise UnicodeError("injected_bad_revision_metadata")
        return original_metadata(resource_id, exact_revision)

    def isolated_projection(manifest: Mapping[str, Any]) -> dict[str, Any]:
        value = original_projection(manifest)
        if manifest.get("title") == "Oversized revision":
            value["surface_terms"] = ["x" * 600_000]
        return value

    monkeypatch.setattr(repository, "get_revision_metadata", isolated_metadata)
    monkeypatch.setattr(handbook, "_index_revision_projection", isolated_projection)
    rebuilt = handbook.rebuild_index()

    assert rebuilt["document_count"] == 1
    assert rebuilt["skipped_revision_count"] == 2
    assert rebuilt["oversized_document_count"] == 1
    documents = handbook_index_documents(paths)
    assert [item["canonical_resource_id"] for item in documents] == [good_id]
    found = handbook.search(
        owner,
        HandbookQuery(
            owner_user_id=owner.user_id,
            terms=("good_revision_token",),
        ),
    )
    assert found["status"] == "ok"
    assert found["results"][0]["canonical_resource_id"] == good_id
    assert bad_id not in handbook_index_document_ids(paths)
    assert oversized_id not in handbook_index_document_ids(paths)

    monkeypatch.setattr(repository, "get_revision_metadata", original_metadata)
    bad_grant = active_scope_grant(repository, bad_id)
    exact_bad = handbook.read_exact(
        owner,
        bad_id,
        exact_revision=int(bad["accepted_canonical_revision"]),
        expected_content_hash=str(bad["accepted_canonical_content_hash"]),
        scope_ref=bad_grant["scope_ref"],
        grant_id=bad_grant["grant_id"],
    )
    assert "BAD_REVISION_TOKEN" in exact_bad["content"]


def test_handbook_physical_purge_serializes_with_inflight_rebuild(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths, directory, _repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="purge-rebuild-race",
            owner=owner,
            local_id="local-purge-rebuild-race",
            resource_type="user_lexicon_entry",
            title="Purge rebuild race",
            summary="The purge waits for an in-flight rebuild.",
            content="# Purge rebuild race\n\nPURGE_REBUILD_RACE_TOKEN",
            anchor="purge rebuild race",
            work_domain="technology",
            problem_types=["index_consistency"],
            question_types=["interpret_expression"],
        ),
    )
    entered_builder = threading.Event()
    release_builder = threading.Event()
    purge_finished = threading.Event()
    failures: list[BaseException] = []
    original_builder = handbook_module._handbook_search_sqlite_bytes

    def blocking_builder(*, generation_id: str, documents):
        entered_builder.set()
        assert release_builder.wait(5)
        return original_builder(
            generation_id=generation_id,
            documents=documents,
        )

    monkeypatch.setattr(
        handbook_module,
        "_handbook_search_sqlite_bytes",
        blocking_builder,
    )

    def rebuild() -> None:
        try:
            handbook.rebuild_index()
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)

    def purge() -> None:
        try:
            purge_user_handbook_index(paths)
        except BaseException as exc:  # pragma: no cover - asserted below
            failures.append(exc)
        finally:
            purge_finished.set()

    rebuild_thread = threading.Thread(target=rebuild)
    rebuild_thread.start()
    assert entered_builder.wait(5)
    purge_thread = threading.Thread(target=purge)
    purge_thread.start()
    assert purge_finished.wait(0.2) is False
    release_builder.set()
    rebuild_thread.join(5)
    purge_thread.join(5)

    assert not rebuild_thread.is_alive()
    assert not purge_thread.is_alive()
    assert failures == []
    assert not handbook.index_state_path.parent.exists()


def test_handbook_query_cost_fields_are_strictly_bounded() -> None:
    with pytest.raises(ValueError, match="handbook_query_text_limit_exceeded"):
        HandbookQuery(owner_user_id="gz1001", text="x" * 2_001).validate()
    with pytest.raises(ValueError, match="handbook_query_term_limit_exceeded"):
        HandbookQuery(
            owner_user_id="gz1001",
            text=" ".join(f"term{index}" for index in range(25)),
        ).validate()
    with pytest.raises(ValueError, match="handbook_query_value_limit_exceeded"):
        HandbookQuery(
            owner_user_id="gz1001",
            problem_types=("x" * 121,),
        ).validate()


def test_handbook_search_never_rebuilds_and_worker_recovers_missing_stale_and_corrupt_index(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths, directory, _repository, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "owner-a")
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="async-index-v1",
            owner=owner,
            local_id="local-async-index-v1",
            resource_type="user_method_playbook",
            title="Async index method",
            summary="Worker-only index maintenance.",
            content="# Async index\n\nASYNC_INDEX_TOKEN \u6b65\u9aa4 \u8d28\u91cf\u95e8",
            anchor="async index method",
            work_domain="technology",
            problem_types=["index_maintenance"],
            question_types=["apply_method"],
            transferable_application_contexts=["async_index_token"],
        ),
    )
    query = HandbookQuery(
        owner_user_id=owner.user_id,
        terms=("async_index_token",),
    )
    rebuild_calls = 0

    def forbidden_search_rebuild():
        nonlocal rebuild_calls
        rebuild_calls += 1
        raise AssertionError("search-time handbook rebuild")

    monkeypatch.setattr(handbook, "rebuild_index", forbidden_search_rebuild)
    missing = handbook.search(owner, query)
    assert missing["status"] == "unknown"
    assert missing["reason"] == "handbook_search_index_unavailable"
    assert rebuild_calls == 0

    control_plane = CentralGovernanceControlPlane(paths)
    maintained = control_plane.process_once(limit_per_route=4)
    assert maintained["user_handbook_index"]["status"] in {
        "current",
        "rebuilt",
    }
    assert handbook.search(owner, query)["status"] == "ok"
    assert rebuild_calls == 0

    state = JsonStore(paths).read_json(handbook.index_state_path, {})
    generation_id = str(state["generation_id"])
    postings = (
        handbook.index_state_path.parent
        / "generations"
        / generation_id
        / "postings.sqlite3"
    )
    postings.write_bytes(b"not-a-sqlite-index")
    corrupt = handbook.search(owner, query)
    assert corrupt["status"] == "unknown"
    assert corrupt["reason"] == "handbook_search_index_unavailable"
    assert rebuild_calls == 0
    repaired = control_plane.process_once(limit_per_route=4)
    assert repaired["user_handbook_index"]["status"] == "rebuilt"
    assert handbook.search(owner, query)["status"] == "ok"

    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="async-index-v2",
            owner=owner,
            local_id="local-async-index-v2",
            resource_type="user_method_playbook",
            title="New async card",
            summary="Makes the maintained index stale.",
            content="# New async card\n\nASYNC_STALE_TOKEN \u6b65\u9aa4 \u8d28\u91cf\u95e8",
            anchor="new async card",
            work_domain="technology",
            problem_types=["index_maintenance"],
            question_types=["apply_method"],
        ),
    )
    stale = handbook.search(owner, query)
    assert stale["status"] == "unknown"
    assert stale["reason"] == "handbook_search_index_unavailable"
    assert rebuild_calls == 0
    refreshed = control_plane.process_once(limit_per_route=4)
    assert refreshed["user_handbook_index"]["status"] == "rebuilt"
    assert handbook.search(owner, query)["status"] == "ok"


def test_unknown_has_clarification_and_control_plane_only_constructs_domain_service(tmp_path: Path) -> None:
    _, _, _, _, handbook = setup_handbook(tmp_path)
    caller = principal("gz1002", "member-a")

    missing_owner = handbook.search(caller, HandbookQuery(owner_user_id="", terms=("心流",)))
    no_evidence = handbook.search(
        caller,
        HandbookQuery(owner_user_id="gz1001", terms=("心流",)),
    )
    control_plane = CentralGovernanceControlPlane(
        ContextPaths(tmp_path / "control-local", tmp_path / "control-team")
    )

    assert missing_owner["status"] == "unknown"
    assert 1 <= len(missing_owner["clarification_questions"]) <= 3
    assert no_evidence["status"] == "unknown"
    assert no_evidence["reason"] == "insufficient_owner_specific_evidence"
    assert no_evidence.get("retryable", False) is False
    assert no_evidence["catalog_version"] == "user-handbook:0:empty"
    assert 1 <= len(no_evidence["clarification_questions"]) <= 3
    assert no_evidence["reranker_invoked"] is False
    assert isinstance(control_plane.user_handbook, UserCollaborationHandbook)
    assert control_plane.user_handbook.reranker is central_handbook_rerank


def test_http_handbook_uses_transport_principal_and_current_team_grant(
    tmp_path: Path,
) -> None:
    owner = principal("gz1001", "seed-owner")
    teammate = principal("gz1002", "seed-member")
    project = ProjectRecord(
        project_id="project-alpha",
        display_name="Project Alpha",
        created_by=owner.user_id,
        maintainers=[
            ProjectMaintainer(user_id=owner.user_id),
            ProjectMaintainer(user_id=teammate.user_id),
        ],
        access_principals=[f"team:{owner.team_id}"],
    )
    paths, directory, repository, engine, handbook = setup_handbook(tmp_path)
    project_scope(directory, owner, teammate)
    scope = directory.resolve_owner_team_handbook_scope(owner)
    first = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="http-term-v1",
            owner=owner,
            local_id="local-http-term",
            resource_type="user_lexicon_entry",
            title="心流",
            summary="连续且低摩擦的工作节奏。",
            content="# 心流\n\nHTTP_SHARED_HEART_V1 连续且低摩擦的工作节奏。",
            anchor="心流",
            work_domain="production_collaboration",
            problem_types=["communication_friction"],
            question_types=["interpret_expression"],
            transferable_application_contexts=["http_shared_heart_v1"],
        ),
    )
    canonical_id = first["canonical_resource_id"]
    revision_one = first["accepted_canonical_revision"]
    hash_one = first["accepted_canonical_content_hash"]
    control(repository, owner, canonical_id, "confirm", exact_revision=revision_one)
    shared_one = active_scope_grant(repository, canonical_id)
    second = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="http-term-v2",
            owner=owner,
            local_id="local-http-term",
            resource_type="user_lexicon_entry",
            title="心流新版本",
            summary="自动发布到 owner-team Handbook。",
            content="# 心流新版本\n\nHTTP_TEAM_HEART_V2",
            anchor="心流",
            work_domain="production_collaboration",
            problem_types=["communication_friction"],
            question_types=["interpret_expression"],
            transferable_application_contexts=[
                "http_team_heart_v2"
            ],
            canonical_resource_id=canonical_id,
            base_revision=revision_one,
            base_hash=hash_one,
        ),
    )
    revision_two = int(second["accepted_canonical_revision"])
    shared = active_scope_grant(repository, canonical_id)
    assert shared["grant_id"] == shared_one["grant_id"]
    JsonStore(paths).write_json(project_path(paths.team_projects, project.project_id), project)
    handbook.maintenance_rebuild_if_needed()

    server = make_broker_server("127.0.0.1", 0, paths.team_root, token="broker-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    owner_client = HttpTeamBrokerClient(base_url, "broker-token")
    teammate_client = HttpTeamBrokerClient(base_url, "broker-token")
    try:
        assert owner_client.register_owner_endpoint(
            "http-owner",
            owner.user_id,
            owner.team_id,
            token="owner-secret",
        )["status"] == "ok"
        assert teammate_client.register_owner_endpoint(
            "http-member",
            teammate.user_id,
            teammate.team_id,
            token="member-secret",
        )["status"] == "ok"

        owner_current = owner_client.search_user_handbook(
            {
                "owner_user_id": owner.user_id,
                "terms": ["http_team_heart_v2"],
                "resource_types": [],
                "work_domains": [],
                "problem_types": [],
                "question_types": [],
                "component_roles": [],
                "maintenance_states": ["clean"],
                "include_inferred": True,
            }
        )
        with pytest.raises(HTTPError) as forged_search_identity:
            post_json(
                base_url + "/user-handbook/search",
                {
                    "requester": {
                        "user_id": owner.user_id,
                        "local_device_id": "http-owner",
                        "team_id": owner.team_id,
                    },
                    "requester_user_id": owner.user_id,
                    "query": {
                        "owner_user_id": owner.user_id,
                        "terms": ["http_team_heart_v2"],
                        "resource_types": [],
                        "work_domains": [],
                        "problem_types": [],
                        "question_types": [],
                        "component_roles": [],
                        "maintenance_states": ["clean"],
                        "include_inferred": True,
                    },
                },
                token="broker-token",
                extra_headers={
                    "X-Shared-Context-Endpoint": "http-member",
                    "X-Shared-Context-Endpoint-Token": "member-secret",
                },
            )
        shared_search = teammate_client.search_user_handbook(
            {
                "owner_user_id": owner.user_id,
                "terms": ["http_team_heart_v2"],
                "resource_types": [],
                "work_domains": [],
                "problem_types": [],
                "question_types": [],
                "component_roles": [],
                "governed_scope_ref": scope.scope_ref,
                "maintenance_states": ["clean"],
                "include_inferred": True,
            }
        )
        authorized_team_search = teammate_client.search_user_handbook(
            {
                "owner_user_id": "",
                "question_type": "interpret_expression",
                "terms": ["http_team_heart_v2"],
                "resource_types": [],
                "work_domains": [],
                "problem_types": [],
                "question_types": [],
                "component_roles": [],
                "governed_scope_ref": scope.scope_ref,
                "maintenance_states": ["clean"],
                "include_inferred": True,
            }
        )
        selected = shared_search["results"][0]

        with pytest.raises(HTTPError) as missing_sync_contract:
            owner_client.generated_catalog(
                {
                    "route_scope": "user_distillation",
                    "cursor": 0,
                    "limit": 100,
                    "catalog_snapshot_id": "",
                }
            )
        assert missing_sync_contract.value.code == 400
        with pytest.raises(HTTPError) as forged_sync_owner:
            teammate_client.generated_catalog(
                {
                    "route_scope": "user_distillation",
                    "cursor": 0,
                    "limit": 100,
                    "catalog_snapshot_id": "",
                    "sync_contract": USER_OWNER_SYNC_CONTRACT,
                    "owner_user_id": owner.user_id,
                }
            )
        assert forged_sync_owner.value.code == 400

        owner_sync = owner_client.generated_catalog(
            {
                "route_scope": "user_distillation",
                "cursor": 0,
                "limit": 100,
                "catalog_snapshot_id": "",
                "sync_contract": USER_OWNER_SYNC_CONTRACT,
            }
        )
        teammate_sync = teammate_client.generated_catalog(
            {
                "route_scope": "user_distillation",
                "cursor": 0,
                "limit": 100,
                "catalog_snapshot_id": "",
                "sync_contract": USER_OWNER_SYNC_CONTRACT,
            }
        )
        assert owner_sync["sync_contract"] == USER_OWNER_SYNC_CONTRACT
        assert [item["canonical_resource_id"] for item in owner_sync["items"]] == [
            canonical_id
        ]
        assert teammate_sync["items"] == []
        teammate_feed = teammate_client.generated_changes(
            {
                "route_scope": "user_distillation",
                "cursor": 0,
                "limit": 200,
                "sync_contract": USER_OWNER_SYNC_CONTRACT,
            }
        )
        assert teammate_feed["changes"] == []
        assert teammate_feed["cursor"] == teammate_feed["high_watermark"]

        with pytest.raises(HTTPError) as generic_user_read:
            owner_client.read_generated_asset(
                {
                    "canonical_resource_id": selected["canonical_resource_id"],
                    "exact_revision": selected["resolved_revision"],
                    "operation": "full_text",
                    "scope_ref": "",
                    "grant_id": "",
                }
            )
        assert generic_user_read.value.code == 401

        exact = teammate_client.read_user_handbook_card(
            {
                "canonical_resource_id": selected["canonical_resource_id"],
                "exact_revision": selected["resolved_revision"],
                "expected_content_hash": selected["content_hash"],
                "operation": "full_text",
                "scope_ref": selected["scope_ref"],
                "grant_id": selected["grant_id"],
            }
        )
        stale_hash = teammate_client.read_user_handbook_card(
            {
                "canonical_resource_id": selected["canonical_resource_id"],
                "exact_revision": selected["resolved_revision"],
                "expected_content_hash": "sha256:" + "f" * 64,
                "operation": "full_text",
                "scope_ref": selected["scope_ref"],
                "grant_id": selected["grant_id"],
            }
        )
        needs_permission = teammate_client.read_user_handbook_card(
            {
                "canonical_resource_id": selected["canonical_resource_id"],
                "exact_revision": selected["resolved_revision"],
                "expected_content_hash": selected["content_hash"],
                "operation": "full_text",
                "scope_ref": selected["scope_ref"],
                "grant_id": "missing-grant",
            }
        )
        not_found = teammate_client.read_user_handbook_card(
            {
                "canonical_resource_id": "missing-handbook-card",
                "exact_revision": 1,
                "expected_content_hash": "sha256:" + "f" * 64,
                "operation": "full_text",
                "scope_ref": selected["scope_ref"],
                "grant_id": selected["grant_id"],
            }
        )
        with pytest.raises(HTTPError) as invalid_hash_error:
            teammate_client.read_user_handbook_card(
                {
                    "canonical_resource_id": selected["canonical_resource_id"],
                    "exact_revision": selected["resolved_revision"],
                    "expected_content_hash": "",
                    "operation": "full_text",
                    "scope_ref": selected["scope_ref"],
                    "grant_id": selected["grant_id"],
                }
            )
    finally:
        server.shutdown()
        server.server_close()

    assert owner_current["results"][0]["resolved_revision"] == revision_two
    assert forged_search_identity.value.code == 400
    assert selected["resolved_revision"] == revision_two
    assert selected["grant_id"] == shared["grant_id"]
    assert authorized_team_search["search_scope"] == "authorized_owners"
    assert authorized_team_search["results"][0]["owner_user_id"] == owner.user_id
    assert exact["status"] == "readable_now"
    assert exact["canonical_resource_id"] == selected["canonical_resource_id"]
    assert exact["exact_revision"] == selected["resolved_revision"]
    assert exact["resolved_revision"] == selected["resolved_revision"]
    assert exact["content_hash"] == selected["content_hash"]
    assert exact["scope_ref"] == selected["scope_ref"]
    assert exact["grant_id"] == selected["grant_id"]
    assert stale_hash["status"] == "stale"
    assert needs_permission["status"] == "needs_permission"
    assert not_found["status"] == "not_found"
    assert invalid_hash_error.value.code == 400
    assert "HTTP_TEAM_HEART_V2" in exact["content"]
    assert "HTTP_SHARED_HEART_V1" not in exact["content"]


def test_handbook_http_unknown_fields_fail_before_domain_side_effects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    server = make_broker_server(
        "127.0.0.1",
        0,
        paths.team_root,
        token="broker-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    client = HttpTeamBrokerClient(base_url, "broker-token")
    caller = principal("gz1001", "seed-owner")
    try:
        assert client.register_owner_endpoint(
            "closed-handbook-endpoint",
            caller.user_id,
            caller.team_id,
            token="closed-handbook-secret",
        )["status"] == "ok"

        calls = {"search": 0, "read": 0, "resolve": 0}

        def forbidden_search(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            calls["search"] += 1
            return {"status": "must_not_run"}

        def forbidden_read(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            calls["read"] += 1
            return {"status": "must_not_run"}

        def forbidden_resolve(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
            calls["resolve"] += 1
            return {"status": "must_not_run"}

        handbook = server.governance_control_plane.user_handbook
        monkeypatch.setattr(handbook, "search", forbidden_search)
        monkeypatch.setattr(handbook, "read_exact", forbidden_read)
        monkeypatch.setattr(
            handbook,
            "resolve_step_components",
            forbidden_resolve,
        )
        headers = {
            "X-Shared-Context-Endpoint": "closed-handbook-endpoint",
            "X-Shared-Context-Endpoint-Token": "closed-handbook-secret",
        }
        requests = [
            (
                "/user-handbook/search",
                {
                    "query": {
                        "owner_user_id": caller.user_id,
                        "terms": ["method"],
                        "owner_id": caller.user_id,
                    },
                    "limit": 8,
                },
            ),
            (
                "/user-handbook/read-exact",
                {
                    "canonical_resource_id": "canonical-card",
                    "exact_revision": 1,
                    "expected_content_hash": "sha256:" + "a" * 64,
                    "operation": "full_text",
                    "legacy_revision": 1,
                },
            ),
            (
                "/user-handbook/resolve-step-components",
                {
                    "canonical_resource_id": "canonical-card",
                    "exact_revision": 1,
                    "expected_content_hash": "sha256:" + "a" * 64,
                    "step_key": "plan",
                    "operation": "availability",
                    "load_content": False,
                    "component_selector": "legacy",
                },
            ),
        ]
        for path, body in requests:
            with pytest.raises(HTTPError) as error:
                post_json(
                    base_url + path,
                    body,
                    token="broker-token",
                    extra_headers=headers,
                )
            assert error.value.code == 400
        assert calls == {"search": 0, "read": 0, "resolve": 0}
    finally:
        server.shutdown()
        server.server_close()


def test_sidecar_and_mcp_query_real_handbook_questions_and_one_method_step(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths, directory, _, engine, handbook = setup_handbook(tmp_path)
    owner = principal("gz1001", "seed-owner")
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="real-heart",
            owner=owner,
            local_id="local-heart",
            resource_type="user_lexicon_entry",
            title="心流",
            summary="连续、低摩擦且少切换的工作节奏。",
            content=(
                "# 心流\n\n"
                "## 人物差异\n\n这里强调跨语境的连续理解和行动路径。\n\n"
                "## 核心含义\n\n减少理解和行动中的断点。\n\n"
                "## 语境义项\n\n### 技术文档\n\n阅读结构连续且不跳跃。\n\n"
                "**语境选择信号**\n\n- 正在评价文档结构\n\n"
                "**行动翻译**\n\n- 重排章节并补足概念前置\n\n"
                "## 常见误解\n\n- 不等于长时间专注\n\n"
                "## 边界与反例\n\n- 必要风险确认不算打断\n\n"
                "## 行动翻译\n\n- 先定位阅读路径中的断点\n\n"
                "## 避免误解的澄清问题\n\n- 这里是在说哪一种工作语境？"
            ),
            anchor="心流",
            work_domain="production_collaboration",
            problem_types=["communication_friction"],
            question_types=["interpret_expression"],
        ),
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="real-unity",
            owner=owner,
            local_id="local-unity",
            resource_type="user_method_playbook",
            title="Unity 低 Bug 架构方法",
            summary="约束状态空间、隔离模块并设置分层质量门。",
            content="# Unity 低 Bug 架构\n\n约束状态空间，隔离模块边界，按层验证质量门。",
            anchor="unity low bug architecture",
            work_domain="technology",
            problem_types=["reduce_implementation_defects"],
            question_types=["apply_method"],
        ),
    )
    learning = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="real-learning",
            owner=owner,
            local_id="local-learning-real",
            resource_type="user_method_playbook",
            title="学习新框架的方法",
            summary="先技术摸底，再做计划、学习和分享。",
            content="# 学习新框架的方法\n\n先摸底，再制定学习计划，执行学习并产出分享。",
            anchor="learn new framework",
            work_domain="technology",
            problem_types=["learn_new_framework"],
            question_types=["apply_method"],
            components=method_components(),
        ),
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="real-art-tone",
            owner=owner,
            local_id="local-art-tone",
            resource_type="user_lexicon_entry",
            title="舒适的美术调性",
            summary="低饱和色彩、克制动效和清晰层级。",
            content=(
                "# 舒适的美术调性\n\n"
                "观察低饱和色彩、克制动效、清晰层级和适中的信息密度。"
            ),
            anchor="舒适的美术调性",
            work_domain="art",
            problem_types=["align_art_direction"],
            question_types=["interpret_expression"],
        ),
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="real-research",
            owner=owner,
            local_id="local-research",
            resource_type="user_method_playbook",
            title="横向与纵向调研方法",
            summary="横向比较候选方案，纵向检查历史演进与约束。",
            content=(
                "# 横向与纵向调研方法\n\n"
                "先横向比较候选方案，再纵向检查历史演进、约束和失败原因。"
            ),
            anchor="horizontal vertical research",
            work_domain="technology",
            problem_types=["research_new_feature"],
            question_types=["apply_method"],
        ),
    )
    process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="real-collaboration",
            owner=owner,
            local_id="local-collaboration",
            resource_type="user_collaboration_protocol",
            title="协作评审方式",
            summary="先给目标、约束和证据，再集中确认分歧与完成标准。",
            content=(
                "# 协作评审方式\n\n"
                "先说明目标、约束和证据，再集中确认分歧、风险与完成标准。"
            ),
            anchor="collaboration review protocol",
            work_domain="production_collaboration",
            problem_types=["review_with_owner"],
            question_types=["collaborate_with"],
        ),
    )
    handbook.maintenance_rebuild_if_needed()

    server = make_broker_server("127.0.0.1", 0, paths.team_root, token="broker-token")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    owner_home = tmp_path / "mcp-owner-home"
    monkeypatch.setenv("SHARED_CONTEXT_BROKER_URL", f"http://127.0.0.1:{server.server_port}")
    monkeypatch.setenv("SHARED_CONTEXT_BROKER_TOKEN", "broker-token")
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(owner_home))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(paths.team_root))
    try:
        setup = LocalSidecar(owner_home, paths.team_root).setup_identity(
            owner.user_id,
            team_id=owner.team_id,
        )
        assert setup["status"] == "ready"
        def call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            return call_fastmcp_tool(name, arguments)

        heart = call(
            "search_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "interpret_expression",
                "text": "小张说心流是什么意思？",
            },
        )
        heart_interpretation = call(
            "consume_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "interpret_expression",
                "text": "他说这个技术文档没有心流，我应该怎么改？",
                "terms": ["心流"],
            },
        )
        unity = call(
            "search_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "apply_method",
                "text": "他怎样设计 Unity 架构来减少 Bug？",
            },
        )
        learning_search = call(
            "search_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "apply_method",
                "text": "我想照着他的技术学习方法学一个新框架。",
                "problem_types": ["learn_new_framework"],
            },
        )
        art_tone = call(
            "search_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "interpret_expression",
                "text": "他说舒适的美术调性，具体看什么？",
            },
        )
        research = call(
            "search_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "apply_method",
                "text": "他做功能前怎样进行横向和纵向调研？",
            },
        )
        collaboration = call(
            "search_user_handbook_tool",
            {
                "owner_user_id": owner.user_id,
                "question_type": "collaborate_with",
                "text": "和他做方案评审时怎样沟通和确认？",
            },
        )
        learning_card = next(
            item
            for item in learning_search["results"]
            if item["canonical_resource_id"] == learning["canonical_resource_id"]
        )
        exact = call(
            "read_user_handbook_card_tool",
            {
                "handbook_read_selector": learning_card[
                    "handbook_read_selector"
                ],
                "operation": "full_text",
            },
        )
        plan = call(
            "resolve_user_handbook_step_components_tool",
            {
                "handbook_read_selector": learning_card[
                    "handbook_read_selector"
                ],
                "step_key": "plan",
                "operation": "availability",
            },
        )
    finally:
        server.shutdown()
        server.server_close()

    assert heart["status"] == "ok"
    assert heart["results"][0]["resource_type"] == "user_lexicon_entry"
    assert heart_interpretation["status"] == "ok"
    assert heart_interpretation["answer"]["selected_contexts"] == [
        "技术文档"
    ]
    assert heart_interpretation["selected_card"][
        "handbook_read_selector"
    ]["source"] == "central"
    assert heart_interpretation["raw_card_body_returned"] is False
    assert unity["status"] == "ok"
    assert unity["results"][0]["resource_type"] == "user_method_playbook"
    assert art_tone["status"] == "ok"
    assert art_tone["results"][0]["title"] == "舒适的美术调性"
    assert research["status"] == "ok"
    assert research["results"][0]["title"] == "横向与纵向调研方法"
    assert collaboration["status"] == "ok"
    assert collaboration["results"][0]["resource_type"] == (
        "user_collaboration_protocol"
    )
    assert exact["status"] == "readable_now"
    assert "制定学习计划" in exact["content"]
    assert plan["status"] == "ok"
    assert plan["lazy_step_only"] is True
    assert [item["step_key"] for item in plan["components"]] == ["plan"]
    assert plan["components"][0]["availability_state"] == "missing"


@pytest.mark.parametrize(
    ("field", "wrong_value"),
    [
        ("canonical_resource_id", "canonical_other"),
        ("exact_revision", 2),
        ("resolved_revision", 2),
        ("content_hash", "sha256:" + "b" * 64),
        ("scope_ref", "project:other"),
        ("grant_id", "grant_other"),
        ("operation", "summary"),
    ],
)
def test_sidecar_handbook_exact_read_rejects_every_selector_echo_mismatch(
    tmp_path: Path,
    field: str,
    wrong_value: Any,
) -> None:
    canonical_id = "canonical_handbook"
    content_hash = "sha256:" + "a" * 64
    scope_ref = "project:alpha"
    grant_id = "grant_alpha"

    class ForgedHandbookClient:
        def read_user_handbook_card(self, request: dict[str, Any]) -> dict[str, Any]:
            result = {
                "status": "readable_now",
                "canonical_resource_id": request["canonical_resource_id"],
                "exact_revision": request["exact_revision"],
                "resolved_revision": request["exact_revision"],
                "content_hash": request["expected_content_hash"],
                "scope_ref": request["scope_ref"],
                "grant_id": request["grant_id"],
                "operation": request["operation"],
                "owner_user_id": "gz1001",
                "content": "FORGED_CONTENT_MUST_NOT_ESCAPE",
            }
            result[field] = wrong_value
            return result

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team-a")
    sidecar.team = ForgedHandbookClient()

    result = sidecar.read_user_handbook_card(
        {
            "selector_version": "user_handbook_read_selector.v1",
            "source": "central",
            "owner_user_id": "gz1001",
            "canonical_resource_id": canonical_id,
            "exact_revision": 1,
            "expected_content_hash": content_hash,
            "scope_ref": scope_ref,
            "grant_id": grant_id,
        },
    )

    assert result["status"] == "needs_permission"
    assert result["reason"] == "handbook_exact_selector_mismatch"
    assert "content" not in result


def test_sidecar_handbook_keeps_local_results_and_marks_central_freshness_partial(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team-a")
    content_hash = "sha256:" + "d" * 64
    selector = {
        "selector_version": "user_handbook_read_selector.v1",
        "source": "local",
        "owner_user_id": "gz1001",
        "local_resource_id": "local-method",
        "local_revision": 2,
        "local_content_hash": content_hash,
    }
    monkeypatch.setattr(
        sidecar.local_user_handbook,
        "search",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "reason": "",
            "retryable": False,
            "results": [
                {
                    "candidate_ref_id": "local:local-method:2",
                    "owner_user_id": "gz1001",
                    "resource_type": "user_method_playbook",
                    "title": "Local Method",
                    "summary": "A locally current method.",
                    "local_resource_id": "local-method",
                    "local_revision": 2,
                    "local_content_hash": content_hash,
                    "binding_status": "bound",
                    "maintenance_state": "clean",
                    "canonical_base": {
                        "canonical_resource_id": "canonical-method",
                        "exact_revision": 2,
                        "expected_content_hash": content_hash,
                    },
                    "handbook_read_selector": selector,
                    "rank_score": 10,
                }
            ],
            "count": 1,
            "candidate_scan_budget": 256,
            "candidate_scanned": 1,
            "truncated": False,
            "index_kind": "local_user_handbook_index.v6",
            "catalog_version": "local-v2",
        },
    )

    class OfflineCentral:
        @staticmethod
        def search_user_handbook(*_args, **_kwargs):
            return {
                "status": "broker_unavailable",
                "reason": "central_transport_unavailable",
                "retryable": True,
                "results": [],
                "count": 0,
                "candidate_scan_budget": 0,
                "candidate_scanned": 0,
                "truncated": False,
                "index_kind": "",
                "catalog_version": "",
            }

    sidecar.team = OfflineCentral()
    result = sidecar.search_user_handbook(
        "gz1001",
        text="how is this method used",
    )

    assert result["status"] == "partial"
    assert result["retryable"] is True
    assert result["partial_reasons"] == [
        "central_transport_unavailable"
    ]
    assert result["sources"]["local"]["status"] == "ok"
    assert result["sources"]["central"]["status"] == "broker_unavailable"
    assert result["count"] == 1
    candidate = result["results"][0]
    assert candidate["local_resource_id"] == "local-method"
    assert candidate["central_freshness_unverified"] is True
    assert candidate["canonical_freshness_unverified"] is True
    assert candidate["central_freshness_reason"] == (
        "central_transport_unavailable"
    )


@pytest.mark.parametrize(
    "domain_status",
    ["needs_permission", "stale", "not_found"],
)
def test_sidecar_handbook_preserves_central_domain_read_failures(
    tmp_path: Path,
    domain_status: str,
) -> None:
    class DomainCentral:
        @staticmethod
        def read_user_handbook_card(_request):
            return {
                "status": domain_status,
                "reason": f"handbook_{domain_status}",
            }

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team-a")
    sidecar.team = DomainCentral()
    result = sidecar.read_user_handbook_card(
        {
            "selector_version": "user_handbook_read_selector.v1",
            "source": "central",
            "owner_user_id": "gz1002",
            "canonical_resource_id": "canonical-handbook",
            "exact_revision": 1,
            "expected_content_hash": "sha256:" + "e" * 64,
            "scope_ref": "project:alpha",
            "grant_id": "grant-alpha",
        }
    )

    assert result["status"] == domain_status
    assert result["reason"] == f"handbook_{domain_status}"
    assert result["handbook_read_selector"]["source"] == "central"


@pytest.mark.parametrize(
    ("scope_ref", "grant_id"),
    [("project:alpha", ""), ("", "grant_alpha")],
)
def test_sidecar_handbook_exact_read_requires_scope_grant_pair(
    tmp_path: Path,
    scope_ref: str,
    grant_id: str,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    with pytest.raises(
        ValueError,
        match="user_handbook_read_selector_scope_grant_invalid",
    ):
        sidecar.read_user_handbook_card(
            {
                "selector_version": "user_handbook_read_selector.v1",
                "source": "central",
                "owner_user_id": "gz1001",
                "canonical_resource_id": "canonical_handbook",
                "exact_revision": 1,
                "expected_content_hash": "sha256:" + "a" * 64,
                "scope_ref": scope_ref,
                "grant_id": grant_id,
            },
        )
