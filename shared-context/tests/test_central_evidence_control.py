from __future__ import annotations

from copy import deepcopy
from pathlib import Path

import pytest
import shared_context.central.user_control as user_control_module

from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetValidationError,
    GeneratedProposalEngine,
    generated_command_payload_hash,
)
from shared_context.central.user_control import UserKnowledgeControlPlane
from shared_context.central.user_handbook import HandbookQuery, UserCollaborationHandbook
from shared_context.central.user_knowledge import (
    CentralUserReplayInvalidated,
    UserKnowledgeGeneratedStrategy,
    local_resource_revision_ref,
)
from shared_context.contracts.governance import (
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from helpers import NoArtifactOwnerControl
from test_user_knowledge_central import (
    active_shared_head,
    canonical_projection,
    new_analysis,
    process_one,
    proposal,
)


def _registered_owner(
    credentials: EndpointCredentialRegistry,
    *,
    endpoint_id: str = "device-a",
):
    return credentials.register(
        endpoint_id=endpoint_id,
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret=f"secret-{endpoint_id}",
    )


def _latest_control(
    repository: CentralGeneratedAssetRepository,
    local_resource_id: str,
    canonical_resource_id: str,
    revoked_attestation_ref: str,
) -> dict:
    heads = repository.get_heads(canonical_resource_id)
    _, latest = active_shared_head(repository, canonical_resource_id)
    manifest = repository.get_manifest(canonical_resource_id)
    return {
        "local_resource_id": local_resource_id,
        "exact_local_revision": 1,
        "exact_local_content_hash": sha256_text(local_resource_id),
        "expected_local_control_revision": 1,
        "expected_local_head_generation": 1,
        "expected_local_lifecycle_epoch": 1,
        "canonical_control": {
            "canonical_resource_id": canonical_resource_id,
            "exact_canonical_revision": int(latest["canonical_revision"]),
            "exact_canonical_content_hash": str(
                latest["canonical_content_hash"]
            ),
            "expected_canonical_head_generation": int(heads["generation"]),
            "expected_canonical_lifecycle_epoch": int(
                manifest["lifecycle_epoch"]
            ),
            "revoked_attestation_refs": [revoked_attestation_ref],
        }
    }


def test_delete_evidence_preflights_all_cards_then_recomputes_canonical_maintenance(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    credentials = EndpointCredentialRegistry(paths)
    owner_a = credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="secret-a",
    )
    owner_b = credentials.register(
        endpoint_id="device-b",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="secret-b",
    )
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)

    def analyzer(payload: dict, max_completion_tokens: int) -> dict:
        assert max_completion_tokens == 2_000
        anchor = payload["proposal"]["manifest"]["candidate_anchor"]
        match = next(
            (
                item
                for item in payload["candidates"]
                if item.get("candidate_anchor") == anchor
            ),
            None,
        )
        if match is None:
            return {
                "decision": "new",
                "route_classification": "person_knowledge",
                "candidate_canonical_resource_id": "",
                "canonical_content": payload["proposal"][
                    "proposed_content_body"
                ],
                "canonical_projection": canonical_projection(payload),
                "reason": "first canonical card",
            }
        return {
            "decision": "evolve",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": match[
                "canonical_resource_id"
            ],
            "canonical_content": payload["proposal"][
                "proposed_content_body"
            ],
            "canonical_projection": canonical_projection(payload),
            "reason": "same owner knowledge object",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    stale_card = process_one(
        engine,
        owner_a,
        proposal(
            directory,
            proposal_id="evidence-stale-card",
            local_id="local-stale-card",
            content="# 方法\n\n先做调研，再设置质量门。",
            owner=owner_a,
            anchor="evidence stale method",
        ),
    )["canonical_resource_id"]
    clean_first = process_one(
        engine,
        owner_a,
        proposal(
            directory,
            proposal_id="evidence-clean-card-a",
            local_id="local-clean-card-a",
            content="# 方法\n\n先比较方案，再设置质量门。",
            owner=owner_a,
            anchor="evidence clean method",
        ),
    )
    clean_card = clean_first["canonical_resource_id"]
    second_proposal = proposal(
        directory,
        proposal_id="evidence-clean-card-b",
        local_id="local-clean-card-b",
        content="# 方法\n\n先比较方案，再验证质量门。",
        owner=owner_b,
        anchor="evidence clean method",
    )
    process_one(engine, owner_b, second_proposal)

    endpoint_a_hash = sha256_text(
        f"{owner_a.user_id}:{owner_a.endpoint_id}"
    )

    def endpoint_a_attestation(canonical_id: str) -> str:
        manifest = repository.get_manifest(canonical_id)
        return next(
            str(item["attestation_ref"])
            for item in manifest["evidence_attestations"]
            if item["endpoint_subject_hash"] == endpoint_a_hash
            and item.get("state", "active") == "active"
        )

    stale_control = _latest_control(
        repository,
        "local-stale-card",
        stale_card,
        endpoint_a_attestation(stale_card),
    )
    clean_control = _latest_control(
        repository,
        "local-clean-card-a",
        clean_card,
        endpoint_a_attestation(clean_card),
    )
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
    )

    stale_clean_control = deepcopy(clean_control)
    stale_clean_control["canonical_control"][
        "expected_canonical_head_generation"
    ] = 999
    stale_request = {
        "command_id": "delete-evidence-stale-cas",
        "operation": "delete_evidence",
        "evidence_claim_ids": ["opaque-claim-a"],
        "expected_ledger_revisions": [1],
        "affected_card_controls": [
            stale_control,
            stale_clean_control,
        ],
    }
    stale_receipt = control.submit(owner_a, stale_request)
    assert stale_receipt["outcome"] == "review_required"
    assert repository.get_manifest(stale_card)["maintenance_state"] == "clean"
    assert all(
        item.get("state", "active") == "active"
        for item in repository.get_manifest(stale_card)["evidence_attestations"]
    )

    missing_canonical = deepcopy(stale_control)
    missing_canonical["canonical_control"] = {}
    rejected = control.submit(
        owner_a,
        {
            "command_id": "delete-evidence-empty-canonical-plan",
            "operation": "delete_evidence",
            "evidence_claim_ids": ["opaque-claim-a"],
            "expected_ledger_revisions": [1],
            "affected_card_controls": [missing_canonical],
        },
    )
    assert rejected["outcome"] == "rejected"
    assert "canonical_control_fields_invalid" in rejected["reason"]
    assert (
        control.get_deletion_status(
            owner_a,
            "delete-evidence-empty-canonical-plan",
        )
        is None
    )
    assert all(
        item.get("state", "active") == "active"
        for item in repository.get_manifest(stale_card)["evidence_attestations"]
    )

    first_heads_before_toctou = repository.get_heads(stale_card)
    first_attestations_before_toctou = deepcopy(
        repository.get_manifest(stale_card)["evidence_attestations"]
    )
    original_execute = repository.coordinator.execute
    injected_second_card_update = False

    def conflict_after_batch_planning(plan):
        nonlocal injected_second_card_update
        if (
            not injected_second_card_update
            and plan.metadata.get("control_operation")
            == "atomic_control_batch"
        ):
            injected_second_card_update = True
            second_heads = repository.get_heads(clean_card)
            second_manifest = repository.get_manifest(clean_card)
            _, second_latest = active_shared_head(
                repository,
                clean_card,
            )
            concurrent = {
                "command_id": "concurrent-second-card-control",
                "route_scope": "user_distillation",
                "canonical_resource_id": clean_card,
                "operation": "mark_clean",
                "expected_head_generation": int(second_heads["generation"]),
                "expected_lifecycle_epoch": int(
                    second_manifest["lifecycle_epoch"]
                ),
                "exact_canonical_revision": int(
                    second_latest["canonical_revision"]
                ),
                "exact_canonical_content_hash": str(
                    second_latest["canonical_content_hash"]
                ),
            }
            concurrent["command_payload_hash"] = (
                generated_command_payload_hash(concurrent)
            )
            repository.apply_control_transition(owner_a, concurrent)
        return original_execute(plan)

    monkeypatch.setattr(
        repository.coordinator,
        "execute",
        conflict_after_batch_planning,
    )
    toctou_receipt = control.submit(
        owner_a,
        {
            "command_id": "delete-evidence-second-card-toctou",
            "operation": "delete_evidence",
            "evidence_claim_ids": ["opaque-claim-toctou"],
            "expected_ledger_revisions": [1],
            "affected_card_controls": [stale_control, clean_control],
        },
    )
    assert injected_second_card_update is True
    assert toctou_receipt["outcome"] == "review_required"
    assert repository.get_heads(stale_card) == first_heads_before_toctou
    assert (
        repository.get_manifest(stale_card)["evidence_attestations"]
        == first_attestations_before_toctou
    )
    monkeypatch.setattr(repository.coordinator, "execute", original_execute)
    clean_control = _latest_control(
        repository,
        "local-clean-card-a",
        clean_card,
        endpoint_a_attestation(clean_card),
    )
    handbook = UserCollaborationHandbook(
        paths,
        generated_repository=repository,
        scope_directory=directory,
    )
    handbook.rebuild_index()
    handbook.rebuild_index()
    handbook_root = handbook.index_state_path.parent
    assert len(list((handbook_root / "generations").glob("*"))) >= 2
    original_handbook_purge = user_control_module.purge_user_handbook_index
    handbook_purge_attempts = 0

    def fail_first_handbook_purge(paths_value):
        nonlocal handbook_purge_attempts
        handbook_purge_attempts += 1
        if handbook_purge_attempts == 1:
            raise OSError("injected_canonical_evidence_handbook_purge_failure")
        return original_handbook_purge(paths_value)

    monkeypatch.setattr(
        user_control_module,
        "purge_user_handbook_index",
        fail_first_handbook_purge,
    )

    valid_command = {
        "command_id": "delete-evidence-valid",
        "operation": "delete_evidence",
        "evidence_claim_ids": ["opaque-claim-a"],
        "expected_ledger_revisions": [1],
        "affected_card_controls": [stale_control, clean_control],
    }
    retryable = control.submit(
        owner_a,
        valid_command,
    )
    assert retryable["phase"] == "retryable"
    assert "central_content_purge" not in retryable
    assert handbook_root.exists()
    completed = control.retry(owner_a, valid_command["command_id"])
    assert completed["central_control"] == "committed"
    assert completed["central_content_purge"] == "completed"
    assert handbook_purge_attempts == 2
    assert not handbook_root.exists()
    assert len(completed["generated_control_receipts"]) == 2
    assert repository.get_manifest(stale_card)["maintenance_state"] == "needs_refresh"
    assert repository.get_manifest(clean_card)["maintenance_state"] == "clean"

    committed_heads = {
        stale_card: repository.get_heads(stale_card),
        clean_card: repository.get_heads(clean_card),
    }
    with control.transaction() as connection:
        connection.execute(
            """
            UPDATE canonical_evidence_control_effects
            SET receipt_json=''
            WHERE command_id=?
            """,
            ("delete-evidence-valid",),
        )
    recovered_receipts = control._apply_canonical_evidence_controls(
        owner_a,
        {"command_id": "delete-evidence-valid"},
    )
    assert recovered_receipts == completed["generated_control_receipts"]
    assert repository.get_heads(stale_card) == committed_heads[stale_card]
    assert repository.get_heads(clean_card) == committed_heads[clean_card]

    unavailable = handbook.search(
        owner_a,
        HandbookQuery(
            owner_user_id=owner_a.user_id,
            text="evidence clean method",
        ),
    )
    assert unavailable["status"] == "unknown"
    assert unavailable["reason"] == "handbook_search_index_unavailable"
    maintained = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    ).process_once(limit_per_route=4)
    assert maintained["user_handbook_index"]["status"] == "rebuilt"
    assert handbook_root.exists()

    stale_search = handbook.search(
        owner_a,
        HandbookQuery(
            owner_user_id=owner_a.user_id,
            text="evidence stale method",
        ),
    )
    clean_search = handbook.search(
        owner_a,
        HandbookQuery(
            owner_user_id=owner_a.user_id,
            text="evidence clean method",
        ),
    )
    assert all(
        item["canonical_resource_id"] != stale_card
        for item in stale_search.get("results", [])
    )
    assert "results" in clean_search, clean_search
    assert any(
        item["canonical_resource_id"] == clean_card
        for item in clean_search["results"]
    )
    with pytest.raises(FileNotFoundError):
        repository.coordinator.resolve_committed_target(
            "indexes/generated-route-search/user_distillation/current.json"
        )
    assert not (
        paths.team_root
        / "indexes"
        / "generated-route-search"
        / "user_distillation"
    ).exists()
    with pytest.raises(
        GeneratedAssetValidationError,
        match="generated_search_route_scope_not_indexed",
    ):
        repository.search_resources(
            owner_a,
            route_scopes=("user_distillation",),
        )


def test_owner_card_delete_immediately_fences_and_erases_related_budget_replay(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    credentials = EndpointCredentialRegistry(paths)
    owner = _registered_owner(credentials)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda payload, _limit: new_analysis(payload),
    )
    engine = GeneratedProposalEngine(
        repository,
        {"user_distillation": strategy},
    )
    handbook_sentinel = "handbook_delete_sentinel_4a61"
    created = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="owner-delete-card",
            local_id="local-owner-delete-card",
            content=(
                "# 方法\n\n先约束依赖，再设置质量门。\n\n"
                + handbook_sentinel
            ),
            owner=owner,
            anchor="owner delete replay card",
        ),
    )
    canonical_id = str(created["canonical_resource_id"])
    sentinel = "OWNER_CARD_DELETE_BUDGET_SENTINEL_4A61"
    replay_relations = {"canonical_resource_id": [canonical_id]}
    strategy.budget.reserve(
        reservation_id="owner-delete-replay",
        owner_user_id=owner.user_id,
        operation="canonical_maintenance",
        input_tokens=100,
        output_tokens=100,
        replay_relations=replay_relations,
    )
    strategy.budget.mark_inflight("owner-delete-replay")
    strategy.budget.settle(
        "owner-delete-replay",
        input_tokens=100,
        output_tokens=100,
        state="settled",
        result={"decision": "evolve", "canonical_content": sentinel},
    )
    heads = repository.get_heads(canonical_id)
    manifest = repository.get_manifest(canonical_id)
    _, latest = active_shared_head(repository, canonical_id)
    handbook = UserCollaborationHandbook(
        paths,
        generated_repository=repository,
        scope_directory=directory,
    )
    handbook.rebuild_index()
    handbook.rebuild_index()
    handbook_root = handbook.index_state_path.parent
    assert len(list((handbook_root / "generations").glob("*"))) >= 2
    assert handbook_sentinel.encode() not in b"".join(
        path.read_bytes().lower()
        for path in handbook_root.rglob("*")
        if path.is_file()
    )
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
        budget=strategy.budget,
    )
    deleting = control.submit(
        owner,
        {
            "command_id": "owner-delete-card-command",
            "operation": "delete",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": canonical_id,
            },
            "expected_revision": int(latest["canonical_revision"]),
            "expected_content_hash": str(latest["canonical_content_hash"]),
            "expected_head_generation": int(heads["generation"]),
            "expected_lifecycle_epoch": int(manifest["lifecycle_epoch"]),
        },
    )
    assert deleting["central_content_purge"] == "completed"
    assert not handbook_root.exists()
    replay = strategy.budget.get("owner-delete-replay")
    assert replay is not None and replay["result_state"] == "compacted"
    assert replay["result_json"] == ""
    with pytest.raises(CentralUserReplayInvalidated):
        strategy.budget.reserve(
            reservation_id="owner-delete-replay-late",
            owner_user_id=owner.user_id,
            operation="canonical_maintenance",
            input_tokens=100,
            output_tokens=100,
            replay_relations=replay_relations,
        )
    assert sentinel.encode() not in b"".join(
        path.read_bytes()
        for path in strategy.budget.db_path.parent.glob("central-budget.db*")
    )


def test_owner_delete_stays_retryable_until_all_handbook_generations_are_removed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    credentials = EndpointCredentialRegistry(paths)
    owner = _registered_owner(credentials)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda payload, _limit: new_analysis(payload),
    )
    engine = GeneratedProposalEngine(
        repository,
        {"user_distillation": strategy},
    )
    created = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="owner-delete-handbook-retry",
            local_id="local-owner-delete-handbook-retry",
            content=(
                "# 方法\n\n"
                "HANDBOOK_DELETE_RETRY_SENTINEL_5D2A"
            ),
            owner=owner,
            anchor="owner delete handbook retry",
        ),
    )
    canonical_id = str(created["canonical_resource_id"])
    handbook = UserCollaborationHandbook(
        paths,
        generated_repository=repository,
        scope_directory=directory,
    )
    handbook.rebuild_index()
    handbook.rebuild_index()
    handbook_root = handbook.index_state_path.parent
    assert handbook_root.exists()
    heads = repository.get_heads(canonical_id)
    manifest = repository.get_manifest(canonical_id)
    _, latest = active_shared_head(repository, canonical_id)
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
        budget=strategy.budget,
    )
    original_purge = user_control_module.purge_user_handbook_index
    purge_attempts = 0

    def fail_once(paths_value):
        nonlocal purge_attempts
        purge_attempts += 1
        if purge_attempts == 1:
            raise OSError("injected_handbook_generation_sharing_failure")
        return original_purge(paths_value)

    monkeypatch.setattr(
        user_control_module,
        "purge_user_handbook_index",
        fail_once,
    )
    command = {
        "command_id": "owner-delete-handbook-retry-command",
        "operation": "delete",
        "target_resource_ref": {
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": canonical_id,
        },
        "expected_revision": int(latest["canonical_revision"]),
        "expected_content_hash": str(latest["canonical_content_hash"]),
        "expected_head_generation": int(heads["generation"]),
        "expected_lifecycle_epoch": int(manifest["lifecycle_epoch"]),
    }

    first = control.submit(owner, command)
    assert first["phase"] == "retryable"
    assert "central_content_purge" not in first
    assert control.get_deletion_status(owner, command["command_id"]) is None
    assert handbook_root.exists()

    retry = control.retry(owner, command["command_id"])
    assert retry["central_content_purge"] == "completed"
    assert purge_attempts == 2
    assert not handbook_root.exists()


def test_owner_evidence_delete_immediately_fences_local_and_attestation_replay(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    credentials = EndpointCredentialRegistry(paths)
    owner = _registered_owner(credentials)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda payload, _limit: new_analysis(payload),
    )
    attestation_ref = sha256_text("evidence-delete-attestation")
    relations = {
        "local_resource_revision": [
            local_resource_revision_ref(
                "local-evidence-delete",
                1,
                sha256_text("local-evidence-delete"),
            )
        ],
        "evidence_attestation_ref": [attestation_ref],
    }
    sentinel = "EVIDENCE_DELETE_BUDGET_SENTINEL_3B80"
    strategy.budget.reserve(
        reservation_id="evidence-delete-replay",
        owner_user_id=owner.user_id,
        operation="canonical_maintenance",
        input_tokens=100,
        output_tokens=100,
        replay_relations=relations,
    )
    strategy.budget.mark_inflight("evidence-delete-replay")
    strategy.budget.settle(
        "evidence-delete-replay",
        input_tokens=100,
        output_tokens=100,
        state="settled",
        result={"decision": "new", "canonical_content": sentinel},
    )
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
        budget=strategy.budget,
    )
    deleting = control.submit(
        owner,
        {
            "command_id": "evidence-delete-command",
            "operation": "delete_evidence",
            "evidence_claim_ids": ["opaque-evidence-claim"],
            "expected_ledger_revisions": [1],
            "affected_card_controls": [
                {
                    "local_resource_id": "local-evidence-delete",
                    "exact_local_revision": 1,
                    "exact_local_content_hash": sha256_text(
                        "local-evidence-delete"
                    ),
                    "expected_local_control_revision": 1,
                    "expected_local_head_generation": 1,
                    "expected_local_lifecycle_epoch": 1,
                }
            ],
        },
    )
    assert deleting["central_content_purge"] == "completed"
    replay = strategy.budget.get("evidence-delete-replay")
    assert replay is not None and replay["result_state"] == "compacted"
    assert replay["result_json"] == ""
    with pytest.raises(CentralUserReplayInvalidated):
        strategy.budget.reserve(
            reservation_id="evidence-delete-replay-late",
            owner_user_id=owner.user_id,
            operation="canonical_maintenance",
            input_tokens=100,
            output_tokens=100,
            replay_relations=relations,
        )
    future_revision = strategy.budget.reserve(
        reservation_id="evidence-delete-future-revision",
        owner_user_id=owner.user_id,
        operation="canonical_maintenance",
        input_tokens=100,
        output_tokens=100,
        replay_relations={
            "local_resource_revision": [
                local_resource_revision_ref(
                    "local-evidence-delete",
                    2,
                    sha256_text("local-evidence-delete-revised"),
                )
            ]
        },
    )
    assert future_revision["state"] == "reserved"
    assert sentinel.encode() not in b"".join(
        path.read_bytes()
        for path in strategy.budget.db_path.parent.glob("central-budget.db*")
    )


def test_delete_evidence_stays_retryable_until_handbook_is_physically_purged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    credentials = EndpointCredentialRegistry(paths)
    owner = _registered_owner(credentials)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda payload, _limit: new_analysis(payload),
    )
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
        budget=strategy.budget,
    )
    handbook = UserCollaborationHandbook(
        paths,
        generated_repository=repository,
        scope_directory=directory,
    )
    handbook.rebuild_index()
    handbook.rebuild_index()
    handbook_root = handbook.index_state_path.parent
    original_purge = user_control_module.purge_user_handbook_index
    purge_attempts = 0

    def fail_once(paths_value):
        nonlocal purge_attempts
        purge_attempts += 1
        if purge_attempts == 1:
            raise OSError("injected_evidence_handbook_purge_failure")
        return original_purge(paths_value)

    monkeypatch.setattr(
        user_control_module,
        "purge_user_handbook_index",
        fail_once,
    )
    command = {
        "command_id": "evidence-delete-handbook-retry",
        "operation": "delete_evidence",
        "evidence_claim_ids": ["opaque-evidence-handbook-retry"],
        "expected_ledger_revisions": [1],
        "affected_card_controls": [
            {
                "local_resource_id": "local-evidence-handbook-retry",
                "exact_local_revision": 1,
                "exact_local_content_hash": sha256_text(
                    "local-evidence-handbook-retry"
                ),
                "expected_local_control_revision": 1,
                "expected_local_head_generation": 1,
                "expected_local_lifecycle_epoch": 1,
            }
        ],
    }

    first = control.submit(owner, command)
    assert first["phase"] == "retryable"
    assert "central_content_purge" not in first
    assert control.get_deletion_status(owner, command["command_id"]) is None
    assert handbook_root.exists()
    retry = control.retry(owner, command["command_id"])
    assert retry["central_content_purge"] == "completed"
    assert purge_attempts == 2
    assert not handbook_root.exists()
