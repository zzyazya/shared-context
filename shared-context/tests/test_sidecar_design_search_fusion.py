from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.plugin.sidecar import (
    LocalSidecar,
    context_pack_load_state,
    exact_local_canonical_pack_suppressions,
    merge_candidate_payloads,
)
from shared_context.plugin.generated_assets import CanonicalBinding


def test_context_pack_load_state_never_conflates_remote_body_and_local_path() -> None:
    local = context_pack_load_state(
        {
            "loaded_resources": [],
            "local_file_references": [{"resource_id": "aview_local"}],
            "skipped_resources": [],
        }
    )
    assert local == {
        "load_status": "local_read_required",
        "remote_content_loaded_count": 0,
        "local_file_read_required_count": 1,
        "skipped_resource_count": 0,
        "remote_content_loaded": False,
        "local_read_required": True,
    }

    remote = context_pack_load_state(
        {
            "loaded_resources": [{"resource_id": "cview_remote"}],
            "local_file_references": [],
            "skipped_resources": [],
        }
    )
    assert remote == {
        "load_status": "loaded_remote",
        "remote_content_loaded_count": 1,
        "local_file_read_required_count": 0,
        "skipped_resource_count": 0,
        "remote_content_loaded": True,
        "local_read_required": False,
    }


def test_rank_fusion_preserves_central_order_without_confidence() -> None:
    central = [
        {"resource_id": "canonical_a", "title": "A"},
        {"resource_id": "canonical_b", "title": "B"},
    ]
    local = [
        {
            "resource_id": "local_c",
            "title": "C",
            "confidence": 99.0,
        }
    ]

    merged = merge_candidate_payloads(local, central, 10)

    ids = [item["resource_id"] for item in merged]
    assert ids.index("canonical_a") < ids.index("canonical_b")
    assert all(item["rank_score"] > 0 for item in merged)
    assert merged[0]["rank_sources"] == [
        {"source": "central", "rank": 1}
    ]


def test_design_search_folds_current_spec_and_evolution_by_object() -> None:
    central = [
        {
            "resource_id": "cview_spec",
            "resource_type": "design_artifact",
            "design_object_key": "shared-context-architecture",
            "title": "Shared Context Architecture current spec",
            "exact_selector": {"scope_ref": "project:shared-context"},
        },
        {
            "resource_id": "canonical_evolution",
            "resource_type": "design_evolution",
            "design_object_key": "shared-context-architecture",
            "title": "Shared Context Architecture evolution",
            "exact_selector": {"scope_ref": "project:shared-context"},
        },
        {
            "resource_id": "local_evolution",
            "resource_type": "design_evolution",
            "design_object_key": "shared-context-architecture",
            "title": "Local evolution projection",
            "exact_selector": {"scope_ref": "project:shared-context"},
        },
        {
            "resource_id": "canonical_broker",
            "resource_type": "design_evolution",
            "design_object_key": "shared-context-team-broker",
            "title": "Team Broker",
            "exact_selector": {"scope_ref": "project:shared-context"},
        },
    ]

    merged = merge_candidate_payloads([], central, 10)

    assert [item["resource_id"] for item in merged] == [
        "cview_spec",
        "canonical_broker",
    ]
    architecture = merged[0]
    assert architecture["design_resource_group"] == {
        "design_object_key": "shared-context-architecture",
        "resource_count": 3,
        "primary_selection": "query_rank_primary",
        "primary_resource_type": "design_artifact",
        "includes_current_spec": True,
        "includes_evolution": True,
    }
    assert [
        item["resource_id"]
        for item in architecture["related_design_resources"]
    ] == ["canonical_evolution", "local_evolution"]


def test_design_search_folds_real_central_metadata_projections() -> None:
    central = [
        {
            "resource_id": "cview_spec",
            "resource_type": "design_artifact",
            "title": "Shared Context current spec",
            "source": {
                "metadata": {
                    "route_scope": "design_thinking",
                    "design_object_key": "shared-context-architecture",
                    "canonical_name": "Shared Context Architecture",
                    "object_aliases": ["SC Architecture"],
                    "object_level": "Architecture",
                    "governed_scope_ref": "project:shared-context",
                    "applicable_modules": ["assist-runtime"],
                    "central_applicability": ["Assist runtime design"],
                    "central_anti_applicability": ["Unrelated products"],
                }
            },
            "exact_selector": {"scope_ref": "project:shared-context"},
        },
        {
            "resource_id": "canonical_evolution",
            "resource_type": "design_evolution",
            "title": "Shared Context evolution",
            "source": {
                "metadata": {
                    "route_scope": "design_thinking",
                    "design_object_key": "shared-context-architecture",
                    "canonical_name": "Shared Context Architecture",
                    "object_aliases": ["SC Architecture"],
                    "object_level": "Architecture",
                    "governed_scope_ref": "project:shared-context",
                    "applicable_modules": ["assist-runtime"],
                    "central_applicability": ["Assist runtime design"],
                    "central_anti_applicability": ["Unrelated products"],
                }
            },
            "exact_selector": {"scope_ref": "project:shared-context"},
        },
    ]

    merged = merge_candidate_payloads([], central, 10)

    assert [item["resource_id"] for item in merged] == ["cview_spec"]
    assert merged[0]["design_object_key"] == "shared-context-architecture"
    assert merged[0]["object_level"] == "Architecture"
    assert merged[0]["governed_scope_ref"] == "project:shared-context"
    assert merged[0]["related_design_resources"][0][
        "design_object_key"
    ] == "shared-context-architecture"
    related = merged[0]["related_design_resources"][0]
    assert related["route_scope"] == "design_thinking"
    assert related["object_aliases"] == ["SC Architecture"]
    assert related["applicable_modules"] == ["assist-runtime"]
    assert related["central_applicability"] == [
        "Assist runtime design"
    ]
    assert related["central_anti_applicability"] == [
        "Unrelated products"
    ]


class BoundGeneratedRepository:
    def get_canonical_binding(
        self,
        route_scope: str,
        local_resource_id: str,
    ) -> CanonicalBinding:
        assert route_scope == "design_thinking"
        assert local_resource_id == "local_evolution"
        return CanonicalBinding(
            route_scope=route_scope,
            local_resource_id=local_resource_id,
            binding_status="bound",
            canonical_resource_id="canonical_evolution",
            accepted_canonical_revision=3,
            accepted_canonical_content_hash="sha256:" + "a" * 64,
        )


def test_bound_local_and_canonical_evolution_fold_to_canonical_primary() -> None:
    local = [
        {
            "resource_id": "local_evolution",
            "resource_type": "design_evolution",
            "design_object_key": "old-key-before-artifact",
            "title": "Local projection",
            "source": {
                "metadata": {
                    "revision_ref": {"local_revision": 4},
                }
            },
        }
    ]
    central = [
        {
            "resource_id": "canonical_evolution",
            "resource_type": "design_evolution",
            "design_object_key": "artifact-authoritative-key",
            "title": "Canonical evolution",
            "exact_selector": {
                "selector_version": "exact_resource_selector.v1",
                "plane": "generated",
                "resource_id": "canonical_evolution",
                "canonical_resource_id": "canonical_evolution",
                "canonical_revision": 3,
                "content_digest": "sha256:" + "a" * 64,
                "scope_ref": "project:shared-context",
                "grant_id": "grant-a",
            },
        }
    ]

    merged = merge_candidate_payloads(
        local,
        central,
        10,
        local_generated_repository=BoundGeneratedRepository(),  # type: ignore[arg-type]
    )

    assert [item["resource_id"] for item in merged] == [
        "canonical_evolution"
    ]
    assert merged[0]["design_object_key"] == (
        "artifact-authoritative-key"
    )
    assert merged[0]["rank_sources"] == [
        {"source": "central", "rank": 1},
        {"source": "local", "rank": 1},
    ]
    assert merged[0]["local_generated_projection"] == {
        "resource_id": "local_evolution",
        "local_revision": 4,
        "binding_status": "bound",
        "canonical_resource_id": "canonical_evolution",
    }


class ExactArtifactRegistry:
    def __init__(self, *, digest: str = "sha256:exact") -> None:
        self.digest = digest
        self.bulk_calls = 0
        self.member_bulk_calls = 0

    def get_canonical_view_binding(self, artifact_view_id: str):
        assert artifact_view_id == "aview_exact"
        return {
            "artifact_view_id": "aview_exact",
            "artifact_view_revision": 3,
            "accepted_local_record_revision": 5,
            "canonical_resource_id": "cart_exact",
            "canonical_view_id": "cview_exact",
            "canonical_record_revision": 7,
            "canonical_view_revision": 9,
            "canonical_content_digest": self.digest,
            "view_scope_ref": "project:workspace-a",
            "status": "bound",
        }

    def get_route_view(self, artifact_view_id: str):
        assert artifact_view_id == "aview_exact"
        return {
            "artifact_view_id": "aview_exact",
            "view_revision": 3,
            "source_record_revision": 5,
            "full_content_digest": self.digest,
            "lifecycle_status": "active",
        }

    def get_exact_canonical_view_bindings(self, artifact_view_ids: list[str]):
        self.bulk_calls += 1
        if "aview_exact" not in artifact_view_ids:
            return {}
        binding = self.get_canonical_view_binding("aview_exact")
        binding.update(
            {
                "local_view_revision": 3,
                "local_source_record_revision": 5,
                "local_content_digest": self.digest,
                "local_view_lifecycle_status": "active",
            }
        )
        return {"aview_exact": binding}

    def get_exact_local_bindings_by_canonical_view_ids(
        self,
        canonical_view_ids: list[str],
    ):
        self.member_bulk_calls += 1
        if "cview_exact" not in canonical_view_ids:
            return {}
        binding = self.get_canonical_view_binding("aview_exact")
        binding.update(
            {
                "local_view_revision": 3,
                "local_source_record_revision": 5,
                "local_content_digest": self.digest,
                "local_view_lifecycle_status": "active",
            }
        )
        return {"cview_exact": binding}


def test_assist_does_not_double_count_a_local_mirror_as_independent_relevance():
    central = [
        {"resource_id": "cview_review", "title": "AI code review"},
        {
            "resource_id": "cview_exact",
            "title": "Skill directory",
            "exact_selector": {
                "plane": "artifact",
                "resource_id": "cview_exact",
                "canonical_resource_id": "cart_exact",
                "canonical_view_id": "cview_exact",
                "canonical_record_revision": 7,
                "canonical_view_revision": 9,
                "content_digest": "sha256:exact",
                "scope_ref": "project:workspace-a",
            },
        },
    ]
    merged = merge_candidate_payloads(
        [{"resource_id": "aview_exact", "title": "Skill directory"}],
        central,
        10,
        local_artifact_registry=ExactArtifactRegistry(),
        prefer_canonical_artifacts=True,
    )
    assert merged[0]["resource_id"] == "cview_review"
    assert merged[1]["rank_score"] == pytest.approx(round(1 / 61, 12))
    assert merged[1]["rank_sources"] == [
        {"source": "central", "rank": 2},
        {"source": "local", "rank": 1},
    ]


@pytest.mark.parametrize("prefer_canonical", [False, True])
def test_exact_route1_local_and_canonical_candidates_fuse_to_local_primary(
    prefer_canonical: bool,
) -> None:
    local = [
        {
            "resource_id": "aview_exact",
            "artifact_view_id": "aview_exact",
            "local_artifact_id": "lart_exact",
            "title": "Local title",
            "summary": "local summary",
            "risk_flags": [],
        }
    ]
    central = [
        {
            "resource_id": "cview_exact",
            "title": "Central title",
            "recommend_reason": "central steward match",
            "source": {
                "metadata": {
                    "central_directory_class": "project-rules",
                    "central_risk_flags": ["contains_commands"],
                    "central_applicability": ["workspace-a"],
                    "central_anti_applicability": ["other workspace"],
                }
            },
            "content_index": {
                "summary": "central governed summary",
                "tags": ["governed"],
                "intents": ["load rules"],
            },
            "exact_selector": {
                "selector_version": "exact_resource_selector.v1",
                "plane": "artifact",
                "resource_id": "cview_exact",
                "canonical_resource_id": "cart_exact",
                "canonical_view_id": "cview_exact",
                "canonical_record_revision": 7,
                "canonical_view_revision": 9,
                "content_digest": "sha256:exact",
                "scope_ref": "project:workspace-a",
            },
        }
    ]

    registry = ExactArtifactRegistry()
    merged = merge_candidate_payloads(
        local,
        central,
        10,
        local_artifact_registry=registry,  # type: ignore[arg-type]
        prefer_canonical_artifacts=prefer_canonical,
    )

    assert len(merged) == 1
    candidate = merged[0]
    if prefer_canonical:
        assert candidate["resource_id"] == "cview_exact"
        assert candidate["exact_selector"] == central[0]["exact_selector"]
        assert candidate["content_index"]["summary"] == "central governed summary"
    else:
        assert candidate["resource_id"] == "aview_exact"
        assert candidate["summary"] == "central governed summary"
        assert candidate["candidate_identity"] == (
            "exact_local_artifact_with_canonical_governance"
        )
        assert "central_read_fallback" not in candidate
        assert candidate["canonical_governance"]["canonical_view_id"] == (
            "cview_exact"
        )
        assert "exact_selector" not in candidate
    assert candidate["rank_sources"] == [
        {"source": "central", "rank": 1},
        {"source": "local", "rank": 1},
    ]
    assert registry.bulk_calls == 1


@pytest.mark.parametrize("prefer_canonical", [False, True])
def test_stale_route1_binding_does_not_fuse_candidates(
    prefer_canonical: bool,
) -> None:
    local = [
        {
            "resource_id": "aview_exact",
            "artifact_view_id": "aview_exact",
        }
    ]
    central = [
        {
            "resource_id": "cview_exact",
            "exact_selector": {
                "plane": "artifact",
                "resource_id": "cview_exact",
                "canonical_resource_id": "cart_exact",
                "canonical_view_id": "cview_exact",
                "canonical_record_revision": 7,
                "canonical_view_revision": 9,
                "content_digest": "sha256:newer",
                "scope_ref": "project:workspace-a",
            },
        }
    ]

    merged = merge_candidate_payloads(
        local,
        central,
        10,
        local_artifact_registry=ExactArtifactRegistry(),  # type: ignore[arg-type]
        prefer_canonical_artifacts=prefer_canonical,
    )

    assert {item["resource_id"] for item in merged} == {
        "aview_exact",
        "cview_exact",
    }


def test_current_design_member_prefers_exact_local_aview_when_available() -> None:
    selector = {
        "selector_version": "exact_resource_selector.v1",
        "plane": "artifact",
        "resource_id": "cview_exact",
        "canonical_resource_id": "cart_exact",
        "canonical_view_id": "cview_exact",
        "canonical_record_revision": 7,
        "canonical_view_revision": 9,
        "content_digest": "sha256:exact",
        "scope_ref": "project:workspace-a",
    }
    central = [
        {
            "resource_id": "cview_parent",
            "resource_type": "design_artifact",
            "design_artifact_members": [
                {
                    "canonical_resource_id": "cart_exact",
                    "canonical_view_id": "cview_exact",
                    "title": "Situation Detector",
                    "exact_selector": selector,
                }
            ],
        }
    ]
    registry = ExactArtifactRegistry()

    merged = merge_candidate_payloads(
        [],
        central,
        10,
        local_artifact_registry=registry,  # type: ignore[arg-type]
    )

    member = merged[0]["design_artifact_members"][0]
    assert member["local_artifact_view_id"] == "aview_exact"
    assert member["preferred_read"] == {
        "resource_id": "aview_exact",
        "read_path": "local_agent_file_tools_preferred",
        "requires_exact_local_binding": True,
    }
    assert member["exact_selector"] == selector
    assert registry.member_bulk_calls == 1


def test_current_design_member_does_not_hint_stale_local_aview() -> None:
    registry = ExactArtifactRegistry(digest="sha256:old")
    merged = merge_candidate_payloads(
        [],
        [
            {
                "resource_id": "cview_parent",
                "design_artifact_members": [
                    {
                        "canonical_view_id": "cview_exact",
                        "exact_selector": {
                            "selector_version": (
                                "exact_resource_selector.v1"
                            ),
                            "plane": "artifact",
                            "resource_id": "cview_exact",
                            "canonical_resource_id": "cart_exact",
                            "canonical_view_id": "cview_exact",
                            "canonical_record_revision": 7,
                            "canonical_view_revision": 9,
                            "content_digest": "sha256:new",
                            "scope_ref": "project:workspace-a",
                        },
                    }
                ],
            }
        ],
        10,
        local_artifact_registry=registry,  # type: ignore[arg-type]
    )

    member = merged[0]["design_artifact_members"][0]
    assert "local_artifact_view_id" not in member
    assert "preferred_read" not in member


def test_context_pack_suppresses_exact_canonical_duplicate_in_any_input_order() -> None:
    selector = {
        "selector_version": "exact_resource_selector.v1",
        "plane": "artifact",
        "resource_id": "cview_exact",
        "canonical_resource_id": "cart_exact",
        "canonical_view_id": "cview_exact",
        "canonical_record_revision": 7,
        "canonical_view_revision": 9,
        "content_digest": "sha256:exact",
        "scope_ref": "project:workspace-a",
    }

    for resource_ids in (
        ["cview_exact", "aview_exact"],
        ["aview_exact", "cview_exact"],
    ):
        assert exact_local_canonical_pack_suppressions(
            resource_ids,
            {"cview_exact": selector},
            ExactArtifactRegistry(),  # type: ignore[arg-type]
        ) == {"cview_exact": "aview_exact"}


def test_candidate_fusion_bulk_loads_bindings_once_for_large_lists() -> None:
    registry = ExactArtifactRegistry()
    local = [
        {
            "resource_id": "aview_exact" if index == 0 else f"aview_{index}",
            "artifact_view_id": (
                "aview_exact" if index == 0 else f"aview_{index}"
            ),
        }
        for index in range(100)
    ]
    central = [
        {
            "resource_id": "cview_exact" if index == 0 else f"cview_{index}",
            "exact_selector": (
                {
                    "plane": "artifact",
                    "resource_id": "cview_exact",
                    "canonical_resource_id": "cart_exact",
                    "canonical_view_id": "cview_exact",
                    "canonical_record_revision": 7,
                    "canonical_view_revision": 9,
                    "content_digest": "sha256:exact",
                    "scope_ref": "project:workspace-a",
                }
                if index == 0
                else {}
            ),
        }
        for index in range(100)
    ]

    merged = merge_candidate_payloads(
        local,
        central,
        250,
        local_artifact_registry=registry,  # type: ignore[arg-type]
    )

    assert registry.bulk_calls == 1
    assert len(merged) == 199


def test_sidecar_transparently_returns_design_judgment_degradation(
    tmp_path: Path,
) -> None:
    workspace_root = tmp_path / "project"
    workspace_root.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team")
    sidecar.state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    sidecar.recommender.recommend = lambda *_args, **_kwargs: []  # type: ignore[method-assign]
    judgment = {
        "status": "skipped",
        "reason": "central_design_llm_unavailable",
        "semantic_judgment_completed": False,
        "candidate_count": 2,
    }
    central_result = {
        "status": "ok",
        "resources": [
            {"resource_id": "canonical_a", "title": "A"},
            {"resource_id": "canonical_b", "title": "B"},
        ],
        "catalog_version": "generated:1",
        "permission_version": "permission:1",
        "search_engine": "central",
        "query_plan": {"question_types": ["design_rationale"]},
        "source_statistics": {
            "generic": {},
            "artifact": {},
            "generated": {},
        },
        "truncated": False,
        "design_evolution_judgment": judgment,
    }
    sidecar._central_search_resources = (  # type: ignore[method-assign]
        lambda *_args, **_kwargs: (
            central_result,
            {"status": "refreshed"},
        )
    )

    result = sidecar.recommend_context_resources(
        query="为什么这样设计",
        workspace_path=str(workspace_root),
    )

    assert result["design_evolution_judgment"] == judgment
    assert result["central_search"]["design_evolution_judgment"] == judgment
    assert [item["resource_id"] for item in result["resources"]] == [
        "canonical_a",
        "canonical_b",
    ]
