from __future__ import annotations

from pathlib import Path

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetValidationError,
    _generated_search_lexical_terms,
    _generated_search_sqlite_bytes,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.paths import ContextPaths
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


def test_generated_search_rejects_unbounded_query_terms() -> None:
    with pytest.raises(
        GeneratedAssetValidationError,
        match="generated_search_query_term_limit_exceeded",
    ):
        _generated_search_lexical_terms(
            " ".join(f"term{index}" for index in range(25))
        )
