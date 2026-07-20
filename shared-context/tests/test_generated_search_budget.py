from __future__ import annotations

from pathlib import Path

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetValidationError,
    _generated_search_lexical_terms,
    _generated_search_sqlite_bytes,
)
from shared_context.central.commit_coordinator import (
    CommitObject,
    CommitPlan,
    compute_generation_digest,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
import pytest


def test_generated_postings_apply_owner_partition_and_fixed_candidate_budget(
    tmp_path: Path,
) -> None:
    documents = [
        {
            "canonical_resource_id": f"canonical_{index:04d}",
            "route_scope": "design_thinking",
            "subject": f"Workflow design {index}",
            "summary": "bounded workflow search",
            "acl_partition": {
                "kind": "owner_private",
                "owner_user_id": "u1",
            },
            "publication_grants": {},
        }
        for index in range(300)
    ]
    index_path = tmp_path / "postings.sqlite3"
    index_path.write_bytes(
        _generated_search_sqlite_bytes(
            route_scope="design_thinking",
            generation_id="generation_budget",
            documents=documents,
        )
    )
    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    repository.coordinator.resolve_committed_target = (  # type: ignore[method-assign]
        lambda _target: index_path
    )

    owner = repository._generated_search_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_budget",
        principal=AuthenticatedPrincipal("u1", "e1", "team"),
        posting_terms=["workflow"],
        limit=256,
    )
    outsider = repository._generated_search_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_budget",
        principal=AuthenticatedPrincipal("u2", "e2", "team"),
        posting_terms=["workflow"],
        limit=256,
    )

    assert len(owner["canonical_resource_ids"]) == 256
    assert owner["candidate_total_hint"] == 300
    assert owner["truncated"] is True
    assert outsider == {
        "canonical_resource_ids": [],
        "candidate_total_hint": 0,
        "truncated": False,
    }


def test_exact_scope_search_does_not_spend_budget_on_owner_private_assets(
    tmp_path: Path,
) -> None:
    documents = [
        {
            "canonical_resource_id": f"canonical_owner_{index:04d}",
            "route_scope": "design_thinking",
            "subject": f"Workflow design {index}",
            "summary": "bounded workflow search",
            "acl_partition": {
                "kind": "owner_private",
                "owner_user_id": "u1",
            },
            "publication_grants": {},
        }
        for index in range(300)
    ]
    documents.append(
        {
            "canonical_resource_id": "zz_shared_scope_result",
            "route_scope": "design_thinking",
            "subject": "Workflow shared scope result",
            "summary": "bounded workflow search",
            "acl_partition": {"kind": "project", "scope_ref": "scope-a"},
            "publication_grants": {
                "grant-a": {
                    "scope_ref": "scope-a",
                    "acl_version": 1,
                    "scope_lifecycle_epoch": 1,
                    "state": "active",
                    "access_principals": ["user:u1"],
                }
            },
        }
    )
    index_path = tmp_path / "scoped-postings.sqlite3"
    index_path.write_bytes(
        _generated_search_sqlite_bytes(
            route_scope="design_thinking",
            generation_id="generation_scoped_budget",
            documents=documents,
        )
    )

    class ScopeDirectory:
        @staticmethod
        def collect_authorized_governed_scopes(*_args, **_kwargs):
            return {
                "items": [
                    {
                        "scope_ref": "scope-a",
                        "acl_version": 1,
                        "lifecycle_epoch": 1,
                    }
                ]
            }

    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team"),
        scope_directory=ScopeDirectory(),  # type: ignore[arg-type]
    )
    repository.coordinator.resolve_committed_target = (  # type: ignore[method-assign]
        lambda _target: index_path
    )

    result = repository._generated_search_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_scoped_budget",
        principal=AuthenticatedPrincipal("u1", "e1", "team"),
        posting_terms=["workflow"],
        limit=256,
        required_governed_scope_refs=["scope-a"],
    )

    assert result == {
        "canonical_resource_ids": ["zz_shared_scope_result"],
        "candidate_total_hint": 1,
        "truncated": False,
    }


def test_current_scope_partition_excludes_stale_acl_lifecycle_before_budget(
    tmp_path: Path,
) -> None:
    stale_documents = [
        {
            "canonical_resource_id": f"stale_{index:04d}",
            "route_scope": "design_thinking",
            "subject": "versioned scope workflow",
            "summary": "stale authority must not consume recall",
            "acl_partition": {"kind": "project", "scope_ref": "scope-a"},
            "publication_grants": {
                "grant-old": {
                    "scope_ref": "scope-a",
                    "acl_version": 1,
                    "scope_lifecycle_epoch": 1,
                    "state": "active",
                    "access_principals": ["user:u1"],
                }
            },
        }
        for index in range(300)
    ]
    current = {
        "canonical_resource_id": "zz_current_scope_result",
        "route_scope": "design_thinking",
        "subject": "versioned scope workflow",
        "summary": "current authority remains recallable",
        "acl_partition": {"kind": "project", "scope_ref": "scope-a"},
        "publication_grants": {
            "grant-current": {
                "scope_ref": "scope-a",
                "acl_version": 2,
                "scope_lifecycle_epoch": 3,
                "state": "active",
                "access_principals": ["user:u1"],
            }
        },
    }
    index_path = tmp_path / "versioned-scope-postings.sqlite3"
    index_path.write_bytes(
        _generated_search_sqlite_bytes(
            route_scope="design_thinking",
            generation_id="generation_versioned_scope",
            documents=[*stale_documents, current],
        )
    )

    class ScopeDirectory:
        @staticmethod
        def collect_authorized_governed_scopes(*_args, **_kwargs):
            return {
                "items": [
                    {
                        "scope_ref": "scope-a",
                        "acl_version": 2,
                        "lifecycle_epoch": 3,
                    }
                ]
            }

    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team"),
        scope_directory=ScopeDirectory(),  # type: ignore[arg-type]
    )
    repository.coordinator.resolve_committed_target = (  # type: ignore[method-assign]
        lambda _target: index_path
    )

    recalled = repository._generated_search_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_versioned_scope",
        principal=AuthenticatedPrincipal("u1", "e1", "team"),
        posting_terms=["workflow"],
        limit=256,
        required_governed_scope_refs=["scope-a"],
    )

    assert recalled == {
        "canonical_resource_ids": ["zz_current_scope_result"],
        "candidate_total_hint": 1,
        "truncated": False,
    }


def test_standalone_contributor_scope_hint_cannot_bypass_member_partition(
    tmp_path: Path,
) -> None:
    index_path = tmp_path / "contributor-scope-postings.sqlite3"
    index_path.write_bytes(
        _generated_search_sqlite_bytes(
            route_scope="design_thinking",
            generation_id="generation_contributor_scope",
            documents=[
                {
                    "canonical_resource_id": "canonical_shared",
                    "route_scope": "design_thinking",
                    "subject": "Shared design",
                    "summary": "contributor bounded recall",
                    "contributor_user_ids": ["contributor"],
                    "acl_partition": {
                        "kind": "project",
                        "scope_ref": "scope-a",
                    },
                    "publication_grants": {
                        "grant-a": {
                            "scope_ref": "scope-a",
                            "acl_version": 1,
                            "scope_lifecycle_epoch": 1,
                            "state": "active",
                            "access_principals": ["user:actual-member"],
                        }
                    },
                    "updated_at": "2026-07-16T00:00:00+08:00",
                }
            ],
        )
    )
    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    repository.coordinator.resolve_committed_target = (  # type: ignore[method-assign]
        lambda _target: index_path
    )

    forged = repository._generated_contributor_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_contributor_scope",
        principal=AuthenticatedPrincipal("attacker", "e1", "team"),
        contributor_user_id="contributor",
        limit=256,
        required_governed_scope_refs=["scope-a"],
    )

    assert forged == {
        "canonical_resource_ids": [],
        "candidate_total_hint": 0,
        "truncated": False,
    }


def test_generated_search_rejects_unbounded_query_terms() -> None:
    with pytest.raises(
        GeneratedAssetValidationError,
        match="generated_search_query_term_limit_exceeded",
    ):
        _generated_search_lexical_terms(
            " ".join(f"term{index}" for index in range(25))
        )


def test_materialized_generated_source_without_v6_generation_is_unavailable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    monkeypatch.setattr(
        repository,
        "_generated_search_source_materialized",
        lambda _route_scope: True,
    )

    result = repository.search_resources(
        AuthenticatedPrincipal("u1", "e1", "team"),
        query="workflow",
    )
    meta = repository.search_meta(
        AuthenticatedPrincipal("u1", "e1", "team")
    )

    assert result["status"] == "index_unavailable"
    assert result["retryable"] is True
    assert result["candidate_scanned"] == 0
    assert result["index_kind"] == "generated_route_search.v9"
    assert meta["status"] == "index_unavailable"
    assert meta["retryable"] is True
    assert meta["index_kind"] == "generated_route_search.v9"


def test_generated_search_rejects_one_oversized_term_before_ngram_expansion() -> None:
    with pytest.raises(
        GeneratedAssetValidationError,
        match="generated_search_query_character_limit_exceeded",
    ):
        _generated_search_lexical_terms("设" * 2_001)


def test_generated_contributor_recall_is_target_specific_recent_first_and_bounded(
    tmp_path: Path,
) -> None:
    documents = [
        {
            "canonical_resource_id": f"canonical_{index:04d}",
            "route_scope": "design_thinking",
            "subject": f"Design {index}",
            "summary": "contributor bounded recall",
            "contributor_user_ids": [
                "gz1001" if index < 300 else "gz1999"
            ],
            "acl_partition": {
                "kind": "project",
                "scope_ref": "scope-a",
            },
            "publication_grants": {
                "grant-a": {
                    "scope_ref": "scope-a",
                    "acl_version": 1,
                    "scope_lifecycle_epoch": 1,
                    "state": "active",
                    "access_principals": ["user:gz2001"],
                }
            },
            "updated_at": f"2026-07-15T10:{index // 60:02d}:{index % 60:02d}+08:00",
        }
        for index in range(320)
    ]
    index_path = tmp_path / "contributor-postings.sqlite3"
    index_path.write_bytes(
        _generated_search_sqlite_bytes(
            route_scope="design_thinking",
            generation_id="generation_contributor_budget",
            documents=documents,
        )
    )
    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    repository.coordinator.resolve_committed_target = (  # type: ignore[method-assign]
        lambda _target: index_path
    )
    principal = AuthenticatedPrincipal("gz2001", "endpoint", "team")

    recent = repository._generated_contributor_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_contributor_budget",
        principal=principal,
        contributor_user_id="gz1001",
        limit=20,
    )
    sparse = repository._generated_contributor_candidate_ids(
        route_scope="design_thinking",
        generation_id="generation_contributor_budget",
        principal=principal,
        contributor_user_id="gz1999",
        limit=20,
    )

    assert recent["canonical_resource_ids"] == [
        f"canonical_{index:04d}" for index in range(299, 279, -1)
    ]
    assert recent["truncated"] is True
    assert sparse["canonical_resource_ids"] == [
        f"canonical_{index:04d}" for index in range(319, 299, -1)
    ]
    assert sparse["truncated"] is False


def test_generated_search_retains_only_active_and_two_previous_generations(
    tmp_path: Path,
) -> None:
    repository = CentralGeneratedAssetRepository(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    generation_ids = [
        f"generation_{index:032x}"
        for index in range(1, 5)
    ]
    previous = ""
    previous_pointer_hash = ""
    for index, generation_id in enumerate(generation_ids, start=1):
        generation_object = CommitObject.from_json(
            repository._search_generation_target(
                "design_thinking",
                generation_id,
            ),
            {
                "generation_id": generation_id,
                "base_generation_id": previous,
            },
            role="search_generation",
            immutable=True,
        )
        pointer_object = CommitObject.from_json(
            repository._search_pointer_target("design_thinking"),
            {
                "index_schema_version": "generated_route_search.v9",
                "generation_id": generation_id,
                "base_generation_id": previous,
                "route_scope": "design_thinking",
            },
            role="control",
            expected_content_hash=previous_pointer_hash,
        )
        search_generation = {
            "generation_id": generation_id,
            "base_generation_id": previous,
            "digest": compute_generation_digest([generation_object]),
        }
        repository.coordinator.execute(
            CommitPlan(
                commit_id=f"generation-retention-{index}",
                proposal_id=f"generation-retention-proposal-{index}",
                proposal_payload_hash=sha256_text(
                    f"generation-retention-{index}"
                ),
                objects=(generation_object, pointer_object),
                receipt_payload={"outcome": "completed"},
                search_generation=search_generation,
                metadata={"route_scope": "design_thinking"},
            )
        )
        previous = generation_id
        previous_pointer_hash = pointer_object.content_hash

    stale_prune = repository._prune_search_generations(
        "design_thinking",
        active_generation_id=generation_ids[-2],
    )
    assert stale_prune["skipped"] is True
    assert repository.coordinator.resolve_committed_target(
        repository._search_generation_target(
            "design_thinking",
            generation_ids[-1],
        )
    ).is_file()

    pruned = repository._prune_search_generations(
        "design_thinking",
        active_generation_id=generation_ids[-1],
    )

    assert pruned["removed_target_count"] == 1
    with pytest.raises(FileNotFoundError):
        repository.coordinator.resolve_committed_target(
            repository._search_generation_target(
                "design_thinking",
                generation_ids[0],
            )
        )
    for generation_id in generation_ids[1:]:
        assert repository.coordinator.resolve_committed_target(
            repository._search_generation_target(
                "design_thinking",
                generation_id,
            )
        ).is_file()
