from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Mapping

import pytest
import shared_context.central.user_knowledge as user_knowledge_module

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedDecisionStaleError,
    GeneratedProposalEngine,
    GeneratedRouteDecision,
)
from shared_context.central.control_plane import CentralGovernanceControlPlane
from shared_context.central.user_knowledge import (
    CentralUserBudgetLedger,
    CentralUserBudgetStateError,
    CentralUserQuotaExceeded,
    CentralUserReplayCleanupError,
    CentralUserReplayInvalidated,
    UserKnowledgeGeneratedStrategy,
)
from shared_context.central.steward_llm import (
    CentralStewardLLMInvalidResponse,
    central_user_knowledge_messages,
    llm_doctor,
    reviewed_user_decision,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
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
    scope = directory.resolve_owner_team_handbook_scope(owner)
    safety_hash = sha256_text(
        f"route3-team:{owner.team_id}:{owner.user_id}"
    )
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
            "schema_version": "user_knowledge_change.v2",
            "acl_partition": {
                "kind": "project",
                "scope_ref": scope.scope_ref,
                "acl_version": scope.acl_version,
                "lifecycle_epoch": scope.lifecycle_epoch,
                "access_principals": [],
            },
            "manifest": {
                "title": "Unity 低 Bug 架构方法",
                "summary": "通过约束、分层和质量门降低缺陷。",
                "person_specific_delta": "owner 会把约束、分层和可验证质量门组合成稳定的架构方法。",
                "work_domain": "technology",
                "candidate_anchor": anchor,
                "governed_scope_applications": [
                    {
                        "scope_ref": scope.scope_ref,
                        "scope_role": "primary",
                        "transfer_basis": "route_team_publication",
                        "safety_generalization_hash": safety_hash,
                    }
                ],
                "domain_tags": ["unity", "architecture"],
                "transferable_application_contexts": ["Unity 架构设计"],
                "origin_examples": ["Unity 功能开发"],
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
                "question_types": ["apply_method"],
                "transferable_application_contexts": ["Unity 架构设计"],
                "future_use_questions": ["他怎样设计 Unity 架构来降低 Bug？"],
            },
            "change_kind": change_kind,
            "claim_basis": "owner_correction" if owner_action == "correct" else "observed_pattern",
            "owner_action": owner_action,
            "scope_application_attestations": [
                {
                    "scope_ref": scope.scope_ref,
                    "scope_role": "primary",
                    "transfer_basis": "route_team_publication",
                    "safety_generalization_hash": safety_hash,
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


def active_shared_head(
    repository: CentralGeneratedAssetRepository,
    canonical_resource_id: str,
) -> tuple[str, dict[str, Any]]:
    values = repository.get_heads(canonical_resource_id).get(
        "latest_shared",
        {},
    )
    for grant_id, value in sorted(dict(values).items()):
        if isinstance(value, dict) and value.get("state") == "active":
            return str(grant_id), dict(value)
    raise AssertionError("active shared head required")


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


def new_analysis(payload: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "decision": "new",
        "route_classification": "person_knowledge",
        "candidate_canonical_resource_id": "",
        "canonical_content": str(payload["proposal"]["proposed_content_body"]),
        "canonical_projection": canonical_projection(payload),
        "reason": "no existing canonical card covers this proposal",
    }


@pytest.mark.parametrize("code", ["new", "new_sense", "reclassify"])
def test_new_user_decision_never_binds_an_echoed_target(tmp_path, code):
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repo = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    strategy = UserKnowledgeGeneratedStrategy(repo, scope_directory=directory)
    item = proposal(directory, proposal_id="demo", local_id="demo", content="在提交前核对依赖", owner=principal())
    decision = new_analysis({"proposal": {**item["route_payload"], "proposed_content_body": item["proposed_content_body"]}})
    decision.update(decision=code, candidate_canonical_resource_id="unrelated")
    if code == "reclassify":
        decision.update(route_classification="generic_knowledge", canonical_content="")
    assert strategy._validate_analysis_result(decision, None, [])["candidate_canonical_resource_id"] == ""
    decision.update(decision="evolve", route_classification="person_knowledge")
    with pytest.raises(ValueError, match="outside_top_k"):
        strategy._validate_analysis_result(decision, None, [])


def analysis_reservation_id(
    strategy: UserKnowledgeGeneratedStrategy,
    value: Mapping[str, Any],
    current: Mapping[str, Any] | None,
    candidates: list[Mapping[str, Any]],
    owner: AuthenticatedPrincipal,
) -> str:
    payload = strategy._analysis_payload(
        value,
        current,
        candidates,
        owner,
    )
    operation_id = user_knowledge_module.user_analysis_operation_id(
        value,
        payload,
    )
    return sha256_text(f"{operation_id}:attempt:0")


def test_first_user_card_without_central_llm_stays_retryable_and_unpublished(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    owner = credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="secret-a",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )
    value = proposal(
        control.scope_directory,
        proposal_id="central-llm-required",
        local_id="local-central-llm-required",
        content="# Central LLM required\n\nNever publish this proposal as canonical without stewardship.",
        owner=owner,
    )
    assert control.proposal_engine.submit(owner, value)["status"] == (
        "proposal_submitted"
    )

    result = control.process_once(limit_per_route=1)
    status = control.proposal_engine.get_status(
        owner,
        route_scope="user_distillation",
        proposal_id=value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    )

    assert result["generated"]["user_distillation"] == {
        "claimed": 1,
        "completed": 0,
        "quota_deferred": 0,
        "quota_released": 0,
        "retryable": 1,
        "failed": 0,
    }
    assert status is not None
    assert status["phase"] == "retryable"
    assert str(status["last_error"]).startswith(
        "CentralStewardLLMUnavailable:api_key_missing:"
    )
    assert control.generated_repository.coordinator.read_terminal_receipt(
        value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    ) is None
    assert control.generated_repository.list_generated_route_assets(
        owner,
        route_scope="user_distillation",
    )["items"] == []


@pytest.mark.parametrize(("field", "invalid_field_value", "reason"), [
    ("summary", "先调研�再验证。", "user_central_invalid_text_quality"),
    ("person_specific_delta", "", "user_central_person_projection_incomplete"),
    ("future_use_questions", ["  "], "user_central_person_projection_incomplete"),
])
def test_invalid_central_projection_is_retryable_and_never_committed(
    tmp_path: Path,
    field, invalid_field_value, reason,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    owner = credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="secret-a",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )

    def corrupted_analyzer(
        payload: dict[str, Any],
        _max_completion_tokens: int,
    ) -> dict[str, Any]:
        result = new_analysis(payload)
        result["canonical_projection"][field] = invalid_field_value
        return result

    control.user_knowledge_strategy.analyzer = corrupted_analyzer
    value = proposal(
        control.scope_directory,
        proposal_id="central-mojibake-retry",
        local_id="local-central-mojibake-retry",
        content="# 方法\n\n先调研再验证。",
        owner=owner,
    )
    control.proposal_engine.submit(owner, value)

    result = control.process_once(limit_per_route=1)
    status = control.proposal_engine.get_status(
        owner,
        route_scope="user_distillation",
        proposal_id=value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    )

    assert result["generated"]["user_distillation"]["retryable"] == 1
    assert status is not None and status["phase"] == "retryable"
    assert reason in str(status["last_error"])
    assert control.generated_repository.list_generated_route_assets(
        owner,
        route_scope="user_distillation",
    )["items"] == []


def test_disabling_quota_releases_deferred_proposal_without_waiting(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda _payload, _limit: {"decision": "new"},
    )
    engine = GeneratedProposalEngine(
        repository,
        {"user_distillation": strategy},
    )
    owner = principal()
    value = proposal(
        directory,
        proposal_id="quota-release",
        local_id="local-quota-release",
        content="# Quota release",
        owner=owner,
    )
    assert engine.submit(owner, value)["status"] == "proposal_submitted"
    leased = engine.claim("user_distillation", "worker-a", limit=1)
    engine.mark_retryable(
        "user_distillation",
        value["proposal_id"],
        lease_token=leased[0]["status"]["lease_token"],
        error="quota_deferred:central_owner_day_quota_exhausted",
        retry_after_epoch=4_102_444_800,
    )

    assert engine.claim("user_distillation", "worker-b", limit=1) == []
    assert engine.release_quota_deferred("user_distillation") == 1
    resumed = engine.claim("user_distillation", "worker-b", limit=1)

    assert len(resumed) == 1
    assert resumed[0]["proposal"]["proposal_id"] == "quota-release"
    assert resumed[0]["status"]["last_error"] == ""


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


def test_user_proposal_rejects_scope_applications_above_shared_contract_limit(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda _payload, _limit: (_ for _ in ()).throw(
            AssertionError("oversized scope proposal reached LLM")
        ),
    )
    engine = GeneratedProposalEngine(repository, {"user_distillation": strategy})
    owner = principal()
    value = proposal(
        directory,
        proposal_id="oversized-scope-applications",
        local_id="local-oversized-scopes",
        content="# Safe card",
        owner=owner,
    )
    template = dict(
        value["route_payload"]["manifest"]["governed_scope_applications"][0]
    )
    value["route_payload"]["manifest"]["governed_scope_applications"] = [
        {**template, "scope_ref": f"project:scope-{index}"}
        for index in range(user_knowledge_module.USER_SCOPE_APPLICATION_LIMIT + 1)
    ]
    value["proposal_payload_hash"] = proposal_payload_hash(value)

    with pytest.raises(
        ValueError,
        match="user_proposal_array_limit_exceeded:manifest_scopes",
    ):
        engine.submit(owner, value)

    assert list(engine._pending_root("user_distillation").glob("*.json")) == []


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
        budget_enabled=True,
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
        budget_enabled=True,
    )
    assert second["state"] == "reserved"
    with pytest.raises(
        CentralUserQuotaExceeded,
        match="central_owner_day_quota_exhausted",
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
            budget_enabled=True,
        )


def test_central_owner_budget_unlimited_mode_keeps_reservations(
    tmp_path: Path,
) -> None:
    ledger = CentralUserBudgetLedger(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    for index in range(20):
        reservation = ledger.reserve(
            reservation_id=f"unlimited-{index}",
            owner_user_id="gz1001",
            operation="canonical-maintenance",
            input_tokens=100,
            output_tokens=100,
            max_calls=1,
            max_input_tokens=1,
            max_output_tokens=1,
            budget_enabled=False,
        )
        assert reservation["state"] == "reserved"


def test_central_user_analysis_replays_settled_result_without_second_llm_call(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    calls: list[str] = []

    def analyzer(payload: dict, max_completion_tokens: int) -> dict:
        assert max_completion_tokens == 2_000
        calls.append("called")
        return {
            "decision": "new",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": "",
            "canonical_content": "# 方法\n\n先调研。",
            "canonical_projection": canonical_projection(payload),
            "reason": "first canonical card",
        }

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
        CentralUserBudgetStateError,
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
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
        return {
            "decision": "conflict",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": payload["candidates"][0][
                "canonical_resource_id"
            ],
            "canonical_content": sentinel,
            "canonical_projection": canonical_projection(payload),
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
    replay_manifest = repository.get_manifest(first["canonical_resource_id"])
    assert replay_manifest is not None
    replay_current, replay_candidates = strategy._hydrate_steward_candidates(
        replay_manifest,
        [replay_manifest],
        owner,
    )
    reservation_id = analysis_reservation_id(
        strategy,
        conflicting,
        replay_current,
        replay_candidates,
        owner,
    )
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
            replay_current,
            replay_candidates,
            owner,
        )
    assert calls == ["discard-base", "discard-conflict"]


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
        payload: dict,
        _timeout: float | None = None,
        *,
        max_completion_tokens: int,
    ) -> dict:
        captured["task"] = payload["task"]
        captured["max_completion_tokens"] = max_completion_tokens
        return {
            "decision": "new",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": "",
            "canonical_content": "# 方法\n\n先调研。",
            "canonical_projection": canonical_projection(payload),
            "reason": "first canonical card",
        }

    monkeypatch.setattr(
        "shared_context.central.user_knowledge.central_user_knowledge_json",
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
        "task": "user_knowledge_canonical_maintenance",
        "max_completion_tokens": 2_000,
    }


def test_central_requires_an_independent_reuse_review_before_publication():
    response = {
        "decision": "new",
        "canonical_projection": {"transferable_application_contexts": ["跨端迁移"]},
        "reuse_review": {
            "alternate_task": "批量升级文件格式",
            "changed_action": "选易丢字段的记录先往返比较",
            "boundary": "能恢复旧格式且可核对字段",
        },
    }
    assert "reuse_review" not in reviewed_user_decision(response)
    for missing in response["reuse_review"]:
        partial = {**response, "reuse_review": {**response["reuse_review"], missing: " "}}
        with pytest.raises(CentralStewardLLMInvalidResponse, match="reuse_review_incomplete"):
            reviewed_user_decision(partial)
    with pytest.raises(CentralStewardLLMInvalidResponse, match="reuse_context_missing"):
        reviewed_user_decision({**response, "canonical_projection": {}})
    assert reviewed_user_decision({"decision": "reclassify"}) == {"decision": "reclassify"}


def test_user_canonical_uses_dedicated_closed_llm_contract() -> None:
    messages = central_user_knowledge_messages(
        {
            "proposal": {"proposal_id": "proposal-contract"},
            "current": None,
            "candidates": [],
        }
    )
    envelope = json.loads(messages[1]["content"])

    assert envelope["task"] == "user_knowledge_canonical_maintenance.v3"
    assert envelope["output_schema_enforced_by_provider"] is True
    assert "allowed_schema" not in envelope
    assert "User Knowledge Canonical Steward" in messages[0]["content"]
    assert "view_route" not in envelope


def test_project_route_detail_is_reclassified_without_creating_handbook_card(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )

    def analyzer(
        _payload: dict[str, Any],
        _max_completion_tokens: int,
    ) -> dict[str, Any]:
        return {
            "decision": "reclassify",
            "route_classification": "project_or_route_knowledge",
            "candidate_canonical_resource_id": "",
            "canonical_content": "",
            "canonical_projection": {
                "title": "",
                "summary": "",
                "person_specific_delta": "",
                "domain_tags": [],
                "transferable_application_contexts": [],
                "origin_examples": [],
                "problem_types": [],
                "question_types": [],
                "future_use_questions": [],
            },
            "reason": "事件与钩子是当前项目架构边界，应由 Route 2 治理",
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
    owner = principal()
    receipt = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="reclassify-event-hook",
            local_id="local-reclassify-event-hook",
            content="# 事件与钩子\n\n钩子只是事件派发时机的一种情况。",
            owner=owner,
            anchor="event and hook distinction",
        ),
    )

    assert receipt["outcome"] == "rejected"
    assert receipt["route_decision_code"] == "reclassify"
    assert receipt["canonical_resource_id"] == ""
    assert repository.list_generated_route_assets(
        owner,
        route_scope="user_distillation",
    )["items"] == []


def test_central_evolve_updates_card_body_and_person_projection_together(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )

    def analyzer(
        payload: dict[str, Any],
        _max_completion_tokens: int,
    ) -> dict[str, Any]:
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
        projection = canonical_projection(payload)
        projection.update(
            {
                "title": "跨项目低缺陷架构方法",
                "summary": "先缩小状态空间，再分层验证边界和结果。",
                "person_specific_delta": (
                    "owner 会先主动缩小状态空间，再用分层质量门验证每个边界。"
                ),
                "transferable_application_contexts": [
                    "Unity 架构设计",
                    "后端状态机设计",
                ],
                "origin_examples": ["Unity 功能开发", "服务端状态流转"],
                "future_use_questions": [
                    "他设计复杂状态框架时怎样减少实现缺陷？"
                ],
            }
        )
        return {
            "decision": "evolve",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": payload["candidates"][0][
                "canonical_resource_id"
            ],
            "canonical_content": (
                "# 跨项目低缺陷架构方法\n\n"
                "先缩小状态空间，再分层验证边界和结果。"
            ),
            "canonical_projection": projection,
            "reason": "第二个项目案例证明了稳定的跨项目人物方法",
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
    owner = principal()
    first = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="projection-merge-first",
            local_id="local-projection-merge-first",
            content="# Unity 方法\n\n先约束依赖，再逐层验证。",
            owner=owner,
        ),
    )
    second = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id="projection-merge-second",
            local_id="local-projection-merge-second",
            content="# 服务端状态机方法\n\n先缩小状态空间，再逐层验证。",
            owner=owner,
        ),
    )
    canonical_id = first["canonical_resource_id"]
    manifest = repository.get_manifest(canonical_id)
    grant_id, shared_ref = active_shared_head(repository, canonical_id)
    exact = repository.read(
        owner,
        canonical_id,
        exact_revision=second["accepted_canonical_revision"],
        operation="full_text",
        scope_ref=str(shared_ref["scope_ref"]),
        grant_id=grant_id,
    )

    assert second["canonical_resource_id"] == canonical_id
    assert manifest is not None
    assert manifest["title"] == "跨项目低缺陷架构方法"
    assert manifest["transferable_application_contexts"] == [
        "Unity 架构设计",
        "后端状态机设计",
    ]
    assert manifest["search_projection"]["person_specific_delta"] == (
        "owner 会先主动缩小状态空间，再用分层质量门验证每个边界。"
    )
    assert "先缩小状态空间" in exact["content"]


def test_central_llm_doctor_declares_user_governance_and_usage_roles() -> None:
    capabilities = set(llm_doctor()["capabilities"])

    assert "user_knowledge_canonical_merge" in capabilities
    assert "user_handbook_bounded_rerank" in capabilities


def test_user_canonical_reserves_dynamic_output_for_complete_merge(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    owner = principal()
    proposed = "P" * 8_000
    target = "T" * 8_000
    merged = target + proposed
    candidate = {
        "canonical_resource_id": "canonical_dynamic_output",
        "resource_type": "user_method_playbook",
        "candidate_anchor": "dynamic output",
        "work_domain": "technology",
        "content": target,
        "content_complete": True,
        "canonical_revision": 1,
        "canonical_content_hash": sha256_text(target),
        "heads": {
            "latest_owner": {
                "canonical_revision": 1,
                "canonical_content_hash": sha256_text(target),
            }
        },
    }
    value = proposal(
        directory,
        proposal_id="dynamic-output-reservation",
        local_id="local-dynamic-output",
        content=proposed,
        owner=owner,
    )
    expected_limit = user_knowledge_module.user_knowledge_completion_token_limit(
        value,
        candidate,
        [candidate],
    )

    def analyzer(payload: dict[str, Any], completion_limit: int) -> dict[str, Any]:
        assert completion_limit == expected_limit
        return {
            "decision": "evolve",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": candidate[
                "canonical_resource_id"
            ],
            "canonical_content": merged,
            "canonical_projection": canonical_projection(payload),
            "reason": "merge complete long-form cards",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
    )
    result = strategy._analyze(value, candidate, [candidate], owner)
    reservation = strategy.budget.get(
        analysis_reservation_id(
            strategy,
            value,
            candidate,
            [candidate],
            owner,
        )
    )

    assert result["canonical_content"] == merged
    assert 2_000 < expected_limit < 32_000
    assert reservation is not None
    assert reservation["reserved_output_tokens"] == expected_limit
    assert reservation["actual_output_tokens"] == expected_limit


def test_same_owner_cross_endpoint_proposals_converge_and_cross_owner_never_merges(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)

    def analyzer(payload, max_completion_tokens):
        assert max_completion_tokens == 2_000
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
        return {
            "decision": "evolve",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": payload["candidates"][0]["canonical_resource_id"],
            "canonical_content": payload["proposal"]["proposed_content_body"],
            "canonical_projection": canonical_projection(payload),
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
    analysis_manifest = repository.get_manifest(canonical_id)
    assert analysis_manifest is not None
    analysis_current, analysis_candidates = strategy._hydrate_steward_candidates(
        analysis_manifest,
        [analysis_manifest],
        second_owner_endpoint,
    )
    second_reservation_id = analysis_reservation_id(
        strategy,
        second_value,
        analysis_current,
        analysis_candidates,
        second_owner_endpoint,
    )
    second = process_one(
        engine,
        second_owner_endpoint,
        second_value,
    )
    assert second["canonical_resource_id"] == canonical_id
    reservation = strategy.budget.get(second_reservation_id)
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


def test_same_content_duplicate_binds_existing_revision_and_refreshes_metadata(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )

    analyzer_calls: list[str] = []

    def analyzer(payload, _max_completion_tokens):
        analyzer_calls.append(str(payload["proposal"]["proposal_id"]))
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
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
    assert second["accepted_canonical_revision"] == 1
    assert second["accepted_canonical_content_hash"] == first[
        "accepted_canonical_content_hash"
    ]
    first_metadata = repository.get_revision_metadata(canonical_id, 1)
    second_metadata = repository.get_revision_metadata(canonical_id, 2)
    assert first_metadata is not None and second_metadata is None
    first_attestations = first_metadata["revision_manifest_snapshot"][
        "evidence_attestations"
    ]
    current_attestations = repository.get_manifest(canonical_id)[
        "evidence_attestations"
    ]
    assert len(first_attestations) == 1
    assert {
        item["endpoint_subject_hash"] for item in current_attestations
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
    assert third["accepted_canonical_revision"] == 1
    assert repository.get_manifest(canonical_id)[
        "latest_canonical_revision"
    ] == 1
    assert analyzer_calls == ["same-content-a"]


def test_default_shared_head_is_valid_duplicate_target(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=lambda _payload, _limit: {"decision": "new"},
    )
    owner = principal()
    value = proposal(
        directory,
        proposal_id="default-shared-duplicate",
        local_id="local-default-shared-duplicate",
        content="# 方法\n\n不保留已废弃的兼容残留。",
        owner=owner,
    )
    content_hash = sha256_text("default-shared-head")
    partition = dict(value["route_payload"]["acl_partition"])
    candidate = {
        "canonical_resource_id": "canonical_default_shared",
        "acl_partition": partition,
        "heads": {
            "latest_owner": None,
            "latest_owner_confirmed": None,
            "latest_shared": {
                "grant-default-team": {
                    "grant_id": "grant-default-team",
                    "state": "active",
                    "scope_ref": partition["scope_ref"],
                    "acl_version": partition["acl_version"],
                    "scope_lifecycle_epoch": partition[
                        "lifecycle_epoch"
                    ],
                    "canonical_revision": 3,
                    "canonical_content_hash": content_hash,
                }
            },
        },
    }

    decision = strategy._decision(
        "duplicate",
        value,
        candidate,
        engine_action="bind_existing",
    )

    assert decision.canonical_resource_id == "canonical_default_shared"
    assert decision.observed_target_revision == 3
    assert decision.observed_target_content_hash == content_hash


def test_default_shared_head_rejects_legacy_or_ambiguous_heads() -> None:
    content_hash = sha256_text("default-shared-head")
    partition = {
        "kind": "project",
        "scope_ref": "owner-team-scope",
        "acl_version": 3,
        "lifecycle_epoch": 2,
        "access_principals": ["team:team-a"],
    }
    shared_ref = {
        "grant_id": "grant-owner-team",
        "state": "active",
        "scope_ref": partition["scope_ref"],
        "acl_version": partition["acl_version"],
        "scope_lifecycle_epoch": partition["lifecycle_epoch"],
        "canonical_revision": 3,
        "canonical_content_hash": content_hash,
    }
    legacy_owner = {
        "canonical_revision": 4,
        "canonical_content_hash": sha256_text("legacy-owner-head"),
    }
    legacy_candidate = {
        "acl_partition": partition,
        "heads": {
            "latest_owner": legacy_owner,
            "latest_owner_confirmed": None,
            "latest_shared": {"grant-owner-team": shared_ref},
        },
    }
    ambiguous_candidate = {
        "acl_partition": partition,
        "heads": {
            "latest_owner": None,
            "latest_owner_confirmed": None,
            "latest_shared": {
                "grant-owner-team": shared_ref,
                "grant-owner-team-duplicate": {
                    **shared_ref,
                    "grant_id": "grant-owner-team-duplicate",
                },
            },
        },
    }

    assert UserKnowledgeGeneratedStrategy._candidate_head(
        legacy_candidate
    ) == ({}, "", "")
    assert UserKnowledgeGeneratedStrategy._candidate_head(
        ambiguous_candidate
    ) == ({}, "", "")


@pytest.mark.parametrize(
    ("semantic_code", "expects_observed_target"),
    [("evolve", True), ("conflict", False)],
)
def test_user_semantic_decision_closes_exact_observed_target_contract(
    tmp_path: Path,
    semantic_code: str,
    expects_observed_target: bool,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )

    def analyzer(payload: dict[str, Any], _max_completion_tokens: int) -> dict[str, Any]:
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
        candidate = payload["candidates"][0]
        assert candidate["content_complete"] is True
        assert candidate["canonical_revision"] == 1
        assert candidate["content"] == "# 方法\n\n先调研，再实现。"
        return {
            "decision": semantic_code,
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": candidate["canonical_resource_id"],
            "canonical_content": "# 方法\n\n合并精确观察到的候选版本。",
            "canonical_projection": canonical_projection(payload),
            "reason": "semantic_target_contract_test",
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
    owner = principal()
    first = process_one(
        engine,
        owner,
        proposal(
            directory,
            proposal_id=f"observed-{semantic_code}-first",
            local_id=f"observed-{semantic_code}-local-first",
            content="# 方法\n\n先调研，再实现。",
            owner=owner,
        ),
    )
    next_proposal = proposal(
        directory,
        proposal_id=f"observed-{semantic_code}-next",
        local_id=f"observed-{semantic_code}-local-next",
        content="# 方法\n\n先横向和纵向调研，再实现。",
        owner=owner,
    )
    candidate_ids = strategy.candidate_ids(repository, next_proposal, owner)
    candidates = [repository.get_manifest(item) for item in candidate_ids]
    candidates = [item for item in candidates if item is not None]

    decision = strategy.decide(next_proposal, None, candidates, owner)
    _grant_id, expected_ref = active_shared_head(
        repository,
        first["canonical_resource_id"],
    )

    assert decision.canonical_resource_id == first["canonical_resource_id"]
    if expects_observed_target:
        assert decision.actual_candidate_id == first["canonical_resource_id"]
        assert decision.observed_target_revision == expected_ref[
            "canonical_revision"
        ]
        assert decision.observed_target_content_hash == expected_ref[
            "canonical_content_hash"
        ]
    else:
        assert decision.actual_candidate_id == ""
        assert decision.observed_target_revision == 0
        assert decision.observed_target_content_hash == ""


def test_user_semantic_decision_reruns_llm_when_observed_target_advances(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(
        paths,
        scope_directory=directory,
    )
    owner = principal()
    observed_revisions: list[int] = []

    def analyzer(payload: dict[str, Any], _completion_limit: int) -> dict[str, Any]:
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
        current = dict(payload.get("current") or payload["candidates"][0])
        observed_revisions.append(int(current["canonical_revision"]))
        return {
            "decision": "evolve",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": current[
                "canonical_resource_id"
            ],
            "canonical_content": (
                str(current["content"])
                + "\n\nPENDING_ENDPOINT_EVIDENCE"
            ),
            "canonical_projection": canonical_projection(payload),
            "reason": "merge against exact current user card",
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
            proposal_id="user-race-first",
            local_id="user-race-local-first",
            content="# 方法\n\nINITIAL_USER_CARD",
            owner=owner,
        ),
    )
    canonical_id = first["canonical_resource_id"]
    pending = proposal(
        directory,
        proposal_id="user-race-pending",
        local_id="user-race-local-pending",
        content="# 方法\n\nPENDING_ENDPOINT_EVIDENCE",
        owner=owner,
    )
    engine.submit(owner, pending)
    original_execute = repository.coordinator.execute
    injected = False

    def execute_with_target_race(plan):
        nonlocal injected
        if not injected and plan.proposal_id == pending["proposal_id"]:
            injected = True
            grant_id, shared_ref = active_shared_head(
                repository,
                canonical_id,
            )
            current = repository.read(
                owner,
                canonical_id,
                exact_revision=1,
                operation="full_text",
                scope_ref=str(shared_ref["scope_ref"]),
                grant_id=grant_id,
            )
            concurrent_content = (
                str(current["content"])
                + "\n\nCONCURRENT_ENDPOINT_EVIDENCE"
            )
            concurrent = proposal(
                directory,
                proposal_id="user-race-concurrent",
                local_id="user-race-local-concurrent",
                content=concurrent_content,
                owner=owner,
                canonical_resource_id=canonical_id,
            )
            concurrent["base_canonical_revision"] = 1
            concurrent["base_canonical_content_hash"] = str(
                current["content_hash"]
            )
            concurrent["proposal_payload_hash"] = proposal_payload_hash(
                concurrent
            )
            repository.commit_revision(
                owner,
                concurrent,
                GeneratedRouteDecision(
                    route_decision_code="evolve",
                    canonical_resource_id=canonical_id,
                    content=concurrent_content,
                    manifest=dict(
                        concurrent["route_payload"]["manifest"]
                    ),
                    search_projection={
                        "summary": "concurrent user card update"
                    },
                    stale_base_action="conflict",
                    reason="advance after first user semantic decision",
                ),
            )
        return original_execute(plan)

    monkeypatch.setattr(
        repository.coordinator,
        "execute",
        execute_with_target_race,
    )
    claimed = engine.claim("user_distillation", "worker-race", limit=1)[0]
    lease_token = str(claimed["status"]["lease_token"])
    with pytest.raises(
        GeneratedDecisionStaleError,
        match="generated_semantic_decision_target_advanced",
    ):
        engine.process(
            owner,
            pending["proposal_id"],
            route_scope="user_distillation",
            lease_token=lease_token,
        )
    assert repository.coordinator.read_terminal_receipt(
        pending["proposal_id"]
    ) is None
    engine.mark_retryable(
        "user_distillation",
        pending["proposal_id"],
        lease_token=lease_token,
        error="GeneratedDecisionStaleError:target_advanced",
        retry_after_epoch=0,
    )

    retried = engine.claim("user_distillation", "worker-retry", limit=1)[0]
    completed = engine.process(
        owner,
        pending["proposal_id"],
        route_scope="user_distillation",
        lease_token=str(retried["status"]["lease_token"]),
    )
    final_grant_id, final_shared_ref = active_shared_head(
        repository,
        canonical_id,
    )
    final = repository.read(
        owner,
        canonical_id,
        exact_revision=3,
        operation="full_text",
        scope_ref=str(final_shared_ref["scope_ref"]),
        grant_id=final_grant_id,
    )

    assert completed["accepted_canonical_revision"] == 3
    assert "CONCURRENT_ENDPOINT_EVIDENCE" in final["content"]
    assert "PENDING_ENDPOINT_EVIDENCE" in final["content"]
    assert observed_revisions == [1, 2]


def test_conflict_is_review_required_and_supersede_requires_owner_correction(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    repository = CentralGeneratedAssetRepository(paths, scope_directory=directory)
    owner = principal()

    def analyzer(payload: dict[str, Any], _max_completion_tokens: int) -> dict[str, Any]:
        if payload["current"] is None and not payload["candidates"]:
            return new_analysis(payload)
        return {
            "decision": "conflict",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": payload["candidates"][0][
                "canonical_resource_id"
            ],
            "canonical_content": payload["proposal"]["proposed_content_body"],
            "canonical_projection": canonical_projection(payload),
            "reason": "same phrase, incompatible method boundary",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        repository,
        scope_directory=directory,
        analyzer=analyzer,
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
