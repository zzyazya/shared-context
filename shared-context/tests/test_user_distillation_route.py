from __future__ import annotations

from pathlib import Path
from typing import Any
import sqlite3

import pytest

from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from shared_context.contracts.models import (
    ContextEvent,
    LocalPolicies,
    ProjectMaintainer,
    ProjectRecord,
)
from shared_context.plugin.generated_assets import GeneratedProposalOutbox, LocalGeneratedAssetRepository
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.governance_sync import GovernanceSyncService
from shared_context.plugin.llm_budget import LocalLLMBudgetLedger, llm_budget_scope
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation.adapters import UserGeneratedAssetAdapter
from shared_context.plugin.user_distillation.engine import UserDistillationRouteEngine
from shared_context.plugin.user_distillation.receipt_projection import (
    UserGeneratedReceiptProjector,
)
from shared_context.plugin.user_distillation.storage import (
    UserDistillationBudgetExceeded,
    UserDistillationConflict,
)


class FakeConversationRuntime:
    def __init__(self) -> None:
        self.commits: list[dict[str, Any]] = []
        self.suspensions: list[dict[str, Any]] = []
        self.adoptions: list[dict[str, Any]] = []
        self.markers: list[dict[str, Any]] = []
        self.reconciliations: list[dict[str, Any]] = []

    def ensure_adoption(self, **value: Any) -> dict[str, Any]:
        self.adoptions.append(value)
        return {"status": "current"}

    def capture_event_marker(self, **value: Any) -> dict[str, Any]:
        self.markers.append(value)
        return {"status": "recorded"}

    def reconcile(self, **value: Any) -> dict[str, Any]:
        self.reconciliations.append(value)
        return {"status": "ok"}

    def claim_projection_batch(self, **_value: Any) -> list[dict[str, Any]]:
        return []

    def commit_processing_unit(self, **value: Any) -> None:
        self.commits.append(value)

    def suspend_adoption(self, **value: Any) -> dict[str, Any]:
        self.suspensions.append(value)
        return {"status": "suspended", "reason": value["reason"]}

    def source_availability(self, **_value: Any) -> str:
        return "readable"


class MultiAnchorLLM:
    def __init__(self) -> None:
        self.admission_calls = 0
        self.deep_calls = 0
        self.admission_invocations: list[tuple[str, int]] = []
        self.deep_invocations: list[tuple[str, int]] = []

    def admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        self.admission_calls += 1
        self.admission_invocations.append(
            (str(payload["operation_id"]), max_completion_tokens)
        )
        windows = []
        for projection in payload["projections"]:
            anchors = []
            for index, safe_slice in enumerate(projection["safe_slices"]):
                is_unity = "Unity" in safe_slice["text"]
                anchors.append(
                    {
                        "anchor_id": safe_slice["anchor_id"],
                        "safe_slice_ref": safe_slice["slice_ref"],
                        "admission_status": "admitted_work_candidate",
                        "rejection_reason": "none",
                        "work_domain": "technology" if is_unity else "production_collaboration",
                        "candidate_anchor": "unity quality workflow" if is_unity else "心流",
                        "future_use_questions": [
                            "他怎样设计 Unity 功能并控制质量？"
                            if is_unity
                            else "他说心流时具体是什么意思？"
                        ],
                        "likely_card_types": [
                            "user_method_playbook" if is_unity else "user_lexicon_entry"
                        ],
                        "scope_application_candidates": [
                            {
                                "scope_ref": payload["scope_candidates"][projection["projection_ref_id"]][0][
                                    "scope_ref"
                                ],
                                "scope_role": "primary",
                                "transfer_basis": "current_work_application",
                            }
                        ],
                        "missing_admission_evidence": [],
                        "disposition": "deep_extract",
                        "short_reason": "owner-specific reusable work knowledge",
                        "risk_flags": [],
                        "gate_results": {
                            "work_scope": True,
                            "owner_specific": True,
                            "future_use": True,
                            "reuse_horizon": True,
                            "actionability": True,
                            "transfer_safety": True,
                        },
                    }
                )
            windows.append(
                {
                    "projection_ref_id": projection["projection_ref_id"],
                    "anchors": anchors,
                    "window_risk_flags": [],
                }
            )
        return {"windows": windows}

    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        self.deep_calls += 1
        self.deep_invocations.append(
            (str(payload["operation_id"]), max_completion_tokens)
        )
        cards = []
        for admission in payload["admissions"]:
            if "user_lexicon_entry" in admission["card_types"]:
                cards.append(
                    {
                        "candidate_card_type": "user_lexicon_entry",
                        "candidate_anchor_id": admission["anchor_id"],
                        "admission_ref_id": admission["admission_ref_id"],
                        "normalized_candidate": "心流",
                        "title": "心流",
                        "summary": "减少工作中的上下文切换并保持连续推进。",
                        "structured_content": {
                            "meaning": "减少工作中的上下文切换并保持连续推进。",
                            "signals": ["目标连续", "切换较少"],
                            "boundaries": ["不是长时间不休息"],
                        },
                        "confidence": 0.9,
                    }
                )
            if "user_method_playbook" in admission["card_types"]:
                cards.append(
                    {
                        "candidate_card_type": "user_method_playbook",
                        "candidate_anchor_id": admission["anchor_id"],
                        "admission_ref_id": admission["admission_ref_id"],
                        "normalized_candidate": "unity-quality-workflow",
                        "title": "Unity 功能调研与质量门",
                        "summary": "先调研比较，再以质量门收束实现。",
                        "structured_content": {
                            "situation": "设计 Unity 功能时。",
                            "steps": ["调研", "横向比较", "实现"],
                            "quality_gates": ["核心路径测试通过"],
                            "failure_modes": ["只看单一方案"],
                        },
                        "confidence": 0.9,
                    }
                )
        return {"cards": cards}


class DriftingCandidateTextLLM(MultiAnchorLLM):
    def __init__(self) -> None:
        super().__init__()
        self.existing_candidate_counts: list[int] = []

    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        self.existing_candidate_counts.append(
            len(payload.get("existing_card_candidates", []))
        )
        result = super().deep_extract(
            payload,
            max_completion_tokens=max_completion_tokens,
        )
        for card in result["cards"]:
            card["normalized_candidate"] = (
                f"{card['normalized_candidate']}-model-wording-{self.deep_calls}"
            )
        return result


class CrashAfterFirstAppend(UserGeneratedAssetAdapter):
    def __init__(self, *args: Any) -> None:
        super().__init__(*args)
        self.crashed = False

    def append_local_revision(self, **value: Any) -> dict[str, Any]:
        receipt = super().append_local_revision(**value)
        if not self.crashed:
            self.crashed = True
            raise RuntimeError("injected_after_generated_append")
        return receipt


class CompletedReceiptCentral:
    def __init__(self, receipts: dict[str, dict[str, Any]]) -> None:
        self.receipts = receipts

    def submit_generated_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]:
        return {
            "status": "terminal",
            "proposal_id": proposal["proposal_id"],
        }

    def generated_proposal_status(
        self,
        route_scope: str,
        proposal_id: str,
        proposal_payload_hash: str,
    ) -> dict[str, Any]:
        receipt = self.receipts[proposal_id]
        assert receipt["route_scope"] == route_scope
        assert receipt["proposal_payload_hash"] == proposal_payload_hash
        return {"phase": "terminal", "terminal_receipt": receipt}

    def generated_changes(self, payload: dict[str, Any]) -> dict[str, Any]:
        cursor = int(payload.get("cursor", 0) or 0)
        return {
            "changes": [],
            "cursor": cursor,
            "high_watermark": cursor,
        }


def make_engine(tmp_path: Path, *, crash: bool = False):
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root)
    scope_directory = GovernedScopeDirectory(state.paths)
    GovernedScopeProjector(scope_directory).project_project_record(
        ProjectRecord(
            project_id="project-user-distillation",
            display_name="User Distillation Test Project",
            workspace_ids=[workspace.workspace_id],
            created_by=identity.user_id,
            maintainers=[ProjectMaintainer(user_id=identity.user_id)],
        )
    )
    repository = LocalGeneratedAssetRepository(state.paths, store=state.store)
    outbox = GeneratedProposalOutbox(
        state.paths,
        "user_distillation",
        store=state.store,
        repository=repository,
    )
    generated = (
        CrashAfterFirstAppend(repository, outbox)
        if crash
        else UserGeneratedAssetAdapter(repository, outbox)
    )
    runtime = FakeConversationRuntime()
    llm = MultiAnchorLLM()
    engine = UserDistillationRouteEngine(
        state,
        conversation_runtime=runtime,
        generated_assets=generated,
        scope_directory=scope_directory,
        llm=llm,
    )
    return engine, repository, runtime, llm, identity, workspace


def projection(user_id: str) -> dict[str, Any]:
    return {
        "processing_unit_id": "processing-unit-a",
        "lease_token": "lease-a",
        "source_ref_id": "opaque-source-a",
        "source_generation": 1,
        "cursor_range": "1:3",
        "projection_digest": "sha256:projection-a",
        "projection_version": "user-work-anchor.v2",
        "text": (
            "在协作中我说“心流”是减少切换。"
            "做 Unity 功能时我先调研，再比较方案，并设质量门。"
            "我周末会处理家庭关系。"
        ),
        "actor_user_id": user_id,
        "speaker_role": "user",
        "attribution_status": "authenticated_owner",
        "quoted_or_forwarded": False,
        "explicit_owner_statement": True,
    }


def numbered_projection(user_id: str, index: int) -> dict[str, Any]:
    value = projection(user_id)
    value.update(
        {
            "processing_unit_id": f"processing-unit-{index}",
            "lease_token": f"lease-{index}",
            "source_ref_id": f"opaque-source-{index}",
            "projection_digest": f"sha256:projection-{index}",
        }
    )
    return value


def test_user_route_rejects_removed_owner_final_projection(tmp_path: Path) -> None:
    engine, _repository, _runtime, _llm, identity, _workspace = make_engine(
        tmp_path
    )
    value = projection(identity.user_id)
    value["projection_version"] = "owner-final.v1"

    with pytest.raises(
        ValueError,
        match="user_work_anchor_projection_version_required",
    ):
        engine._validate_projection(
            value,
            AuthenticatedPrincipal.from_identity(identity),
        )


def test_missing_governed_scope_defers_without_calling_llm(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, _workspace = make_engine(tmp_path)
    with pytest.raises(
        GovernanceAuthorizationError,
        match="governed_scope_candidates_unavailable",
    ):
        engine._single_admissions(
            projection(identity.user_id),
            [],
            identity.user_id,
            "processing-unbound-scope",
            "cycle-unbound-scope",
        )
    assert llm.admission_calls == 0
    assert llm.deep_calls == 0


def test_multi_anchor_window_uses_one_triage_and_one_deep_call(tmp_path: Path) -> None:
    engine, repository, runtime, llm, identity, workspace = make_engine(tmp_path)
    value = projection(identity.user_id)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="test-cycle-a",
    )
    result = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="test-cycle-a",
        prepared_decisions=prepared[value["projection_digest"]],
    )

    assert result["status"] == "formal_cards_created"
    assert len(result["cards"]) == 2
    assert llm.admission_calls == 1
    assert llm.deep_calls == 1
    for reservation_id, completion_limit in [
        *llm.admission_invocations,
        *llm.deep_invocations,
    ]:
        reservation = engine.store.get_budget_reservation(reservation_id)
        assert reservation is not None
        assert completion_limit == reservation["reserved_output_tokens"]
    assert len(runtime.commits) == 1
    assert len(repository.list_assets("user_distillation")) == 2
    admissions = engine.store.find_admissions_by_source_projection(value["projection_digest"])
    assert {item["status"] for item in admissions} == {"admitted_work_candidate", "rejected"}
    assert any(item["reason"] == "private_life_content" for item in admissions)


def test_repeated_admission_reuses_card_when_deep_model_changes_display_anchor(
    tmp_path: Path,
) -> None:
    engine, repository, runtime, _llm, identity, workspace = make_engine(tmp_path)
    llm = DriftingCandidateTextLLM()
    engine.llm = llm
    authenticated = AuthenticatedPrincipal.from_identity(identity)

    for index in (1, 2):
        value = numbered_projection(identity.user_id, index)
        cycle_id = f"deterministic-candidate-cycle-{index}"
        prepared = engine._prepare_batch_admissions(
            [value],
            principal=authenticated,
            workspace=workspace,
            cycle_id=cycle_id,
        )
        result = engine.process_projection(
            value,
            principal=authenticated,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id=cycle_id,
            prepared_decisions=prepared[value["projection_digest"]],
        )
        assert result["status"] == "formal_cards_created"

    assets = repository.list_assets("user_distillation")
    assert len(assets) == 2
    assert llm.existing_candidate_counts == [0, 2]
    assert len(runtime.commits) == 2
    assert all(
        len(
            repository.list_local_revisions(
                "user_distillation",
                asset.local_resource_id,
            )
        )
        == 2
        for asset in assets
    )


def test_sync_projects_completed_receipt_and_next_engine_proposal_uses_exact_base(
    tmp_path: Path,
) -> None:
    engine, repository, _runtime, llm, identity, workspace = make_engine(tmp_path)
    principal = AuthenticatedPrincipal.from_identity(identity)
    first = numbered_projection(identity.user_id, 101)
    prepared = engine._prepare_batch_admissions(
        [first],
        principal=principal,
        workspace=workspace,
        cycle_id="receipt-base-first",
    )
    result = engine.process_projection(
        first,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(),
        cycle_id="receipt-base-first",
        prepared_decisions=prepared[first["projection_digest"]],
    )
    assert result["status"] == "formal_cards_created"

    outbox = engine.generated_assets.outbox
    first_proposals = outbox.list_pending()
    assert len(first_proposals) == 2
    receipts: dict[str, dict[str, Any]] = {}
    expected_bases: dict[str, tuple[str, int, str]] = {}
    for cursor, proposal in enumerate(first_proposals, start=1):
        canonical_id = f"user_card_{cursor}"
        receipts[proposal.proposal_id] = {
            "proposal_id": proposal.proposal_id,
            "proposal_payload_hash": proposal.proposal_payload_hash,
            "route_scope": proposal.route_scope,
            "outcome": "completed",
            "engine_action": "create_revision",
            "route_decision_code": "new",
            "binding_action": "bound",
            "canonical_resource_id": canonical_id,
            "accepted_canonical_revision": 1,
            "accepted_canonical_content_hash": proposal.local_content_hash,
            "input_base_revision": proposal.base_canonical_revision,
            "input_base_content_hash": proposal.base_canonical_content_hash,
            "actual_committed_parent": 0,
            "receipt_cursor": cursor,
        }
        expected_bases[proposal.local_resource_id] = (
            canonical_id,
            1,
            proposal.local_content_hash,
        )

    sync = GovernanceSyncService(
        central=CompletedReceiptCentral(receipts),
        generated_outboxes={"user_distillation": outbox},
        artifact_registry=LocalArtifactRegistry(tmp_path / "artifact-registry"),
        scope_directory=engine.scope_directory,
        policy_provider=LocalPolicies,
        generated_receipt_projectors={
            "user_distillation": UserGeneratedReceiptProjector(
                engine.store,
                repository,
            )
        },
    )
    sync_result = sync._sync_generated_route(
        "user_distillation",
        outbox,
        principal,
    )
    assert {item["status"] for item in sync_result["receipt_projections"]} == {
        "bound"
    }
    replayed_sync = sync._sync_generated_route(
        "user_distillation",
        outbox,
        principal,
    )
    assert {
        item["status"] for item in replayed_sync["receipt_projections"]
    } == {"already_projected"}
    for local_id, (canonical_id, revision, content_hash) in expected_bases.items():
        control = engine.store.get_card_control(local_id)
        assert control is not None
        assert control["binding_status"] == "bound"
        assert control["canonical_resource_id"] == canonical_id
        assert control["accepted_canonical_revision"] == revision
        assert control["accepted_canonical_content_hash"] == content_hash
        assert control["binding_receipt_cursor"] > 0

    original_deep_extract = llm.deep_extract

    def changed_deep_extract(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        extracted = original_deep_extract(
            payload,
            max_completion_tokens=max_completion_tokens,
        )
        for card in extracted["cards"]:
            card["summary"] += " 第二轮补充。"
        return extracted

    llm.deep_extract = changed_deep_extract  # type: ignore[method-assign]
    second = numbered_projection(identity.user_id, 102)
    prepared_second = engine._prepare_batch_admissions(
        [second],
        principal=principal,
        workspace=workspace,
        cycle_id="receipt-base-second",
    )
    second_result = engine.process_projection(
        second,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(),
        cycle_id="receipt-base-second",
        prepared_decisions=prepared_second[second["projection_digest"]],
    )
    assert second_result["status"] == "formal_cards_created"
    second_proposals = outbox.list_pending()
    assert len(second_proposals) == 2
    for proposal in second_proposals:
        canonical_id, revision, content_hash = expected_bases[
            proposal.local_resource_id
        ]
        assert proposal.canonical_resource_id == canonical_id
        assert proposal.base_canonical_revision == revision
        assert proposal.base_canonical_content_hash == content_hash


def test_review_required_receipt_projects_conflict_without_accepting_base(
    tmp_path: Path,
) -> None:
    engine, repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    value = numbered_projection(identity.user_id, 103)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="receipt-review",
    )
    engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(),
        cycle_id="receipt-review",
        prepared_decisions=prepared[value["projection_digest"]],
    )
    outbox = engine.generated_assets.outbox
    proposal = outbox.list_pending()[0]
    receipt = outbox.record_receipt(
        {
            "proposal_id": proposal.proposal_id,
            "proposal_payload_hash": proposal.proposal_payload_hash,
            "route_scope": proposal.route_scope,
            "outcome": "review_required",
            "engine_action": "no_commit",
            "route_decision_code": "conflict",
            "binding_action": "unchanged",
            "input_base_revision": proposal.base_canonical_revision,
            "input_base_content_hash": proposal.base_canonical_content_hash,
            "actual_committed_parent": 0,
            "receipt_cursor": 1,
        }
    )
    projector = UserGeneratedReceiptProjector(engine.store, repository)

    projected = projector(principal, proposal, receipt)
    replayed = projector(principal, proposal, receipt)

    assert projected["status"] == "conflict"
    assert replayed["status"] == "already_projected"
    control = engine.store.get_card_control(proposal.local_resource_id)
    assert control is not None
    assert control["binding_status"] == "conflict"
    assert control["canonical_resource_id"] == ""
    assert control["accepted_canonical_revision"] == 0
    assert control["accepted_canonical_content_hash"] == ""
    assert control["binding_terminal_outcome"] == "review_required"
    with pytest.raises(
        UserDistillationConflict,
        match="user_receipt_projection_cursor_conflict",
    ):
        engine.store.project_generated_receipt(
            owner_user_id=proposal.owner_user_id,
            local_resource_id=proposal.local_resource_id,
            local_revision=proposal.local_revision,
            local_content_hash=proposal.local_content_hash,
            proposal_id="different-proposal",
            proposal_payload_hash=proposal.proposal_payload_hash,
            canonical_resource_id="",
            accepted_canonical_revision=0,
            accepted_canonical_content_hash="",
            receipt_cursor=1,
            outcome="review_required",
        )


def test_global_llm_budget_rejection_cancels_local_reservation_before_inflight(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(tmp_path)
    ledger = LocalLLMBudgetLedger(
        tmp_path / "endpoint-budget",
        endpoint_daily_calls=1,
        workspace_daily_calls=1,
    )
    ledger.charge(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        route_scope="other_route",
        event_action="service_reconcile",
        task="already-used",
        operation_id="already-used",
    )
    value = projection(identity.user_id)

    with llm_budget_scope(
        ledger,
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        route_scope="user_distillation",
        event_action="service_reconcile",
    ):
        with pytest.raises(
            UserDistillationBudgetExceeded,
            match="global_llm_budget_deferred",
        ):
            engine._prepare_batch_admissions(
                [value],
                principal=AuthenticatedPrincipal.from_identity(identity),
                workspace=workspace,
                cycle_id="global-budget-rejected",
            )

    assert llm.admission_calls == 0
    with sqlite3.connect(engine.store.db_path) as connection:
        states = [
            row[0]
            for row in connection.execute(
                "SELECT state FROM budget_reservations"
            ).fetchall()
        ]
    assert states == ["cancelled"]


def test_disabling_automatic_distillation_suspends_the_current_adoption(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(tmp_path)
    result = engine.run_event(
        ContextEvent(
            actor_user_id=identity.user_id,
            action="service_reconcile",
            source="test",
            workspace_path=workspace.root_path,
        ),
        identity,
        workspace,
        LocalPolicies(route_enabled=True, distill_enabled=False),
    )

    assert result["reason"] == "distill_disabled"
    assert result["adoption"]["status"] == "suspended"
    assert runtime.suspensions == [
        {
            "route_scope": "user_distillation",
            "identity": identity,
            "workspace": workspace,
            "reason": "distill_disabled",
        }
    ]


def test_hook_policy_does_not_disable_window_runtime_silence_event(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(tmp_path)
    policies = LocalPolicies(
        route_enabled=True,
        distill_enabled=True,
        hook_observation_enabled=False,
    )
    engine.state.save_policies(policies)

    hook_result = engine.run_event(
        ContextEvent(
            actor_user_id=identity.user_id,
            action="agent_user_input_observed",
            source="test",
            workspace_path=workspace.root_path,
        ),
        identity,
        workspace,
        policies,
    )
    silence_result = engine.run_event(
        ContextEvent(
            actor_user_id=identity.user_id,
            action="agent_window_long_silence_observed",
            source="sidecar_window_activity_tracker",
            workspace_path=workspace.root_path,
        ),
        identity,
        workspace,
        policies,
    )

    assert hook_result["reason"] == "hook_observation_disabled"
    assert silence_result["status"] == "ok"
    assert silence_result["route_action"] == "process_pending_user_knowledge"
    assert len(runtime.adoptions) == 1
    assert len(runtime.markers) == 1


def test_processing_replay_after_generated_append_does_not_recall_llm_or_duplicate_revision(
    tmp_path: Path,
) -> None:
    engine, repository, runtime, llm, identity, workspace = make_engine(tmp_path, crash=True)
    value = projection(identity.user_id)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="test-cycle-crash",
    )
    with pytest.raises(RuntimeError, match="injected_after_generated_append"):
        engine.process_projection(
            value,
            principal=principal,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id="test-cycle-crash",
            prepared_decisions=prepared[value["projection_digest"]],
        )

    result = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="test-cycle-crash-replay",
    )
    assert result["status"] == "formal_cards_created"
    assert llm.admission_calls == 1
    assert llm.deep_calls == 1
    assert len(runtime.commits) == 1
    assert all(
        len(repository.list_local_revisions("user_distillation", asset.local_resource_id)) == 1
        for asset in repository.list_assets("user_distillation")
    )
    journal = engine.store.get_processing_unit(value["processing_unit_id"])
    assert journal is not None
    assert journal["stage"] == "completed"
    assert journal["payload"]["semantic_replay_payload_compacted"] is True
    assert "deep_cards" not in journal["payload"]
    assert "content_body" not in str(journal["payload"])


def test_cycle_allows_only_two_deep_calls_and_deferred_projection_resumes_next_cycle(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, llm, identity, workspace = make_engine(tmp_path)
    principal = AuthenticatedPrincipal.from_identity(identity)
    values = [numbered_projection(identity.user_id, index) for index in range(3)]
    prepared = engine._prepare_batch_admissions(
        values,
        principal=principal,
        workspace=workspace,
        cycle_id="bounded-cycle",
    )

    for value in values[:2]:
        result = engine.process_projection(
            value,
            principal=principal,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id="bounded-cycle",
            prepared_decisions=prepared[value["projection_digest"]],
        )
        assert result["status"] == "formal_cards_created"

    with pytest.raises(
        UserDistillationBudgetExceeded,
        match="user_distillation_cycle_budget_exhausted",
    ):
        engine.process_projection(
            values[2],
            principal=principal,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id="bounded-cycle",
            prepared_decisions=prepared[values[2]["projection_digest"]],
        )
    deferred_journal = engine.store.get_processing_unit(
        values[2]["processing_unit_id"]
    )
    assert deferred_journal is not None
    assert deferred_journal["stage"] == "evidence_recorded"
    assert llm.deep_calls == 2

    resumed = engine.process_projection(
        values[2],
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="next-bounded-cycle",
        prepared_decisions=prepared[values[2]["projection_digest"]],
    )
    assert resumed["status"] == "formal_cards_created"
    assert llm.deep_calls == 3
    assert len(runtime.commits) == 3


def test_admission_effect_survives_crash_before_budget_settlement_without_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(tmp_path)
    principal = AuthenticatedPrincipal.from_identity(identity)
    value = numbered_projection(identity.user_id, 7)
    original_settle = engine.store.settle_budget
    failed_once = False

    def fail_after_effect(
        reservation_id: str,
        actual_input_tokens: int,
        actual_output_tokens: int,
        state: str = "settled",
    ) -> None:
        nonlocal failed_once
        if state == "settled" and not failed_once:
            failed_once = True
            raise OSError("crash_after_admission_effect")
        original_settle(
            reservation_id,
            actual_input_tokens,
            actual_output_tokens,
            state,
        )

    monkeypatch.setattr(engine.store, "settle_budget", fail_after_effect)
    with pytest.raises(OSError, match="crash_after_admission_effect"):
        engine._prepare_batch_admissions(
            [value],
            principal=principal,
            workspace=workspace,
            cycle_id="admission-crash-cycle",
        )
    assert llm.admission_calls == 1
    reservation_id = llm.admission_invocations[0][0]
    assert engine.store.get_budget_reservation(reservation_id)["state"] == "inflight"

    monkeypatch.setattr(engine.store, "settle_budget", original_settle)
    replayed = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="admission-replay-cycle",
    )
    assert replayed[value["projection_digest"]]
    assert llm.admission_calls == 1
    assert engine.store.get_budget_reservation(reservation_id)["state"] == "settled"
    with sqlite3.connect(engine.store.db_path) as connection:
        effects = connection.execute(
            "SELECT payload_state, result_json FROM llm_effects"
        ).fetchall()
    assert effects == [("compacted", "{}")]


def test_unknown_work_domain_reaches_local_admission_instead_of_pre_rejection(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity.user_id, 801)
    value["text"] = "我说‘心流’就是先把外界切换降到最低，再连续推进。"
    captured: list[dict[str, Any]] = []
    original_admission = llm.admission_batch

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        captured.append(payload)
        return original_admission(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.admission_batch = capture  # type: ignore[method-assign]
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="unknown-domain-admission",
    )

    decisions = prepared[value["projection_digest"]]
    assert llm.admission_calls == 1
    assert [item.status for item in decisions] == [
        "admitted_work_candidate"
    ]
    assert decisions[0].work_domain == "production_collaboration"
    assert captured[0]["projections"][0]["safe_slices"]
    assert "text" not in captured[0]["projections"][0]


def test_flagship_terms_and_implicit_methods_all_reach_bounded_triage(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    values = [
        numbered_projection(identity.user_id, index)
        for index in (802, 803, 804)
    ]
    texts = [
        "我说的‘心流’是减少切换并连续推进。",
        "我一般先了解背景，再横向比较，最后纵向检查历史方案并做小实验。",
        "我说的‘舒适的美术调性’是低饱和色彩、克制动效和清晰层级。",
    ]
    for value, text in zip(values, texts, strict=True):
        value["text"] = text
    captured: list[dict[str, Any]] = []
    original_admission = llm.admission_batch

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        captured.append(payload)
        return original_admission(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.admission_batch = capture  # type: ignore[method-assign]
    prepared = engine._prepare_batch_admissions(
        values,
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="flagship-bounded-triage",
    )

    assert set(prepared) == {
        value["projection_digest"] for value in values
    }
    safe_by_source = {
        str(window["source_projection_ref_id"]): window["safe_slices"]
        for window in captured[0]["projections"]
    }
    for value, text in zip(values, texts, strict=True):
        safe_slices = safe_by_source[value["projection_digest"]]
        assert "".join(str(item["text"]) for item in safe_slices) == text
    assert safe_by_source[values[1]["projection_digest"]][0][
        "work_domain_hint"
    ] == ""
    assert safe_by_source[values[2]["projection_digest"]][0][
        "work_domain_hint"
    ] == "art"


def test_oversized_claimed_admission_batch_makes_bounded_cross_cycle_progress(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    values = [
        numbered_projection(identity.user_id, index)
        for index in (811, 812, 813)
    ]
    long_clauses = "".join(
        f"Unity 技术方法第{index}段会先验证边界"
        + "与质量门" * 110
        + "。"
        for index in range(20)
    )
    for value in values:
        value["text"] = long_clauses
    principal = AuthenticatedPrincipal.from_identity(identity)
    remaining = list(values)
    completed: dict[str, list[Any]] = {}
    for index in range(1, 6):
        prepared = engine._prepare_batch_admissions(
            remaining,
            principal=principal,
            workspace=workspace,
            cycle_id=f"bounded-admission-cycle-{index}",
        )
        completed.update(prepared)
        remaining = [
            value
            for value in remaining
            if value["projection_digest"] not in completed
        ]
        if not remaining:
            break

    assert set(completed) == {
        value["projection_digest"] for value in values
    }
    assert remaining == []
    assert llm.admission_calls == 3
    with sqlite3.connect(engine.store.db_path) as connection:
        reservations = connection.execute(
            "SELECT reserved_input_tokens, state FROM budget_reservations "
            "WHERE operation='admission_batch' ORDER BY created_at"
        ).fetchall()
    assert len(reservations) == 3
    assert all(int(tokens) <= 48_000 for tokens, _state in reservations)
    assert {state for _tokens, state in reservations} == {"settled"}


def test_maximum_single_projection_is_full_text_sharded_without_material_loss(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity.user_id, 821)
    middle_marker = "FULL_MIDDLE_METHOD_MARKER_821"
    value["text"] = (
        "Unity 技术方法先确认边界，"
        + "甲" * 11_500
        + middle_marker
        + "乙" * 11_500
        + "，最后执行质量门。"
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    captured_material: list[str] = []
    original_admission = llm.admission_batch

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        captured_material.extend(
            str(safe_slice["text"])
            for projection in payload["projections"]
            for safe_slice in projection["safe_slices"]
        )
        return original_admission(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.admission_batch = capture  # type: ignore[method-assign]
    completed: dict[str, list[Any]] = {}
    for index in range(1, 8):
        completed.update(
            engine._prepare_batch_admissions(
                [value],
                principal=principal,
                workspace=workspace,
                cycle_id=f"maximum-projection-cycle-{index}",
            )
        )
        if value["projection_digest"] in completed:
            break

    assert value["projection_digest"] in completed
    reconstructed = "".join(captured_material)
    assert middle_marker in reconstructed
    assert reconstructed == value["text"]
    with sqlite3.connect(engine.store.db_path) as connection:
        reservations = connection.execute(
            "SELECT reserved_input_tokens FROM budget_reservations "
            "WHERE operation='admission_batch'"
        ).fetchall()
    assert len(reservations) >= 2
    assert all(int(row[0]) <= 48_000 for row in reservations)


def test_large_first_projection_does_not_starve_later_small_projection(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    large = numbered_projection(identity.user_id, 831)
    small = numbered_projection(identity.user_id, 832)
    large["text"] = "".join(
        "Unity 技术方法" + "甲" * 780 + "。" for _ in range(30)
    )
    small["text"] = "我说心流就是减少切换并连续推进。"
    captured: list[dict[str, Any]] = []
    original_admission = llm.admission_batch

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        captured.append(payload)
        return original_admission(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.admission_batch = capture  # type: ignore[method-assign]
    prepared = engine._prepare_batch_admissions(
        [large, small],
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="fair-admission-cycle",
    )

    assert set(prepared) == {small["projection_digest"]}
    assert engine.store.find_admissions_by_source_projection(
        large["projection_digest"]
    ) == []
    assert {
        str(item["source_projection_ref_id"])
        for item in captured[0]["projections"]
    } == {
        large["projection_digest"],
        small["projection_digest"],
    }


def test_partial_admission_shards_replay_after_settlement_crash_without_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity.user_id, 841)
    value["text"] = "".join(
        "Unity 技术方法" + "甲" * 780 + "。" for _ in range(30)
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    first = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="partial-shard-cycle-a",
    )
    assert first == {}
    assert llm.admission_calls == 1

    original_settle = engine.store.settle_budget
    failed_once = False

    def fail_after_effect(
        reservation_id: str,
        actual_input_tokens: int,
        actual_output_tokens: int,
        state: str = "settled",
    ) -> None:
        nonlocal failed_once
        if state == "settled" and not failed_once:
            failed_once = True
            raise OSError("crash_after_partial_admission_effect")
        original_settle(
            reservation_id,
            actual_input_tokens,
            actual_output_tokens,
            state,
        )

    monkeypatch.setattr(engine.store, "settle_budget", fail_after_effect)
    with pytest.raises(OSError, match="crash_after_partial_admission_effect"):
        engine._prepare_batch_admissions(
            [value],
            principal=principal,
            workspace=workspace,
            cycle_id="partial-shard-cycle-b",
        )
    assert llm.admission_calls == 2

    monkeypatch.setattr(engine.store, "settle_budget", original_settle)
    replayed = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="partial-shard-replay",
    )
    assert value["projection_digest"] in replayed
    assert llm.admission_calls == 2
    with sqlite3.connect(engine.store.db_path) as connection:
        effects = connection.execute(
            "SELECT payload_state, result_json FROM llm_effects "
            "ORDER BY created_at, operation_key"
        ).fetchall()
    assert effects
    assert {state for state, _payload in effects} == {"compacted"}
    assert {payload for _state, payload in effects} == {"{}"}


def test_maximum_legal_projection_deep_shards_converge_without_loss(
    tmp_path: Path,
) -> None:
    engine, repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity.user_id, 851)
    prefix = "Unity technical workflow "
    value["text"] = prefix + "A" * (64_000 - len(prefix))
    artifact_ref = "artifact-candidate:learning-plan"
    value["artifact_candidate_refs"] = [
        {
            "artifact_candidate_ref": artifact_ref,
            "display_role": "learning plan",
        }
    ]
    principal = AuthenticatedPrincipal.from_identity(identity)

    # Keep every legal safe slice semantically distinct so this test verifies
    # the maximum number of durable cards as well as complete anchor coverage.
    original_admission = llm.admission_batch

    def unique_admission(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        raw = original_admission(
            payload,
            max_completion_tokens=max_completion_tokens,
        )
        for window in raw["windows"]:
            for anchor in window["anchors"]:
                anchor["work_domain"] = "technology"
                anchor["candidate_anchor"] = (
                    f"workflow-{anchor['anchor_id']}"
                )
                anchor["likely_card_types"] = ["user_method_playbook"]
        return raw

    llm.admission_batch = unique_admission  # type: ignore[method-assign]
    prepared: dict[str, list[Any]] = {}
    for index in range(1, 10):
        prepared.update(
            engine._prepare_batch_admissions(
                [value],
                principal=principal,
                workspace=workspace,
                cycle_id=f"maximum-deep-admission-cycle-{index}",
            )
        )
        if value["projection_digest"] in prepared:
            break

    decisions = prepared[value["projection_digest"]]
    admitted = [
        item for item in decisions
        if item.status == "admitted_work_candidate"
    ]
    assert len(admitted) == 80

    deep_batches: list[dict[str, Any]] = []
    original_deep = llm.deep_extract

    def capture_deep(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        deep_batches.append(
            {
                "operation_id": str(payload["operation_id"]),
                "anchor_ids": [
                    str(item["anchor_id"])
                    for item in payload["admissions"]
                ],
                "card_capacity": sum(
                    len(item["card_types"])
                    for item in payload["admissions"]
                ),
                "artifact_candidates": list(
                    payload["artifact_candidates"]
                ),
            }
        )
        return original_deep(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.deep_extract = capture_deep  # type: ignore[method-assign]
    result: dict[str, Any] | None = None
    for index in range(1, 100):
        try:
            result = engine.process_projection(
                value,
                principal=principal,
                workspace=workspace,
                policies=LocalPolicies(upload_enabled=False),
                cycle_id=f"maximum-deep-cycle-{index}",
                prepared_decisions=decisions,
            )
        except UserDistillationBudgetExceeded as exc:
            assert str(exc) == "deep_subunits_pending"
            continue
        break

    assert result is not None
    assert result["status"] == "formal_cards_created"
    assert len(result["cards"]) == 80
    assert len(repository.list_assets("user_distillation")) == 80
    assert llm.deep_calls == len(deep_batches)
    assert len(deep_batches) > 1
    assert len(
        {item["operation_id"] for item in deep_batches}
    ) == len(deep_batches)
    assert all(item["card_capacity"] <= 6 for item in deep_batches)
    assert all(
        item["artifact_candidates"]
        == [
            {
                "artifact_candidate_ref": artifact_ref,
                "display_role": "learning plan",
            }
        ]
        for item in deep_batches
    )
    covered = [
        anchor_id
        for item in deep_batches
        for anchor_id in item["anchor_ids"]
    ]
    assert len(covered) == len(set(covered)) == len(admitted)
    assert set(covered) == {item.anchor_id for item in admitted}

    with sqlite3.connect(engine.store.db_path) as connection:
        reservations = connection.execute(
            "SELECT reserved_input_tokens, state "
            "FROM budget_reservations WHERE operation='deep_extraction'"
        ).fetchall()
        effects = connection.execute(
            "SELECT payload_state, result_json FROM llm_effects "
            "WHERE operation='deep_extraction'"
        ).fetchall()
    assert len(reservations) == len(deep_batches)
    assert all(int(tokens) <= 48_000 for tokens, _state in reservations)
    assert {state for _tokens, state in reservations} == {"settled"}
    assert len(effects) == len(deep_batches)
    assert {state for state, _payload in effects} == {"compacted"}
    assert {payload for _state, payload in effects} == {"{}"}


def test_partial_deep_effect_replays_after_settlement_crash_without_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity.user_id, 852)
    value["text"] = "".join(
        f"Unity 技术方法 {index} 先调研并设置质量门。"
        for index in range(8)
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="partial-deep-admission-cycle",
    )
    decisions = prepared[value["projection_digest"]]
    assert len(decisions) == 8

    deep_anchor_batches: list[list[str]] = []
    original_deep = llm.deep_extract

    def capture_deep(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        deep_anchor_batches.append(
            [str(item["anchor_id"]) for item in payload["admissions"]]
        )
        return original_deep(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.deep_extract = capture_deep  # type: ignore[method-assign]

    original_settle = engine.store.settle_budget
    failed_once = False

    def fail_after_effect(
        reservation_id: str,
        actual_input_tokens: int,
        actual_output_tokens: int,
        state: str = "settled",
    ) -> None:
        nonlocal failed_once
        if state == "settled" and not failed_once:
            failed_once = True
            raise OSError("crash_after_partial_deep_effect")
        original_settle(
            reservation_id,
            actual_input_tokens,
            actual_output_tokens,
            state,
        )

    monkeypatch.setattr(engine.store, "settle_budget", fail_after_effect)
    with pytest.raises(OSError, match="crash_after_partial_deep_effect"):
        engine.process_projection(
            value,
            principal=principal,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id="partial-deep-cycle-a",
            prepared_decisions=decisions,
        )
    assert llm.deep_calls == 1
    with sqlite3.connect(engine.store.db_path) as connection:
        first_effect = connection.execute(
            "SELECT reservation_id, payload_state FROM llm_effects "
            "WHERE operation='deep_extraction'"
        ).fetchone()
    assert first_effect is not None
    assert first_effect[1] == "replayable"
    assert engine.store.get_budget_reservation(first_effect[0])["state"] == (
        "inflight"
    )

    monkeypatch.setattr(engine.store, "settle_budget", original_settle)
    result = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="partial-deep-cycle-b",
        prepared_decisions=decisions,
    )

    assert result["status"] == "formal_cards_created"
    assert llm.deep_calls == 2
    assert len({item[0] for item in llm.deep_invocations}) == 2
    covered_anchor_ids = [
        anchor_id
        for batch in deep_anchor_batches
        for anchor_id in batch
    ]
    assert len(covered_anchor_ids) == len(set(covered_anchor_ids)) == 8
    assert set(covered_anchor_ids) == {item.anchor_id for item in decisions}
    evidence = engine.store.list_evidence(identity.user_id)
    assert len(evidence) == 8
    assets = repository.list_assets("user_distillation")
    assert len(assets) == 1
    assert set(assets[0].manifest["evidence_refs"]) == {
        item.claim_id for item in evidence
    }
    with sqlite3.connect(engine.store.db_path) as connection:
        effects = connection.execute(
            "SELECT payload_state, result_json FROM llm_effects "
            "WHERE operation='deep_extraction'"
        ).fetchall()
        reservations = connection.execute(
            "SELECT state FROM budget_reservations "
            "WHERE operation='deep_extraction'"
        ).fetchall()
    assert len(effects) == 2
    assert {state for state, _payload in effects} == {"compacted"}
    assert {payload for _state, payload in effects} == {"{}"}
    assert {state for (state,) in reservations} == {"settled"}


def test_deep_recorded_replay_finishes_effect_compaction_without_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity.user_id, 853)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="deep-compaction-admission-cycle",
    )
    decisions = prepared[value["projection_digest"]]

    original_compact = engine.store.compact_llm_effect
    failed_once = False

    def fail_compaction(
        operation_key: str,
        *,
        owner_user_id: str,
        expected_result_hash: str,
    ) -> dict[str, Any]:
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError("crash_before_deep_effect_compaction")
        return original_compact(
            operation_key,
            owner_user_id=owner_user_id,
            expected_result_hash=expected_result_hash,
        )

    monkeypatch.setattr(
        engine.store,
        "compact_llm_effect",
        fail_compaction,
    )
    with pytest.raises(
        OSError,
        match="crash_before_deep_effect_compaction",
    ):
        engine.process_projection(
            value,
            principal=principal,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id="deep-compaction-cycle-a",
            prepared_decisions=decisions,
        )
    assert llm.deep_calls == 1
    journal = engine.store.get_processing_unit(value["processing_unit_id"])
    assert journal is not None
    assert journal["stage"] == "deep_recorded"
    assert journal["payload"]["deep_cards"]

    monkeypatch.setattr(
        engine.store,
        "compact_llm_effect",
        original_compact,
    )
    replayed = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="deep-compaction-cycle-b",
        prepared_decisions=decisions,
    )
    assert replayed["status"] == "formal_cards_created"
    assert llm.deep_calls == 1
    with sqlite3.connect(engine.store.db_path) as connection:
        effects = connection.execute(
            "SELECT payload_state, result_json FROM llm_effects "
            "WHERE operation='deep_extraction'"
        ).fetchall()
    assert effects
    assert {state for state, _payload in effects} == {"compacted"}
    assert {payload for _state, payload in effects} == {"{}"}
