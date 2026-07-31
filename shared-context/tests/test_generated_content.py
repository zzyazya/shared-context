from __future__ import annotations

import json
import multiprocessing
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from pathlib import Path

import pytest

from shared_context.central.commit_coordinator import CentralCommitCoordinator
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    GeneratedAssetConflictError,
    GeneratedAssetValidationError,
    GeneratedDecisionStaleError,
    GeneratedProposalEngine,
    GeneratedRouteDecision,
    generated_command_payload_hash,
)
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import ProcessFileLock
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.generated_assets import (
    GeneratedAssetConflictError as LocalGeneratedAssetConflictError,
    GeneratedChangeProposal,
    GeneratedProposalConflictError,
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    LocalGeneratedAssetRepository,
    proposal_payload_hash,
)
from shared_context.central.design_strategy import (
    DesignGeneratedRouteStrategy,
)


def _crash_commit_coordinator_lock_owner(
    team_root: str,
    acquired: object,
) -> None:
    coordinator = CentralCommitCoordinator(
        team_root,
        recover_on_startup=False,
    )
    with coordinator._coordinator_lock():
        acquired.set()  # type: ignore[attr-defined]
        os._exit(0)


def local_paths(tmp_path: Path, name: str = "one") -> ContextPaths:
    return ContextPaths(tmp_path / name / "local", tmp_path / "team")


def local_proposal(
    repository: LocalGeneratedAssetRepository,
    *,
    route_scope: str = "design_thinking",
    local_resource_id: str = "local_a",
    proposal_id: str = "proposal_a",
    content: str = "# A\n",
    processing_unit_id: str = "unit_a",
) -> GeneratedChangeProposal:
    if repository.get_asset(route_scope, local_resource_id) is None:
        repository.create_asset(route_scope, "design_evolution", "u1", local_resource_id=local_resource_id)
    revision = repository.append_local_revision(
        route_scope,
        local_resource_id,
        content,
        processing_unit_id=processing_unit_id,
    )
    proposal = GeneratedChangeProposal(
        proposal_id=proposal_id,
        route_scope=route_scope,
        local_resource_id=local_resource_id,
        local_revision=revision.local_revision,
        local_content_hash=revision.local_content_hash,
        proposed_content_body=revision.content,
        resource_type="design_evolution",
        owner_user_id="u1",
        origin_endpoint_id="e1",
        route_payload={
            "manifest": {
                "title": "A",
                "summary": "summary",
                "discover_principals": ["user:u1"],
            }
        },
    )
    proposal.proposal_payload_hash = proposal_payload_hash(proposal)
    return proposal


def test_local_generated_repository_rejects_irreversible_mojibake(
    tmp_path: Path,
) -> None:
    repository = LocalGeneratedAssetRepository(local_paths(tmp_path))
    with pytest.raises(
        ValueError,
        match="local_generated_manifest_text_quality_invalid",
    ):
        repository.create_asset(
            "design_thinking",
            "design_evolution",
            "u1",
            local_resource_id="local_bad_manifest",
            manifest={"summary": "broken�text"},
        )

    repository.create_asset(
        "design_thinking",
        "design_evolution",
        "u1",
        local_resource_id="local_bad_body",
        manifest={"summary": "clean"},
    )
    with pytest.raises(
        ValueError,
        match="local_generated_revision_text_quality_invalid",
    ):
        repository.append_local_revision(
            "design_thinking",
            "local_bad_body",
            "# Broken\n\nbody�text",
            processing_unit_id="unit_bad_body",
        )


def central_proposal(
    proposal_id: str,
    content: str,
    *,
    canonical_resource_id: str = "",
    base_revision: int = 0,
    base_hash: str = "",
    acl_partition: dict | None = None,
) -> dict:
    proposal = {
        "proposal_id": proposal_id,
        "route_scope": "design_thinking",
        "local_resource_id": f"local_{proposal_id}",
        "local_revision": 1,
        "local_content_hash": sha256_text(content),
        "proposed_content_body": content,
        "resource_type": "design_evolution",
        "owner_user_id": "u1",
        "origin_endpoint_id": "e1",
        "canonical_resource_id": canonical_resource_id,
        "base_canonical_revision": base_revision,
        "base_canonical_content_hash": base_hash,
        "governed_scope_ref": "project:p1" if acl_partition else "",
        "expected_acl_version": int((acl_partition or {}).get("acl_version", 0)),
        "observed_scope_lifecycle_epoch": int((acl_partition or {}).get("lifecycle_epoch", 0)),
        "route_payload": {
            "manifest": {
                "title": proposal_id,
                "summary": content.strip(),
                "discover_principals": (
                    ["workspace:p1"] if acl_partition else ["user:u1"]
                ),
            },
        },
        "source_fingerprints": [],
    }
    if acl_partition:
        proposal["acl_partition"] = acl_partition
    proposal["proposal_payload_hash"] = proposal_payload_hash(proposal)
    return proposal


def decision(content: str, *, stale_base_action: str = "conflict") -> GeneratedRouteDecision:
    return GeneratedRouteDecision(
        route_decision_code="evolve",
        content=content,
        manifest={"summary": content.strip()},
        search_projection={"subject": content.strip(), "summary": content.strip()},
        stale_base_action=stale_base_action,
    )


def test_design_strategy_rejects_removed_redirect_decision() -> None:
    strategy = DesignGeneratedRouteStrategy(
        lambda _payload: GeneratedRouteDecision(
            route_decision_code="redirect",
            engine_action="bind_existing",
            canonical_resource_id="canonical_target",
        )
    )

    with pytest.raises(
        GeneratedAssetValidationError,
        match="design_route_decision_invalid",
    ):
        strategy.decide(
            {"proposed_content_body": "# Design"},
            None,
            [],
            AuthenticatedPrincipal("gz1001", "endpoint-a", "weiguang"),
        )


def test_local_repository_keeps_every_exact_full_revision_and_named_heads(tmp_path: Path) -> None:
    repository = LocalGeneratedAssetRepository(local_paths(tmp_path))
    repository.create_asset("design_thinking", "design_evolution", "u1", local_resource_id="local_a")
    first = repository.append_local_revision(
        "design_thinking", "local_a", "one", processing_unit_id="unit_1"
    )
    second = repository.append_local_revision(
        "design_thinking",
        "local_a",
        "two",
        processing_unit_id="unit_2",
        expected_parent_revision=1,
        expected_parent_content_hash=first.local_content_hash,
    )
    third = repository.append_local_revision(
        "design_thinking",
        "local_a",
        "three",
        processing_unit_id="unit_3",
        expected_parent_revision=2,
        expected_parent_content_hash=second.local_content_hash,
    )

    assert [item.content for item in repository.list_local_revisions("design_thinking", "local_a")] == [
        "one",
        "two",
        "three",
    ]
    assert repository.read_local_revision("design_thinking", "local_a", 1).content == "one"
    assert repository.read_local_head("design_thinking", "local_a").content == "three"
    root = repository.root / "design_thinking" / "local_a"
    assert not (root / "latest.md").exists()
    assert not (root / "previous.md").exists()
    assert len(list((root / "revisions").glob("*.md"))) == 3
    assert third.local_revision == 3


def test_processing_unit_is_crash_safe_idempotency_key(tmp_path: Path) -> None:
    repository = LocalGeneratedAssetRepository(local_paths(tmp_path))
    repository.create_asset("design_thinking", "design_evolution", "u1", local_resource_id="local_a")
    first = repository.append_local_revision(
        "design_thinking", "local_a", "one", processing_unit_id="unit_same"
    )
    replay = repository.append_local_revision(
        "design_thinking", "local_a", "one", processing_unit_id="unit_same"
    )
    assert replay.local_revision == first.local_revision == 1
    assert len(repository.list_local_revisions("design_thinking", "local_a")) == 1
    assert repository.resource_id_for_processing_unit("design_thinking", "unit_same") == "local_a"
    with pytest.raises(LocalGeneratedAssetConflictError, match="processing_unit_payload_conflict"):
        repository.append_local_revision(
            "design_thinking", "local_a", "different", processing_unit_id="unit_same"
        )


def test_local_revision_number_hash_and_parent_are_strict(tmp_path: Path) -> None:
    repository = LocalGeneratedAssetRepository(local_paths(tmp_path))
    repository.create_asset("design_thinking", "design_evolution", "u1", local_resource_id="local_a")
    repository.append_local_revision(
        "design_thinking", "local_a", "one", processing_unit_id="unit_1", local_revision=1
    )
    with pytest.raises(LocalGeneratedAssetConflictError, match="revision_conflict"):
        repository.append_local_revision(
            "design_thinking", "local_a", "different", processing_unit_id="unit_2", local_revision=1
        )
    with pytest.raises(LocalGeneratedAssetConflictError, match="parent_conflict"):
        repository.append_local_revision(
            "design_thinking",
            "local_a",
            "two",
            processing_unit_id="unit_3",
            expected_parent_revision=0,
        )
    with pytest.raises(ValueError, match="exact_generated_revision_required"):
        repository.read_local_revision("design_thinking", "local_a", 0)


def test_proposal_outbox_separates_status_terminal_receipt_and_binding(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    repository = LocalGeneratedAssetRepository(paths)
    proposal = local_proposal(repository)
    outbox = GeneratedProposalOutbox(paths, "design_thinking", repository=repository)
    stored = outbox.enqueue(proposal)
    assert outbox.enqueue(proposal) == stored
    claimed = outbox.claim("worker-a")
    assert claimed[0][1].phase == "leased"
    receipt = GeneratedProposalReceipt(
        proposal_id=proposal.proposal_id,
        proposal_payload_hash=proposal.proposal_payload_hash,
        route_scope="design_thinking",
        outcome="completed",
        engine_action="create_revision",
        route_decision_code="new",
        binding_action="created",
        owner_user_id=proposal.owner_user_id,
        origin_endpoint_id=proposal.origin_endpoint_id,
        local_resource_id=proposal.local_resource_id,
        local_revision=proposal.local_revision,
        local_content_hash=proposal.local_content_hash,
        canonical_resource_id="canonical_a",
        accepted_canonical_revision=1,
        accepted_canonical_content_hash=proposal.local_content_hash,
        receipt_cursor=1,
    )
    outbox.record_receipt(receipt)
    assert outbox.get_status(proposal.proposal_id) is None
    assert outbox.get_receipt(proposal.proposal_id) == receipt
    binding = repository.get_canonical_binding("design_thinking", "local_a")
    assert binding.binding_status == "bound"
    assert binding.canonical_resource_id == "canonical_a"


def test_generated_local_models_reject_unknown_and_route_excluded_fields(
    tmp_path: Path,
) -> None:
    paths = local_paths(tmp_path)
    repository = LocalGeneratedAssetRepository(paths)
    proposal = local_proposal(repository)
    outbox = GeneratedProposalOutbox(
        paths,
        "design_thinking",
        repository=repository,
    )
    unknown = asdict(proposal)
    unknown["proposal_schema_version"] = "removed-schema.v0"
    with pytest.raises(
        ValueError,
        match="generated_model_unknown_fields:GeneratedChangeProposal",
    ):
        outbox.enqueue(unknown)

    user_value = asdict(proposal)
    user_value["route_scope"] = "user_distillation"
    user_value["governed_scope_ref"] = "owner:u1"
    with pytest.raises(
        ValueError,
        match=(
            "generated_user_proposal_forbidden_field:"
            "governed_scope_ref"
        ),
    ):
        GeneratedProposalOutbox(
            paths,
            "user_distillation",
            repository=repository,
        ).enqueue(user_value)

    outbox.enqueue(proposal)
    receipt = GeneratedProposalReceipt(
        proposal_id=proposal.proposal_id,
        proposal_payload_hash=proposal.proposal_payload_hash,
        route_scope=proposal.route_scope,
        outcome="completed",
        engine_action="create_revision",
        route_decision_code="new",
        binding_action="created",
        owner_user_id=proposal.owner_user_id,
        origin_endpoint_id=proposal.origin_endpoint_id,
        local_resource_id=proposal.local_resource_id,
        local_revision=proposal.local_revision,
        local_content_hash=proposal.local_content_hash,
        canonical_resource_id="canonical_a",
        accepted_canonical_revision=1,
        accepted_canonical_content_hash=proposal.local_content_hash,
        receipt_cursor=1,
    )
    missing_identity = asdict(receipt)
    missing_identity.pop("local_content_hash")
    with pytest.raises(
        ValueError,
        match=(
            "generated_model_missing_fields:GeneratedProposalReceipt:"
            "local_content_hash"
        ),
    ):
        outbox.record_receipt(missing_identity)
    wrong_identity = asdict(receipt)
    wrong_identity["origin_endpoint_id"] = "other-endpoint"
    with pytest.raises(
        GeneratedProposalConflictError,
        match="generated_receipt_local_identity_mismatch",
    ):
        outbox.record_receipt(wrong_identity)


def test_catalog_never_binds_a_foreign_endpoint_receipt_to_same_local_id(
    tmp_path: Path,
) -> None:
    paths = local_paths(tmp_path)
    repository = LocalGeneratedAssetRepository(paths)
    local_id = "local_cross_pc_collision"
    repository.create_asset(
        "user_distillation",
        "user_method_playbook",
        "u1",
        local_resource_id=local_id,
    )
    local_revision = repository.append_local_revision(
        "user_distillation",
        local_id,
        "# Local owner method\n",
        processing_unit_id="local-owner-method",
    )
    outbox = GeneratedProposalOutbox(
        paths,
        "user_distillation",
        repository=repository,
    )
    foreign_binding = {
        "proposal_id": "proposal_from_other_pc",
        "proposal_payload_hash": sha256_text("foreign-proposal"),
        "owner_user_id": "u1",
        "origin_endpoint_id": "foreign-endpoint",
        "local_resource_id": local_id,
        "local_revision": local_revision.local_revision + 10,
        "local_content_hash": sha256_text("foreign-local-body"),
        "canonical_resource_id": "canonical_foreign",
        "accepted_canonical_revision": 7,
        "accepted_canonical_content_hash": sha256_text("foreign-canonical"),
        "binding_action": "bound",
        "receipt_cursor": 9,
    }

    outbox.apply_catalog_page(
        catalog_snapshot_id="foreign-catalog",
        page_cursor=0,
        items=[
            {
                "canonical_resource_id": "canonical_foreign",
                "binding_receipts": [foreign_binding],
            }
        ],
        next_cursor=None,
        reconciliation_high_watermark=9,
    )

    binding = repository.get_canonical_binding(
        "user_distillation",
        local_id,
    )
    assert binding.binding_status == "local_only"
    assert binding.canonical_resource_id == ""
    assert outbox.get_receipt("proposal_from_other_pc") is None

    forged_receipt = GeneratedProposalReceipt(
        proposal_id="proposal_from_other_pc",
        proposal_payload_hash=sha256_text("foreign-proposal"),
        route_scope="user_distillation",
        outcome="completed",
        engine_action="bind_existing",
        route_decision_code="catalog_reconcile",
        binding_action="bound",
        owner_user_id="u1",
        origin_endpoint_id="foreign-endpoint",
        local_resource_id=local_id,
        local_revision=local_revision.local_revision + 10,
        local_content_hash=sha256_text("foreign-local-body"),
        canonical_resource_id="canonical_foreign",
        accepted_canonical_revision=7,
        accepted_canonical_content_hash=sha256_text("foreign-canonical"),
        receipt_cursor=9,
    )
    with pytest.raises(
        GeneratedProposalConflictError,
        match="generated_receipt_local_proposal_required",
    ):
        outbox.record_receipt(forged_receipt)
    with pytest.raises(
        LocalGeneratedAssetConflictError,
        match="generated_receipt_local_asset_identity_mismatch",
    ):
        repository.apply_receipt_binding(local_id, forged_receipt)


def test_catalog_binding_must_match_the_local_immutable_proposal_identity(
    tmp_path: Path,
) -> None:
    paths = local_paths(tmp_path)
    repository = LocalGeneratedAssetRepository(paths)
    proposal = local_proposal(repository)
    outbox = GeneratedProposalOutbox(
        paths,
        "design_thinking",
        repository=repository,
    )
    proposal = outbox.enqueue(proposal)
    forged = {
        "proposal_id": proposal.proposal_id,
        "proposal_payload_hash": proposal.proposal_payload_hash,
        "owner_user_id": proposal.owner_user_id,
        "origin_endpoint_id": "foreign-endpoint",
        "local_resource_id": proposal.local_resource_id,
        "local_revision": proposal.local_revision,
        "local_content_hash": proposal.local_content_hash,
        "canonical_resource_id": "canonical_foreign",
        "accepted_canonical_revision": 1,
        "accepted_canonical_content_hash": proposal.local_content_hash,
        "binding_action": "bound",
        "receipt_cursor": 1,
    }

    with pytest.raises(
        GeneratedProposalConflictError,
        match="generated_catalog_binding_local_identity_conflict",
    ):
        outbox.apply_catalog_page(
            catalog_snapshot_id="forged-local-proposal",
            page_cursor=0,
            items=[
                {
                    "canonical_resource_id": "canonical_foreign",
                    "binding_receipts": [forged],
                }
            ],
            next_cursor=None,
            reconciliation_high_watermark=1,
        )
    binding = repository.get_canonical_binding(
        proposal.route_scope,
        proposal.local_resource_id,
    )
    assert binding.binding_status == "local_only"
    assert binding.canonical_resource_id == ""


def test_completed_catalog_snapshot_clears_only_bindings_at_or_before_high_watermark(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    repository = LocalGeneratedAssetRepository(paths)
    proposal = local_proposal(repository)
    outbox = GeneratedProposalOutbox(paths, "design_thinking", repository=repository)
    outbox.enqueue(proposal)
    outbox.record_receipt(
        GeneratedProposalReceipt(
            proposal_id=proposal.proposal_id,
            proposal_payload_hash=proposal.proposal_payload_hash,
            route_scope="design_thinking",
            outcome="completed",
            engine_action="create_revision",
            route_decision_code="new",
            binding_action="created",
            owner_user_id=proposal.owner_user_id,
            origin_endpoint_id=proposal.origin_endpoint_id,
            local_resource_id=proposal.local_resource_id,
            local_revision=proposal.local_revision,
            local_content_hash=proposal.local_content_hash,
            canonical_resource_id="canonical_removed",
            accepted_canonical_revision=1,
            accepted_canonical_content_hash=proposal.local_content_hash,
            receipt_cursor=2,
        )
    )
    result = outbox.apply_catalog_page(
        catalog_snapshot_id="snapshot_a",
        page_cursor=0,
        items=[],
        next_cursor=None,
        reconciliation_high_watermark=2,
    )
    binding = repository.get_canonical_binding("design_thinking", "local_a")
    assert result["cleared_local_resource_ids"] == ["local_a"]
    assert binding.binding_status == "withdrawn"
    assert binding.canonical_resource_id == ""


def test_catalog_reconcile_restores_local_to_canonical_binding_without_keyword_search(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    local_repository = LocalGeneratedAssetRepository(paths)
    proposal = local_proposal(local_repository)
    outbox = GeneratedProposalOutbox(paths, "design_thinking", repository=local_repository)
    outbox.enqueue(proposal)
    central = CentralGeneratedAssetRepository(paths)
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    receipt = central.commit_revision(principal, asdict(proposal), decision(proposal.proposed_content_body))
    page = central.list_generated_route_assets(principal, route_scope="design_thinking")
    result = outbox.apply_catalog_page(
        catalog_snapshot_id=page["catalog_snapshot_id"],
        page_cursor=0,
        items=page["items"],
        next_cursor=None,
        reconciliation_high_watermark=page["reconciliation_high_watermark"],
    )
    binding = local_repository.get_canonical_binding("design_thinking", proposal.local_resource_id)
    assert result["complete"] is True
    assert binding.canonical_resource_id == receipt["canonical_resource_id"]
    assert binding.accepted_canonical_revision == 1


def test_central_proposal_engine_injects_route_strategy_and_keeps_terminal_receipt(tmp_path: Path) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))

    class Strategy:
        route_scope = "design_thinking"

        def validate_proposal(self, proposal, principal) -> None:
            assert proposal["owner_user_id"] == principal.user_id

        def partition_key(self, proposal, principal) -> str:
            return f"owner:{principal.user_id}"

        def candidate_ids(self, repository, proposal, principal) -> list[str]:
            return []

        def decide(self, proposal, current, candidates, principal):
            return decision(proposal["proposed_content_body"])

        def finalize_commit(self, proposal, receipt, principal) -> None:
            pass

    engine = GeneratedProposalEngine(repository, {"design_thinking": Strategy()})
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    proposal = central_proposal("engine", "engine body")
    assert engine.submit(principal, proposal)["status"] == "proposal_submitted"
    claimed = engine.claim("design_thinking", "worker-a")
    receipt = engine.process(
        principal,
        "engine",
        route_scope="design_thinking",
        lease_token=claimed[0]["status"]["lease_token"],
    )
    replay = engine.submit(principal, proposal)
    assert receipt["outcome"] == "completed"
    assert replay["status"] == "terminal"
    assert replay["terminal_receipt"] == receipt


def test_canonical_repository_reads_all_revisions_and_rebases_compatible_stale_base(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    repository = CentralGeneratedAssetRepository(paths)
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    first = repository.commit_revision(principal, central_proposal("p1", "one"), decision("one"))
    canonical_id = first["canonical_resource_id"]
    second_proposal = central_proposal(
        "p2",
        "two",
        canonical_resource_id=canonical_id,
        base_revision=1,
        base_hash=first["accepted_canonical_content_hash"],
    )
    second = repository.commit_revision(principal, second_proposal, decision("two"))
    stale = central_proposal(
        "p3",
        "three",
        canonical_resource_id=canonical_id,
        base_revision=1,
        base_hash=first["accepted_canonical_content_hash"],
    )
    third = repository.commit_revision(
        principal,
        stale,
        decision("three rebased", stale_base_action="rebase"),
    )

    assert second["accepted_canonical_revision"] == 2
    assert third["accepted_canonical_revision"] == 3
    assert third["actual_committed_parent"] == 2
    assert repository.read(principal, canonical_id, exact_revision=1)["content"] == "one"
    assert repository.read(principal, canonical_id, exact_revision=2)["content"] == "two"
    assert repository.read(principal, canonical_id, requested_head="latest_owner")["content"] == "three rebased"


def test_incompatible_stale_base_creates_resolvable_review_without_rewriting_receipt(tmp_path: Path) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    first = repository.commit_revision(principal, central_proposal("p1", "one"), decision("one"))
    canonical_id = first["canonical_resource_id"]
    repository.commit_revision(
        principal,
        central_proposal(
            "p2", "two", canonical_resource_id=canonical_id, base_revision=1,
            base_hash=first["accepted_canonical_content_hash"],
        ),
        decision("two"),
    )
    conflict = central_proposal(
        "p3", "conflict", canonical_resource_id=canonical_id, base_revision=1,
        base_hash=first["accepted_canonical_content_hash"],
    )
    review = repository.commit_revision(
        principal,
        conflict,
        GeneratedRouteDecision(
            route_decision_code="conflict",
            content="conflict",
            stale_base_action="review",
        ),
    )
    resolved = repository.resolve_review(
        principal,
        {
            "review_command_id": "review_cmd",
            "route_scope": "design_thinking",
            "proposal_id": "p3",
            "proposal_payload_hash": conflict["proposal_payload_hash"],
            "expected_receipt_cursor": review["receipt_cursor"],
            "action": "discard",
        },
    )
    original = repository.coordinator.read_terminal_receipt("p3")["receipt_payload"]
    assert review["outcome"] == "review_required"
    assert resolved["resolved_action"] == "discard"
    assert original == review


def test_review_required_change_feed_persists_only_compact_selector(
    tmp_path: Path,
) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    first = repository.commit_revision(
        principal,
        central_proposal("privacy-p1", "one"),
        decision("one"),
    )
    canonical_id = first["canonical_resource_id"]
    repository.commit_revision(
        principal,
        central_proposal(
            "privacy-p2",
            "two",
            canonical_resource_id=canonical_id,
            base_revision=1,
            base_hash=first["accepted_canonical_content_hash"],
        ),
        decision("two"),
    )
    sentinel = "GENERATED_REVIEW_PROPOSAL_SENTINEL_71C9"
    conflict = central_proposal(
        "privacy-p3",
        sentinel,
        canonical_resource_id=canonical_id,
        base_revision=1,
        base_hash=first["accepted_canonical_content_hash"],
    )
    review = repository.commit_revision(
        principal,
        conflict,
        GeneratedRouteDecision(
            route_decision_code="conflict",
            content=sentinel,
            stale_base_action="review",
        ),
    )

    immutable_change = repository.coordinator.read_committed_bytes(
        repository._feed_change_target(
            "design_thinking",
            int(review["receipt_cursor"]),
        )
    ).decode("utf-8")
    assert sentinel not in immutable_change
    assert "proposed_decision" not in immutable_change
    assert "proposed_content_body" not in immutable_change
    assert sentinel not in json.dumps(review, ensure_ascii=False)
    open_review = repository._read_active_json(
        repository._review_target("design_thinking", "privacy-p3"),
        None,
    )
    assert open_review["status"] == "open"
    assert sentinel in json.dumps(open_review["proposal"], ensure_ascii=False)

    repository.resolve_review(
        principal,
        {
            "review_command_id": "privacy-review-discard",
            "route_scope": "design_thinking",
            "proposal_id": "privacy-p3",
            "proposal_payload_hash": conflict["proposal_payload_hash"],
            "expected_receipt_cursor": review["receipt_cursor"],
            "action": "discard",
        },
    )
    resolved_review = repository._read_active_json(
        repository._review_target("design_thinking", "privacy-p3"),
        None,
    )
    assert resolved_review["status"] == "resolved"
    assert "proposal" not in resolved_review
    assert "proposed_decision" not in resolved_review
    assert sentinel not in json.dumps(resolved_review, ensure_ascii=False)


class _ReviewStrategy:
    route_scope = "design_thinking"

    def validate_proposal(self, proposal, principal) -> None:
        assert proposal["owner_user_id"] == principal.user_id

    def partition_key(self, proposal, principal) -> str:
        return f"owner:{principal.user_id}"

    def candidate_ids(self, repository, proposal, principal) -> list[str]:
        return []

    def decide(self, proposal, current, candidates, principal):
        return decision(proposal["proposed_content_body"], stale_base_action="rebase")

    def finalize_commit(self, proposal, receipt, principal) -> None:
        pass


def _open_review(repository: CentralGeneratedAssetRepository, principal: AuthenticatedPrincipal):
    first = repository.commit_revision(principal, central_proposal("p1", "one"), decision("one"))
    canonical_id = first["canonical_resource_id"]
    second = repository.commit_revision(
        principal,
        central_proposal(
            "p2",
            "two",
            canonical_resource_id=canonical_id,
            base_revision=1,
            base_hash=first["accepted_canonical_content_hash"],
        ),
        decision("two"),
    )
    conflict = central_proposal(
        "p3",
        "conflict",
        canonical_resource_id=canonical_id,
        base_revision=1,
        base_hash=first["accepted_canonical_content_hash"],
    )
    review = repository.commit_revision(
        principal,
        conflict,
        GeneratedRouteDecision(
            route_decision_code="conflict",
            content="conflict",
            stale_base_action="review",
        ),
    )
    return canonical_id, second, conflict, review


@pytest.mark.parametrize("action", ["bind_existing", "create_new_sense", "submit_revised"])
def test_review_resolution_executes_a_real_terminal_effect_and_purges_payload(
    tmp_path: Path,
    action: str,
) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path, action))
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    engine = GeneratedProposalEngine(repository, {"design_thinking": _ReviewStrategy()})
    canonical_id, second, conflict, review = _open_review(repository, principal)
    command: dict = {
        "review_command_id": f"resolve_{action}",
        "route_scope": "design_thinking",
        "proposal_id": "p3",
        "proposal_payload_hash": conflict["proposal_payload_hash"],
        "expected_receipt_cursor": review["receipt_cursor"],
        "action": action,
    }
    if action == "bind_existing":
        command.update(
            {
                "target_canonical_resource_id": canonical_id,
                "target_canonical_revision": second["accepted_canonical_revision"],
                "target_canonical_content_hash": second["accepted_canonical_content_hash"],
                "target_head_name": "latest_owner",
            }
        )
    elif action == "submit_revised":
        revised = central_proposal(
            "p4",
            "revised",
            canonical_resource_id=canonical_id,
            base_revision=second["accepted_canonical_revision"],
            base_hash=second["accepted_canonical_content_hash"],
        )
        command.update({"revised_proposal_id": "p4", "revised_proposal": revised})

    resolved = engine.resolve_review(principal, command)
    effect = resolved["effect_terminal_receipt"]

    assert effect["outcome"] == "completed"
    assert effect["proposal_id"] != "p3"
    assert repository.coordinator.read_terminal_receipt(
        effect["proposal_id"],
        proposal_payload_hash=effect["proposal_payload_hash"],
    )["receipt_payload"]["canonical_resource_id"] == effect["canonical_resource_id"]
    if action == "create_new_sense":
        assert effect["canonical_resource_id"] != canonical_id
        assert repository.read(
            principal,
            effect["canonical_resource_id"],
            exact_revision=1,
        )["content"] == "conflict"
    elif action == "submit_revised":
        assert repository.read(
            principal,
            canonical_id,
            exact_revision=3,
        )["content"] == "revised"
    else:
        assert effect["canonical_resource_id"] == canonical_id
        assert repository.get_heads(canonical_id)["latest_owner"]["canonical_revision"] == 2
    stored_review = repository._read_active_json(
        repository._review_target("design_thinking", "p3"),
        None,
    )
    assert stored_review["status"] == "resolved"
    assert "proposal" not in stored_review
    assert "proposed_decision" not in stored_review
    assert repository.coordinator.read_terminal_receipt("p3")["receipt_payload"] == review
    assert engine.resolve_review(principal, command) == resolved


def test_review_bind_existing_rejects_target_head_advance_before_commit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repository = CentralGeneratedAssetRepository(
        local_paths(tmp_path, "review-bind-race")
    )
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    engine = GeneratedProposalEngine(
        repository,
        {"design_thinking": _ReviewStrategy()},
    )
    canonical_id, second, conflict, review = _open_review(
        repository,
        principal,
    )
    command = {
        "review_command_id": "resolve_bind_existing_race",
        "route_scope": "design_thinking",
        "proposal_id": "p3",
        "proposal_payload_hash": conflict["proposal_payload_hash"],
        "expected_receipt_cursor": review["receipt_cursor"],
        "action": "bind_existing",
        "target_canonical_resource_id": canonical_id,
        "target_canonical_revision": second["accepted_canonical_revision"],
        "target_canonical_content_hash": second[
            "accepted_canonical_content_hash"
        ],
        "target_head_name": "latest_owner",
    }
    original_commit = repository.commit_revision
    injected = False

    def commit_with_target_race(
        commit_principal,
        proposal_value,
        decision_value,
        **kwargs,
    ):
        nonlocal injected
        if (
            not injected
            and isinstance(decision_value, GeneratedRouteDecision)
            and decision_value.route_decision_code
            == "owner_review_bind_existing"
        ):
            injected = True
            concurrent = central_proposal(
                "p4",
                "three",
                canonical_resource_id=canonical_id,
                base_revision=second["accepted_canonical_revision"],
                base_hash=second["accepted_canonical_content_hash"],
            )
            original_commit(
                principal,
                concurrent,
                decision("three"),
            )
        return original_commit(
            commit_principal,
            proposal_value,
            decision_value,
            **kwargs,
        )

    monkeypatch.setattr(repository, "commit_revision", commit_with_target_race)

    with pytest.raises(
        GeneratedDecisionStaleError,
        match="generated_semantic_decision_target_advanced",
    ):
        engine.resolve_review(principal, command)

    assert injected is True
    assert repository.get_heads(canonical_id)["latest_owner"][
        "canonical_revision"
    ] == 3
    stored_review = repository._read_active_json(
        repository._review_target("design_thinking", "p3"),
        None,
    )
    assert stored_review["status"] == "open"


def test_revision_acl_and_grant_scoped_head_do_not_leak(tmp_path: Path) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))
    owner = AuthenticatedPrincipal("u1", "e1", "t1")
    teammate = AuthenticatedPrincipal("u2", "e2", "t1")
    outsider = AuthenticatedPrincipal("u3", "e3", "t1")
    partition = {
        "kind": "project",
        "scope_ref": "project:p1",
        "acl_version": 1,
        "lifecycle_epoch": 1,
        "access_principals": ["user:u1", "user:u2"],
    }
    receipt = repository.commit_revision(
        owner,
        central_proposal("shared", "shared body", acl_partition=partition),
        decision("shared body"),
    )
    canonical_id = receipt["canonical_resource_id"]
    teammate_feed = repository.read_change_feed(
        teammate,
        route_scope="design_thinking",
        cursor=0,
    )
    assert "terminal_receipt" not in teammate_feed["changes"][0]
    owner_feed = repository.read_change_feed(
        owner,
        route_scope="design_thinking",
        cursor=0,
    )
    assert owner_feed["changes"][0]["terminal_receipt"]["proposal_payload_hash"]
    grant_id = next(iter(repository.get_heads(canonical_id)["latest_shared"]))
    readable = repository.read(
        teammate,
        canonical_id,
        requested_head="latest_shared",
        scope_ref="project:p1",
        grant_id=grant_id,
    )
    assert readable["content"] == "shared body"
    with pytest.raises(GeneratedAssetAuthorizationError):
        repository.read(teammate, canonical_id, exact_revision=1)
    with pytest.raises(GeneratedAssetAuthorizationError):
        repository.read(
            outsider,
            canonical_id,
            requested_head="latest_shared",
            scope_ref="project:p1",
            grant_id=grant_id,
        )


def test_generated_workspace_search_uses_exact_governed_scope_partition(
    tmp_path: Path,
) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))
    owner = AuthenticatedPrincipal("u1", "e1", "t1")
    teammate = AuthenticatedPrincipal("u2", "e2", "t1")

    def publish(label: str, scope_ref: str) -> str:
        content = f"workspace exact token {label}"
        receipt = repository.commit_revision(
            owner,
            central_proposal(label, content),
            decision(content),
        )
        canonical_id = str(receipt["canonical_resource_id"])
        content_hash = str(receipt["accepted_canonical_content_hash"])

        def control(
            operation: str,
            generation: int,
            **extra,
        ) -> dict:
            command = {
                "command_id": f"{label}-{operation}",
                "route_scope": "design_thinking",
                "canonical_resource_id": canonical_id,
                "operation": operation,
                "expected_head_generation": generation,
                "expected_lifecycle_epoch": 1,
                "exact_canonical_revision": 1,
                "exact_canonical_content_hash": content_hash,
                **extra,
            }
            command["command_payload_hash"] = (
                generated_command_payload_hash(command)
            )
            return repository.apply_control_transition(owner, command)

        confirmed = control("confirm", 1)
        shared = control(
            "share",
            confirmed["head_generation"],
            scope_ref=scope_ref,
            expected_acl_version=1,
            access_principals=[
                f"user:{owner.user_id}",
                f"user:{teammate.user_id}",
            ],
        )
        assert shared["grant_id"]
        return canonical_id

    project_a = publish("PROJECT_A", "project:p1")
    publish("PROJECT_B_SECRET", "project:p2")

    result = repository.search_resources(
        teammate,
        query="workspace exact token",
        scope="workspace",
        limit=20,
        required_governed_scope_refs=("project:p1",),
    )

    assert [item["resource_id"] for item in result["resources"]] == [
        project_a
    ]
    assert result["resources"][0]["exact_selector"]["scope_ref"] == (
        "project:p1"
    )


def test_generated_multi_scope_asset_is_disambiguated_by_exact_workspace_scope(
    tmp_path: Path,
) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))
    owner = AuthenticatedPrincipal("u1", "e1", "t1")
    teammate = AuthenticatedPrincipal("u2", "e2", "t1")
    content = "multi scope exact token"
    receipt = repository.commit_revision(
        owner,
        central_proposal("MULTI_SCOPE", content),
        decision(content),
    )
    canonical_id = str(receipt["canonical_resource_id"])
    content_hash = str(receipt["accepted_canonical_content_hash"])

    def apply(operation: str, generation: int, **extra) -> dict:
        command = {
            "command_id": (
                f"multi-{operation}-{generation}-"
                f"{str(extra.get('scope_ref', '')).replace(':', '-')}"
            ),
            "route_scope": "design_thinking",
            "canonical_resource_id": canonical_id,
            "operation": operation,
            "expected_head_generation": generation,
            "expected_lifecycle_epoch": 1,
            "exact_canonical_revision": 1,
            "exact_canonical_content_hash": content_hash,
            **extra,
        }
        command["command_payload_hash"] = generated_command_payload_hash(
            command
        )
        return repository.apply_control_transition(owner, command)

    confirmed = apply("confirm", 1)
    project_one = apply(
        "share",
        confirmed["head_generation"],
        scope_ref="project:p1",
        expected_acl_version=1,
        access_principals=[
            f"user:{owner.user_id}",
            f"user:{teammate.user_id}",
        ],
    )
    project_two = apply(
        "share",
        project_one["head_generation"],
        scope_ref="project:p2",
        expected_acl_version=1,
        access_principals=[
            f"user:{owner.user_id}",
            f"user:{teammate.user_id}",
        ],
    )
    assert project_one["grant_id"] != project_two["grant_id"]

    ambiguous = repository.search_resources(
        teammate,
        query="multi scope exact token",
        scope="all",
    )
    assert ambiguous["resources"] == []
    assert repository.get_visible_resource(teammate, canonical_id) is None
    contributions = repository.inspect_user_contributions(
        teammate,
        owner.user_id,
        limit=20,
    )
    assert {
        (
            item["exact_selector"]["scope_ref"],
            item["exact_selector"]["grant_id"],
        )
        for item in contributions["resources"]
    } == {
        ("project:p1", project_one["grant_id"]),
        ("project:p2", project_two["grant_id"]),
    }

    for scope_ref, grant_id in (
        ("project:p1", project_one["grant_id"]),
        ("project:p2", project_two["grant_id"]),
    ):
        scoped = repository.search_resources(
            teammate,
            query="multi scope exact token",
            scope="workspace",
            required_governed_scope_refs=(scope_ref,),
        )
        assert [item["resource_id"] for item in scoped["resources"]] == [
            canonical_id
        ]
        selector = scoped["resources"][0]["exact_selector"]
        assert selector["scope_ref"] == scope_ref
        assert selector["grant_id"] == grant_id
        visible = repository.get_visible_resource(
            teammate,
            canonical_id,
            exact_selector=selector,
        )
        assert visible is not None
        assert visible["source"]["metadata"]["grant_id"] == grant_id


def test_owner_private_confirm_share_refresh_and_withdraw_read_matrix(tmp_path: Path) -> None:
    repository = CentralGeneratedAssetRepository(local_paths(tmp_path))
    owner = AuthenticatedPrincipal("u1", "e1", "t1")
    teammate = AuthenticatedPrincipal("u2", "e2", "t1")
    created = repository.commit_revision(owner, central_proposal("control", "body"), decision("body"))
    canonical_id = created["canonical_resource_id"]
    content_hash = created["accepted_canonical_content_hash"]
    repository.commit_revision(
        owner,
        central_proposal(
            "control_newer",
            "newer body",
            canonical_resource_id=canonical_id,
            base_revision=1,
            base_hash=content_hash,
        ),
        decision("newer body"),
    )
    search_pointer_target = (
        "indexes/generated-route-search/design_thinking/current.json"
    )
    before_control_pointer = json.loads(
        repository.coordinator.resolve_committed_target(
            search_pointer_target
        ).read_text(encoding="utf-8")
    )

    def apply(operation: str, generation: int, **extra) -> dict:
        command = {
            "command_id": f"cmd_{operation}_{generation}",
            "route_scope": "design_thinking",
            "canonical_resource_id": canonical_id,
            "operation": operation,
            "expected_head_generation": generation,
            "expected_lifecycle_epoch": 1,
            "exact_canonical_revision": 1,
            "exact_canonical_content_hash": content_hash,
            **extra,
        }
        command["command_payload_hash"] = generated_command_payload_hash(command)
        return repository.apply_control_transition(owner, command)

    confirmed = apply("confirm", 2)
    after_control_pointer = json.loads(
        repository.coordinator.resolve_committed_target(
            search_pointer_target
        ).read_text(encoding="utf-8")
    )
    assert (
        after_control_pointer["generation_id"]
        != before_control_pointer["generation_id"]
    )
    generation_root = (
        "indexes/generated-route-search/design_thinking/generations/"
        f"{after_control_pointer['generation_id']}"
    )
    repository.coordinator.resolve_committed_target(
        f"{generation_root}/generation.json"
    )
    repository.coordinator.resolve_committed_target(
        f"{generation_root}/postings.sqlite3"
    )
    repository.coordinator.resolve_committed_target(
        f"{generation_root}/docs/{canonical_id}.json"
    )
    shared = apply(
        "share",
        confirmed["head_generation"],
        scope_ref="project:p1",
        expected_acl_version=1,
        access_principals=["user:u1", "user:u2"],
    )
    grant_id = shared["grant_id"]
    assert repository.read(
        teammate,
        canonical_id,
        requested_head="latest_shared",
        scope_ref="project:p1",
        grant_id=grant_id,
    )["content"] == "body"
    shared_catalog = repository.list_generated_route_assets(
        teammate,
        route_scope="design_thinking",
        governed_scope_ref="project:p1",
    )
    assert shared_catalog["items"][0]["grant_id"] == grant_id
    assert shared_catalog["items"][0]["resolved_canonical_revision"] == 1
    assert "binding_receipts" not in shared_catalog["items"][0]

    refresh = apply(
        "mark_needs_refresh",
        shared["head_generation"],
        grant_id=grant_id,
        scope_ref="project:p1",
    )
    assert repository.list_generated_route_assets(
        teammate,
        route_scope="design_thinking",
        governed_scope_ref="project:p1",
    )["items"] == []
    with pytest.raises(GeneratedAssetAuthorizationError):
        repository.read(
            teammate,
            canonical_id,
            requested_head="latest_shared",
            scope_ref="project:p1",
            grant_id=grant_id,
        )
    stale = repository.read(
        teammate,
        canonical_id,
        exact_revision=1,
        scope_ref="project:p1",
        grant_id=grant_id,
    )
    assert stale["content"] == "body"
    assert stale["stale_warning"] == "published_revision_needs_refresh"

    clean = apply(
        "mark_clean",
        refresh["head_generation"],
        grant_id=grant_id,
        scope_ref="project:p1",
    )
    withdrawn = apply(
        "unshare",
        clean["head_generation"],
        grant_id=grant_id,
        scope_ref="project:p1",
    )
    teammate_changes = repository.read_change_feed(
        teammate,
        route_scope="design_thinking",
        cursor=clean["change_feed_cursor"],
    )
    assert teammate_changes["changes"][0]["change_type"] == "control_unshare"
    assert "terminal_receipt" not in teammate_changes["changes"][0]
    with pytest.raises(GeneratedAssetAuthorizationError):
        repository.read(
            teammate,
            canonical_id,
            exact_revision=1,
            scope_ref="project:p1",
            grant_id=grant_id,
        )
    replayed_snapshot = repository.list_generated_route_assets(
        teammate,
        route_scope="design_thinking",
        governed_scope_ref="project:p1",
        cursor=0,
        catalog_snapshot_id=shared_catalog["catalog_snapshot_id"],
    )
    assert replayed_snapshot["items"] == []
    assert withdrawn["operation"] == "unshare"


def test_commit_recovery_finishes_prepared_transaction_once(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    fired = False

    def fail_once(point, _context):
        nonlocal fired
        if point == "after_step_replace" and not fired:
            fired = True
            raise RuntimeError("simulated_crash")

    coordinator = CentralCommitCoordinator(paths.team_root, fault_injector=fail_once)
    repository = CentralGeneratedAssetRepository(paths, coordinator=coordinator)
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    proposal = central_proposal("recover", "recover body")
    with pytest.raises(RuntimeError, match="simulated_crash"):
        repository.commit_revision(principal, proposal, decision("recover body"))

    recovered = CentralCommitCoordinator(paths.team_root)
    receipt = recovered.read_terminal_receipt("recover", proposal_payload_hash=proposal["proposal_payload_hash"])
    restarted = CentralGeneratedAssetRepository(paths, coordinator=recovered)
    assert receipt is not None
    canonical_id = receipt["receipt_payload"]["canonical_resource_id"]
    assert restarted.read(principal, canonical_id, requested_head="latest_owner")["content"] == "recover body"
    assert restarted.commit_revision(principal, proposal, decision("recover body")) == receipt["receipt_payload"]


def test_commit_coordinator_recovers_os_lock_after_process_exit(
    tmp_path: Path,
) -> None:
    paths = local_paths(tmp_path)
    context = multiprocessing.get_context("spawn")
    acquired = context.Event()
    owner = context.Process(
        target=_crash_commit_coordinator_lock_owner,
        args=(str(paths.team_root), acquired),
    )
    owner.start()
    try:
        assert acquired.wait(timeout=15)
        owner.join(timeout=15)
        assert owner.exitcode == 0
    finally:
        if owner.is_alive():
            owner.terminate()
        owner.join(timeout=5)

    recovered = CentralCommitCoordinator(
        paths.team_root,
        lock_timeout=1.0,
    )
    assert recovered.lock_path.exists()
    assert recovered.lock_path.stat().st_size == 1
    contender = ProcessFileLock(recovered.lock_path)
    contender.acquire(timeout=0.0)
    contender.release()


def test_concurrent_compatible_proposals_advance_one_head_without_lost_catalog_entries(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    base_repo = CentralGeneratedAssetRepository(paths)
    base = base_repo.commit_revision(principal, central_proposal("base", "base"), decision("base"))
    canonical_id = base["canonical_resource_id"]
    proposals = [
        central_proposal(
            f"parallel_{index}",
            f"parallel {index}",
            canonical_resource_id=canonical_id,
            base_revision=1,
            base_hash=base["accepted_canonical_content_hash"],
        )
        for index in range(2)
    ]

    def commit(item: dict) -> dict:
        repository = CentralGeneratedAssetRepository(paths)
        return repository.commit_revision(
            principal,
            item,
            decision(item["proposed_content_body"], stale_base_action="rebase"),
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        receipts = list(pool.map(commit, proposals))
    assert sorted(item["accepted_canonical_revision"] for item in receipts) == [2, 3]
    assert base_repo.get_heads(canonical_id)["latest_owner"]["canonical_revision"] == 3


def test_catalog_is_consistent_paged_complete_and_feed_gap_recovers_with_tombstone(tmp_path: Path) -> None:
    paths = local_paths(tmp_path)
    repository = CentralGeneratedAssetRepository(paths)
    principal = AuthenticatedPrincipal("u1", "e1", "t1")
    created: list[str] = []
    for index in range(101):
        receipt = repository.commit_revision(
            principal,
            central_proposal(f"catalog_{index}", f"body {index}"),
            decision(f"body {index}"),
        )
        created.append(receipt["canonical_resource_id"])
    first = repository.list_generated_route_assets(
        principal,
        route_scope="design_thinking",
        cursor=0,
        limit=37,
    )
    snapshot_id = first["catalog_snapshot_id"]
    items = list(first["items"])
    cursor = first["next_cursor"]
    while cursor is not None:
        page = repository.list_generated_route_assets(
            principal,
            route_scope="design_thinking",
            cursor=cursor,
            limit=37,
            catalog_snapshot_id=snapshot_id,
        )
        items.extend(page["items"])
        cursor = page["next_cursor"]
    assert len(items) == 101

    target = created[0]
    target_heads = repository.get_heads(target)
    generation = target_heads["generation"]
    target_revision = target_heads["latest_owner"]
    delete_command = {
        "command_id": "delete_catalog_target",
        "route_scope": "design_thinking",
        "canonical_resource_id": target,
        "operation": "delete",
        "expected_head_generation": generation,
        "expected_lifecycle_epoch": 1,
        "exact_canonical_revision": target_revision["canonical_revision"],
        "exact_canonical_content_hash": target_revision[
            "canonical_content_hash"
        ],
    }
    delete_command["command_payload_hash"] = generated_command_payload_hash(delete_command)
    assert repository.apply_control_transition(principal, delete_command)["outcome"] == "purge_pending"
    high = repository.read_change_feed(
        principal, route_scope="design_thinking", cursor=first["reconciliation_high_watermark"]
    )["high_watermark"]
    repository.compact_change_feed("design_thinking", retain_from_cursor=high)
    gap = repository.read_change_feed(principal, route_scope="design_thinking", cursor=0)
    refreshed = repository.list_generated_route_assets(principal, route_scope="design_thinking", limit=200)
    tombstone = next(item for item in refreshed["items"] if item["canonical_resource_id"] == target)
    assert gap["requires_catalog_reconcile"] is True
    assert tombstone["lifecycle_status"] == "deleted_tombstone"
