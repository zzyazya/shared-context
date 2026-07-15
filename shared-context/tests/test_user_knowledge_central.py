from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import shared_context.central.user_knowledge as user_knowledge_module

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedProposalEngine,
)
from shared_context.central.user_knowledge import (
    CentralUserBudgetExceeded,
    CentralUserBudgetLedger,
    CentralUserReplayCleanupError,
    CentralUserReplayInvalidated,
    UserKnowledgeGeneratedStrategy,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.generated_assets.proposals import proposal_payload_hash


def principal(user_id: str = "gz1001", endpoint_id: str = "device-a") -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(user_id=user_id, endpoint_id=endpoint_id, team_id="team-a")


def proposal(
    directory: GovernedScopeDirectory,
    *,
    proposal_id: str,
    local_id: str,
    content: str,
    owner: AuthenticatedPrincipal,
    anchor: str = "unity low bug architecture",
    canonical_resource_id: str = "",
    owner_action: str = "none",
    change_kind: str = "create",
) -> dict:
    scope = directory.resolve_owner_private_scope(owner)
    value = {
        "proposal_id": proposal_id,
        "route_scope": "user_distillation",
        "local_resource_id": local_id,
        "local_revision": 1,
        "local_content_hash": sha256_text(content),
        "proposed_content_body": content,
        "resource_type": "user_method_playbook",
        "owner_user_id": owner.user_id,
        "origin_endpoint_id": owner.endpoint_id,
        "canonical_resource_id": canonical_resource_id,
        "base_canonical_revision": 0,
        "base_canonical_content_hash": "",
        "route_payload": {
            "schema_version": "user_knowledge_change.v1",
            "acl_partition": {"kind": "owner_private", "owner_user_id": owner.user_id},
            "manifest": {
                "title": "Unity 低 Bug 架构方法",
                "summary": "通过约束、分层和质量门降低缺陷。",
                "work_domain": "technology",
                "candidate_anchor": anchor,
                "governed_scope_applications": [
                    {
                        "scope_ref": scope.scope_ref,
                        "scope_role": "primary",
                        "transfer_basis": "current_work_application",
                        "safety_generalization_hash": "",
                    }
                ],
                "problem_types": ["architecture_quality"],
                "question_types": ["apply_method"],
                "future_use_questions": ["他怎样设计 Unity 架构来降低 Bug？"],
                "claim_basis": "observed_pattern",
                "confirmation_state": "inferred",
                "maintenance_state": "clean",
            },
            "candidate_match_keys": {
                "anchor": anchor,
                "domain": "technology",
                "problem_types": ["architecture_quality"],
            },
            "change_kind": change_kind,
            "claim_basis": "owner_correction" if owner_action == "correct" else "observed_pattern",
            "owner_action": owner_action,
            "scope_application_attestations": [
                {
                    "scope_ref": scope.scope_ref,
                    "scope_role": "primary",
                    "transfer_basis": "current_work_application",
                    "safety_generalization_hash": "",
                    "expected_acl_version": scope.acl_version,
                    "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
                    "coverage_digest": sha256_text("coverage"),
                    "evidence_count": 2,
                    "evidence_mode": "demonstrated_workflow",
                }
            ],
            "coverage_digest": sha256_text("coverage"),
            "evidence_count": 2,
            "evidence_mode": "demonstrated_workflow",
            "relation_refs": [],
            "method_component_refs": [],
        },
        "source_fingerprints": [sha256_text("coverage")],
        "governance_run_id": proposal_id,
        "submitted_at": "2026-07-14T10:00:00+08:00",
    }
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    return value


def process_one(engine: GeneratedProposalEngine, owner: AuthenticatedPrincipal, value: dict) -> dict:
    assert engine.submit(owner, value)["status"] == "proposal_submitted"
    claimed = engine.claim("user_distillation", "worker-a", limit=1)
    assert len(claimed) == 1
    return engine.process(
        owner,
        value["proposal_id"],
        route_scope="user_distillation",
        lease_token=claimed[0]["status"]["lease_token"],
    )


@pytest.mark.parametrize(
    ("removed_field", "field_location"),
    [
        ("projection_digest", "proposal"),
        ("role", "method_component"),
        ("required", "method_component"),
    ],
)
def test_removed_user_proposal_aliases_fail_before_any_pending_effect(
    tmp_path: Path,
    removed_field: str,
    field_location: str,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    analyzer_calls = 0

    def analyzer(_payload: dict[str, Any], _limit: int) -> dict[str, Any]:
        nonlocal analyzer_calls
        analyzer_calls += 1
        return {"decision": "new"}

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    owner = principal()
    value = proposal(
        directory,
        proposal_id=f"removed-{removed_field}",
        local_id=f"local-removed-{removed_field}",
        content="# Clean-cut User proposal",
        owner=owner,
    )
    if field_location == "proposal":
        value[removed_field] = "sha256:removed-projection-alias"
        expected_path = f"proposal.{removed_field}"
    else:
        value["route_payload"]["method_component_refs"] = [
            {
                "component_ref_id": "component-a",
                "component_target": {
                    "kind": "unresolved_contract_ref",
                    "contract_ref": "component-contract-a",
                },
                "component_role": "learning_plan_template",
                "component_kind": "template",
                "requiredness": "required",
                removed_field: "removed-alias-must-not-be-read",
            }
        ]
        expected_path = f"route_payload.method_component_refs[].{removed_field}"
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    before = {
        path.relative_to(paths.team_root).as_posix(): path.read_bytes()
        for path in paths.team_root.rglob("*")
        if path.is_file()
    }

    with pytest.raises(
        ValueError,
        match=re.escape(f"user_proposal_unknown_field:{expected_path}"),
    ):
        engine.submit(owner, value)

    after = {
        path.relative_to(paths.team_root).as_posix(): path.read_bytes()
        for path in paths.team_root.rglob("*")
        if path.is_file()
    }
    assert after == before
    assert analyzer_calls == 0
    assert list(engine._pending_root("user_distillation").glob("*.json")) == []
    assert not engine._status_path(
        "user_distillation",
        value["proposal_id"],
    ).exists()


@pytest.mark.parametrize(
    "field_location",
    [
        "top_level_unknown",
        "route_payload_unknown",
        "manifest_unknown",
        "attestation_unknown",
        "relation_unknown",
        "component_unknown",
    ],
)
def test_user_proposal_ingress_is_recursively_closed_before_pending_write(
    tmp_path: Path,
    field_location: str,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda _payload, _max_completion_tokens: {"decision": "new"},
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    owner = principal()
    value = proposal(
        directory,
        proposal_id=f"raw-text-{field_location}",
        local_id=f"local-{field_location}",
        content="# Safe structured card",
        owner=owner,
    )
    sentinel = "OWNER_RAW_TEXT_MUST_NEVER_REACH_CENTRAL_PENDING"
    if field_location == "top_level_unknown":
        value["raw_owner_statement_v2"] = sentinel
    elif field_location == "route_payload_unknown":
        value["route_payload"]["conversation_blob"] = sentinel
    elif field_location == "manifest_unknown":
        value["route_payload"]["manifest"]["conversation_blob"] = sentinel
    elif field_location == "attestation_unknown":
        value["route_payload"]["scope_application_attestations"][0][
            "conversation_blob"
        ] = sentinel
    elif field_location == "relation_unknown":
        value["route_payload"]["relation_refs"] = [
            {
                "relation_type": "supports",
                "target": {
                    "kind": "unresolved_relation_contract",
                    "contract_ref": "relation-contract-a",
                },
                "conversation_blob": sentinel,
            }
        ]
    else:
        value["route_payload"]["method_component_refs"] = [
            {
                "component_ref_id": "component-a",
                "component_target": {
                    "kind": "unresolved_contract_ref",
                    "contract_ref": "component-contract-a",
                },
                "conversation_blob": sentinel,
            }
        ]
    value["proposal_payload_hash"] = proposal_payload_hash(value)

    with pytest.raises(ValueError, match="user_proposal_unknown_field"):
        engine.submit(owner, value)

    assert all(
        sentinel not in path.read_text(encoding="utf-8")
        for path in paths.team_root.rglob("*.json")
    )


def test_user_proposal_rejects_one_character_over_content_limit_before_write(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    calls = 0

    def analyzer(_payload: dict[str, Any], _limit: int) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {"decision": "new"}

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    owner = principal()
    value = proposal(
        directory,
        proposal_id="oversized-user-proposal",
        local_id="local-oversized",
        content="X" * 24_001,
        owner=owner,
    )
    value["proposal_payload_hash"] = proposal_payload_hash(value)

    with pytest.raises(ValueError, match="user_proposal_content_limit_exceeded"):
        engine.submit(owner, value)

    assert calls == 0
    assert not list(paths.team_root.rglob("*oversized-user-proposal*.json"))


def test_central_owner_budget_refunds_unused_tokens_and_is_shared_across_endpoints(
    tmp_path: Path,
) -> None:
    ledger = CentralUserBudgetLedger(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    first = ledger.reserve(
        reservation_id="owner-call-a",
        owner_user_id="gz1001",
        operation="endpoint-a-maintenance",
        input_tokens=80,
        output_tokens=80,
        max_calls=2,
        max_input_tokens=100,
        max_output_tokens=100,
    )
    assert first["state"] == "reserved"
    ledger.mark_inflight("owner-call-a")
    ledger.settle(
        "owner-call-a",
        input_tokens=10,
        output_tokens=10,
        state="settled",
        result={"decision": "new"},
    )

    # A second endpoint for the same verified owner consumes the same owner-day
    # ledger, but it can use the capacity released by the first actual usage.
    second = ledger.reserve(
        reservation_id="owner-call-b",
        owner_user_id="gz1001",
        operation="endpoint-b-maintenance",
        input_tokens=80,
        output_tokens=80,
        max_calls=2,
        max_input_tokens=100,
        max_output_tokens=100,
    )
    assert second["state"] == "reserved"
    with pytest.raises(
        CentralUserBudgetExceeded,
        match="central_owner_day_budget_exhausted",
    ):
        ledger.reserve(
            reservation_id="owner-call-c",
            owner_user_id="gz1001",
            operation="endpoint-c-maintenance",
            input_tokens=1,
            output_tokens=1,
            max_calls=2,
            max_input_tokens=100,
            max_output_tokens=100,
        )


def test_central_user_analysis_replays_settled_result_without_second_llm_call(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    calls: list[str] = []

    def analyzer(_payload: dict, max_completion_tokens: int) -> dict:
        assert max_completion_tokens == 2_000
        calls.append("called")
        return {"decision": "new", "canonical_content": "# 方法\n\n先调研。"}

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    owner = principal()
    value = proposal(
        directory,
        proposal_id="budget-replay",
        local_id="local-budget-replay",
        content="# 方法\n\n先调研。",
        owner=owner,
    )

    first = strategy._analyze(value, None, [], owner)
    second = strategy._analyze(value, None, [], owner)

    assert first == second
    assert calls == ["called"]


def test_replay_relation_invalidation_survives_checkpoint_crash_and_erases_raw_bytes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    ledger = CentralUserBudgetLedger(paths)
    sentinel = "CENTRAL_BUDGET_REPLAY_SENTINEL_7F3A"
    relations = {
        "proposal_id": ["proposal-delete-a"],
        "proposal_payload_hash": [sha256_text("proposal-delete-a")],
        "canonical_resource_id": ["canonical-delete-a"],
        "evidence_attestation_ref": [sha256_text("attestation-delete-a")],
    }
    ledger.reserve(
        reservation_id="reservation-delete-a",
        owner_user_id="gz1001",
        operation="canonical_maintenance",
        input_tokens=100,
        output_tokens=100,
        replay_relations=relations,
    )
    ledger.mark_inflight("reservation-delete-a")
    result = {"decision": "evolve", "canonical_content": sentinel}
    ledger.settle(
        "reservation-delete-a",
        input_tokens=100,
        output_tokens=100,
        state="settled",
        result=result,
    )
    assert sentinel.encode() in b"".join(
        path.read_bytes() for path in ledger.db_path.parent.glob("central-budget.db*")
    )

    original_checkpoint = user_knowledge_module.secure_checkpoint_runtime_sqlite

    def crash_after_commit(_path: Path) -> None:
        raise RuntimeError("simulated_checkpoint_crash")

    monkeypatch.setattr(
        user_knowledge_module,
        "secure_checkpoint_runtime_sqlite",
        crash_after_commit,
    )
    with pytest.raises(
        CentralUserReplayCleanupError,
        match="central_budget_replay_secure_checkpoint_failed",
    ):
        ledger.invalidate_replay_relations(
            owner_user_id="gz1001",
            replay_relations={"canonical_resource_id": ["canonical-delete-a"]},
            reason="owner_deleted_canonical_card",
        )

    monkeypatch.setattr(
        user_knowledge_module,
        "secure_checkpoint_runtime_sqlite",
        original_checkpoint,
    )
    repaired = ledger.invalidate_replay_relations(
        owner_user_id="gz1001",
        replay_relations={"canonical_resource_id": ["canonical-delete-a"]},
        reason="owner_deleted_canonical_card",
    )
    assert repaired["matched_reservations"] == 1
    row = ledger.get("reservation-delete-a")
    assert row is not None
    assert row["state"] == "settled"
    assert row["result_state"] == "compacted"
    assert row["result_json"] == ""
    assert row["result_hash"] == sha256_text(
        user_knowledge_module.canonical_json(result)
    )

    # A late duplicate settlement is idempotent but cannot repopulate payload.
    ledger.settle(
        "reservation-delete-a",
        input_tokens=100,
        output_tokens=100,
        state="settled",
        result=result,
    )
    with pytest.raises(
        CentralUserReplayInvalidated,
        match="central_budget_replay_relation_invalidated",
    ):
        ledger.reserve(
            reservation_id="reservation-delete-b",
            owner_user_id="gz1001",
            operation="canonical_maintenance",
            input_tokens=100,
            output_tokens=100,
            replay_relations=relations,
        )

    inflight_relations = {"evidence_claim_id": ["claim-racing-delete"]}
    ledger.reserve(
        reservation_id="reservation-inflight-delete",
        owner_user_id="gz1001",
        operation="canonical_maintenance",
        input_tokens=100,
        output_tokens=100,
        replay_relations=inflight_relations,
    )
    ledger.mark_inflight("reservation-inflight-delete")
    ledger.invalidate_replay_relations(
        owner_user_id="gz1001",
        replay_relations=inflight_relations,
        reason="owner_deleted_evidence",
    )
    with pytest.raises(
        CentralUserBudgetExceeded,
        match="central_budget_settlement_conflict",
    ):
        ledger.settle(
            "reservation-inflight-delete",
            input_tokens=100,
            output_tokens=100,
            state="settled",
            result={"decision": "new", "canonical_content": sentinel},
        )
    inflight = ledger.get("reservation-inflight-delete")
    assert inflight is not None and inflight["state"] == "unknown"
    assert inflight["result_json"] == ""
    assert sentinel.encode() not in b"".join(
        path.read_bytes() for path in ledger.db_path.parent.glob("central-budget.db*")
    )


def test_review_discard_repairs_post_commit_cleanup_crash_without_replaying_llm(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    owner = principal()
    sentinel = "REVIEW_DISCARD_REPLAY_SENTINEL_91C2"
    calls: list[str] = []

    def analyzer(payload: dict[str, Any], _limit: int) -> dict[str, Any]:
        calls.append(str(payload["proposal"]["proposal_id"]))
        return {
            "decision": "conflict",
            "candidate_canonical_resource_id": payload["candidates"][0][
                "canonical_resource_id"
            ],
            "canonical_content": sentinel,
            "reason": "owner_review_required",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(
        repository,
        {"user_distillation": strategy},
    )
    first = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="discard-base",
            local_id="local-discard-base",
            content="# 方法\n\n先调研，再实现。",
            owner=owner,
        ),
    )
    conflicting = proposal(
        directory,
        proposal_id="discard-conflict",
        local_id="local-discard-conflict",
        content="# 方法\n\n跳过调研，直接实现。",
        owner=owner,
    )
    original_finalize = strategy.finalize_commit

    def crash_before_cleanup(*_args: Any, **_kwargs: Any) -> None:
        raise RuntimeError("simulated_finalize_crash")

    monkeypatch.setattr(strategy, "finalize_commit", crash_before_cleanup)
    with pytest.raises(RuntimeError, match="simulated_finalize_crash"):
        process_one(engine, owner, conflicting)
    monkeypatch.setattr(strategy, "finalize_commit", original_finalize)

    original_receipt = repository.coordinator.read_terminal_receipt(
        conflicting["proposal_id"],
        proposal_payload_hash=conflicting["proposal_payload_hash"],
    )["receipt_payload"]
    assert original_receipt["outcome"] == "review_required"
    operation_id = sha256_text(
        f"central-user-proposal:{conflicting['proposal_id']}:"
        f"{conflicting['proposal_payload_hash']}"
    )
    reservation_id = sha256_text(f"{operation_id}:attempt:0")
    assert strategy.budget.get(reservation_id)["result_state"] == "replayable"

    command = {
        "review_command_id": "discard-review-command",
        "route_scope": "user_distillation",
        "proposal_id": conflicting["proposal_id"],
        "proposal_payload_hash": conflicting["proposal_payload_hash"],
        "expected_receipt_cursor": original_receipt["receipt_cursor"],
        "action": "discard",
    }
    original_checkpoint = user_knowledge_module.secure_checkpoint_runtime_sqlite
    checkpoint_calls = 0

    def fail_first_checkpoint(path: Path) -> None:
        nonlocal checkpoint_calls
        checkpoint_calls += 1
        if checkpoint_calls == 1:
            raise RuntimeError("simulated_checkpoint_crash")
        original_checkpoint(path)

    monkeypatch.setattr(
        user_knowledge_module,
        "secure_checkpoint_runtime_sqlite",
        fail_first_checkpoint,
    )
    with pytest.raises(CentralUserReplayCleanupError):
        engine.resolve_review(owner, command)
    resolved = engine.resolve_review(owner, command)
    assert engine.resolve_review(owner, command) == resolved
    assert resolved["resolved_action"] == "discard"
    assert checkpoint_calls >= 3
    row = strategy.budget.get(reservation_id)
    assert row is not None and row["result_state"] == "compacted"
    assert row["result_json"] == ""
    assert sentinel.encode() not in b"".join(
        path.read_bytes()
        for path in strategy.budget.db_path.parent.glob("central-budget.db*")
    )

    with pytest.raises(CentralUserReplayInvalidated):
        strategy._analyze(
            conflicting,
            repository.get_manifest(first["canonical_resource_id"]),
            [repository.get_manifest(first["canonical_resource_id"])],
            owner,
        )
    assert calls == ["discard-conflict"]


def test_central_user_analysis_forwards_reserved_output_cap_to_steward(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    captured: dict[str, int | str] = {}

    def steward(
        task: str,
        _payload: dict,
        _timeout: float | None = None,
        *,
        max_completion_tokens: int,
    ) -> dict:
        captured["task"] = task
        captured["max_completion_tokens"] = max_completion_tokens
        return {"decision": "new", "canonical_content": "# 方法\n\n先调研。"}

    monkeypatch.setattr(
        "shared_context.central.user_knowledge.central_steward_json",
        steward,
    )
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
    )
    owner = principal()
    value = proposal(
        directory,
        proposal_id="central-hard-output-cap",
        local_id="local-central-hard-output-cap",
        content="# 方法\n\n先调研。",
        owner=owner,
    )

    result = strategy._analyze(value, None, [], owner)

    assert result["decision"] == "new"
    assert captured == {
        "task": "user_knowledge_canonical_maintenance.v1",
        "max_completion_tokens": 2_000,
    }


def test_same_owner_cross_endpoint_proposals_converge_and_cross_owner_never_merges(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)

    def analyzer(payload, max_completion_tokens):
        assert max_completion_tokens == 2_000
        return {
            "decision": "evolve",
            "candidate_canonical_resource_id": payload["candidates"][0]["canonical_resource_id"],
            "canonical_content": payload["proposal"]["proposed_content_body"],
            "reason": "same owner and method object",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    first_owner = principal()
    first = process_one(
        engine,
        first_owner,
        proposal(
            directory,
            proposal_id="proposal-a",
            local_id="local-a",
            content="# 方法\n\n先约束依赖，再设置质量门。",
            owner=first_owner,
        ),
    )
    canonical_id = first["canonical_resource_id"]
    second_owner_endpoint = principal(endpoint_id="device-b")
    second_content = "# 方法\n\n先约束依赖，再分层验证并设置质量门。"
    second_value = proposal(
        directory,
        proposal_id="proposal-b",
        local_id="local-b",
        content=second_content,
        owner=second_owner_endpoint,
    )
    second = process_one(
        engine,
        second_owner_endpoint,
        second_value,
    )
    assert second["canonical_resource_id"] == canonical_id
    operation_id = sha256_text(
        f"central-user-proposal:{second_value['proposal_id']}:"
        f"{second_value['proposal_payload_hash']}"
    )
    reservation = strategy.budget.get(
        sha256_text(f"{operation_id}:attempt:0")
    )
    assert reservation is not None
    assert reservation["state"] == "settled"
    assert reservation["result_state"] == "compacted"
    assert reservation["result_json"] == ""
    assert reservation["result_hash"]
    assert second_content.encode() not in strategy.budget.db_path.read_bytes()
    assert second["accepted_canonical_revision"] == 2

    other_owner = principal("gz1002", "device-c")
    third = process_one(
        engine,
        other_owner,
        proposal(
            directory,
            proposal_id="proposal-c",
            local_id="local-c",
            content="# 方法\n\n另一个人的同名方法。",
            owner=other_owner,
        ),
    )
    assert third["canonical_resource_id"] != canonical_id


def test_same_content_duplicate_creates_revision_for_new_endpoint_attestation_only(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )

    def analyzer(_payload, _max_completion_tokens):
        raise AssertionError("same-content metadata merge must not call LLM")

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    engine = GeneratedProposalEngine(
        repository,
        {"user_distillation": strategy},
    )
    content = "# 方法\n\n先约束依赖，再设置质量门。"
    endpoint_a = principal(endpoint_id="device-a")
    first = process_one(
        engine,
        endpoint_a,
        proposal(
            directory,
            proposal_id="same-content-a",
            local_id="local-same-content-a",
            content=content,
            owner=endpoint_a,
        ),
    )
    canonical_id = first["canonical_resource_id"]
    endpoint_b = principal(endpoint_id="device-b")
    second = process_one(
        engine,
        endpoint_b,
        proposal(
            directory,
            proposal_id="same-content-b",
            local_id="local-same-content-b",
            content=content,
            owner=endpoint_b,
        ),
    )

    assert second["canonical_resource_id"] == canonical_id
    assert second["accepted_canonical_revision"] == 2
    assert second["accepted_canonical_content_hash"] == first[
        "accepted_canonical_content_hash"
    ]
    first_metadata = repository.get_revision_metadata(canonical_id, 1)
    second_metadata = repository.get_revision_metadata(canonical_id, 2)
    assert first_metadata is not None and second_metadata is not None
    first_attestations = first_metadata["revision_manifest_snapshot"][
        "evidence_attestations"
    ]
    second_attestations = second_metadata["revision_manifest_snapshot"][
        "evidence_attestations"
    ]
    assert len(first_attestations) == 1
    assert {
        item["endpoint_subject_hash"] for item in second_attestations
    } == {
        sha256_text(f"{endpoint_a.user_id}:{endpoint_a.endpoint_id}"),
        sha256_text(f"{endpoint_b.user_id}:{endpoint_b.endpoint_id}"),
    }

    third = process_one(
        engine,
        endpoint_b,
        proposal(
            directory,
            proposal_id="same-content-b-replay-fact",
            local_id="local-same-content-b-replay-fact",
            content=content,
            owner=endpoint_b,
        ),
    )
    assert third["accepted_canonical_revision"] == 2
    assert repository.get_manifest(canonical_id)[
        "latest_canonical_revision"
    ] == 2


def test_conflict_is_review_required_and_supersede_requires_owner_correction(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    owner = principal()
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda payload, _max_completion_tokens: {
            "decision": "conflict",
            "candidate_canonical_resource_id": payload["candidates"][0]["canonical_resource_id"],
            "reason": "same phrase, incompatible method boundary",
        },
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    first = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="proposal-a",
            local_id="local-a",
            content="# 方法\n\n先调研，再实现。",
            owner=owner,
        ),
    )
    conflicting = proposal(
        directory,
        proposal_id="proposal-b",
        local_id="local-b",
        content="# 方法\n\n完全跳过调研，直接实现。",
        owner=owner,
    )
    receipt = process_one(engine, owner, conflicting)
    assert receipt["outcome"] == "review_required"
    assert receipt["route_decision_code"] == "conflict"

    invalid_supersede = proposal(
        directory,
        proposal_id="proposal-c",
        local_id="local-c",
        content="# 方法\n\n不再采用旧方法。",
        owner=owner,
        canonical_resource_id=first["canonical_resource_id"],
        change_kind="supersede",
    )
    with pytest.raises(PermissionError, match="supersede"):
        strategy.validate_proposal(invalid_supersede, owner)
