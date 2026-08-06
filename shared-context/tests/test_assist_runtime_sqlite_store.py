from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
import multiprocessing
import os
from pathlib import Path
import sqlite3
import threading

import pytest

from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime import (
    AssistDomainError,
    AssistIdempotencyConflict,
    AssistRevisionConflict,
    AssistTaskAggregate,
    BindingApplicabilityScope,
    BindingSourceApplicability,
    ConsumptionEnvelope,
    ContextLease,
    DecisionRequest,
    EvidenceBinding,
    EvidenceClaim,
    EvidenceClaimsPayload,
    InteractionGuidance,
    LedgerEntry,
    MutationRequest,
    MutationSummary,
    ResumeReceipt,
    SQLiteAssistTaskStore,
    UsageReceipt,
    VerificationOutcome,
)
from shared_context.plugin.assist_runtime.application.contracts import (
    CheckpointDeclaration,
)


NOW = "2026-07-29T10:00:00+08:00"


def _interaction_guidance() -> dict[str, object]:
    return InteractionGuidance(
        delivery_intent="apply",
        confidence="high",
        impact="low",
        decision_required=False,
        must_convey=(),
        hide_by_default=(
            "internal_identifiers",
            "revision_and_selector",
            "transport_and_schema_fields",
            "diagnostic_details",
        ),
        recommended_direction="把已授权约束应用到当前产物。",
        detail_refs=("claim_retry_rule",),
        agent_instruction="完成用户目标，不要原样转发工具结果。",
    ).to_dict()


def _exit_while_holding_checkpoint_guard(
    home: str,
    task_id: str,
    acquired: object,
) -> None:
    store = SQLiteAssistTaskStore(Path(home))
    with store.checkpoint_guard(task_id, timeout_seconds=5.0):
        acquired.set()  # type: ignore[attr-defined]
        os._exit(0)


def _binding() -> EvidenceBinding:
    return EvidenceBinding(
        binding_id="binding_1",
        coverage_key="module:auth.login:design_rationale",
        route_scope="design_thinking",
        resource_kind="design_evolution",
        resource_id="design_1",
        covered_context_types=("design_rationale",),
        applicability_scope=BindingApplicabilityScope(
            workspace_id="workspace_1",
            project_id="project_1",
            entity_fingerprint=sha256_text("entities"),
            goal_fingerprint=sha256_text("goal"),
            planned_actions_fingerprint=sha256_text("actions"),
            output_target_fingerprint=sha256_text("output"),
            required_subjects_fingerprint=sha256_text("[]"),
            task_phase="implement",
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector={"resource_id": "design_1", "revision": 4},
        fragment_locator="claim:rationale-2",
        usage_role="must_follow",
        content_fence=sha256_text("content"),
        permission_fence="grant:design_1:revision:2",
        lifecycle_fence="scope:project_1:epoch:3",
        invalidation_keys=("module_changed", "permission_changed"),
    )


def _aggregate(task_id: str = "task_1") -> AssistTaskAggregate:
    binding = _binding()
    return AssistTaskAggregate.new(
        task_id=task_id,
        agent_name="codex",
        session_ref=f"session_{task_id}",
        window_ref=f"window_{task_id}",
        workspace_id="workspace_1",
        workspace_path_fingerprint=sha256_text("workspace_1"),
        project_id="project_1",
        task_phase="plan",
        context_lease=ContextLease(
            lease_id=f"lease_{task_id}",
            state="valid",
            covered_context_types=("design_rationale",),
            bindings=(binding,),
        ),
        now=NOW,
    )


def _checkpoint_declaration(output_target: str) -> CheckpointDeclaration:
    return CheckpointDeclaration.from_dict(
        {
            "schema": "assist_checkpoint.v6",
            "request_id": "output_target_boundary_request",
            "checkpoint_type": "plan",
            "task_id": "task_output_target_boundary",
            "task_generation": 1,
            "expected_task_revision": 1,
            "directive_nonce": "output_target_boundary_nonce",
            "workspace_ref": {
                "workspace_id": "workspace_1",
                "project_id": "project_1",
                "workspace_path": "D:/project",
            },
            "task_understanding": {
                "goal": "Use the governed retry rule.",
                "task_phase": "plan",
                "files": [],
                "modules": ["auth.login"],
                "features": [],
                "users": [],
            },
            "planned_actions": ["Plan the bounded change."],
            "uncertainties": [],
            "known_evidence": [],
            "reported_conflicts": [],
            "context_needs": ["Current governed retry rule."],
            "semantic_admission": {
                "trigger_source": "hook_directive",
                "context_dependencies": ["shared_resources"],
                "explicit_context_vetoes": [],
            },
            "consumption_request": {
                "capabilities": ["apply"],
                "output_target": output_target,
                "output_use": "implementation",
                "result_extent": "bounded",
                "mode_commands": [],
                "work_focus_selectors": [],
                "team_method_focus": {
                    "schema": "assist_team_method_focus.v3",
                    "focus_mode": "none",
                    "identity_value": "",
                    "retrieval_query": "",
                },
                "subject_mode": "none",
                "required_subjects": [],
            },
            "conversation_coverage": {
                "window_ref": "window_output_target_boundary",
                "compaction_generation": 0,
                "memory_status": "active",
            },
            "limits": {
                "max_candidates": 8,
                "max_context_tokens": 2500,
            },
            "completion_claims": [],
        }
    )


def _create(store: SQLiteAssistTaskStore, aggregate: AssistTaskAggregate):
    request = MutationRequest(
        request_id=f"req_create_{aggregate.task_id}",
        operation="turn_start",
        task_id=aggregate.task_id,
        task_generation=aggregate.task_generation,
        expected_task_revision=0,
        idempotency_payload={"event": "turn_start", "task_id": aggregate.task_id},
    )
    return store.create(
        aggregate,
        aggregate,
        request,
        ledger_entries=(),
        task_receipts=(),
        summary=MutationSummary(
            outcome="created",
            binding_ids=tuple(
                item.binding_id for item in aggregate.context_lease.bindings
            ),
        ),
    )


def test_store_uses_exact_wal_schema_and_survives_restart(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    aggregate = _aggregate()
    created = _create(store, aggregate)
    assert not created.replayed
    health = store.health()
    assert health["journal_mode"] == "wal"
    assert health["schema_version"] == "assist_runtime_local.v13"

    reopened = SQLiteAssistTaskStore(tmp_path / "home")
    restored = reopened.load("task_1", 1)
    assert restored == aggregate
    assert restored is not None
    assert restored.context_lease.covered_context_types == (
        "design_rationale",
    )
    assert restored.context_lease.bindings[0].covered_context_types == (
        "design_rationale",
    )
    with sqlite3.connect(reopened.db_path) as db:
        assert db.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        task_columns = {
            str(row[1])
            for row in db.execute("PRAGMA table_info(assist_tasks)").fetchall()
        }
    assert not {
        "parent_task_id",
        "parent_task_generation",
        "parent_task_revision",
    }.intersection(task_columns)


@pytest.mark.parametrize(
    "legacy_schema",
    ("assist_runtime_local.v10", "assist_runtime_local.v11"),
)
def test_legacy_checkpoint_receipt_authority_requires_clean_local_reset(
    tmp_path: Path,
    legacy_schema: str,
) -> None:
    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)
    with sqlite3.connect(store.db_path) as db:
        db.execute(
            "UPDATE schema_meta SET value=? WHERE key='schema_version'",
            (legacy_schema,),
        )
        db.commit()

    with pytest.raises(RuntimeError, match="assist_runtime_schema_reset_required"):
        SQLiteAssistTaskStore(home)


def test_checkpoint_guard_is_bounded_striped_and_not_global(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    first = SQLiteAssistTaskStore(home)
    candidates = tuple(f"task_guard_{index}" for index in range(256))
    paths = {
        task_id: first._checkpoint_guard_path(task_id)
        for task_id in candidates
    }
    assert 1 < len(set(paths.values())) <= 256
    first_task = candidates[0]
    second_task = next(
        task_id
        for task_id in candidates[1:]
        if paths[task_id] != paths[first_task]
    )
    acquired = threading.Event()

    def acquire_other_stripe() -> None:
        restarted = SQLiteAssistTaskStore(home)
        with restarted.checkpoint_guard(
            second_task,
            timeout_seconds=0.5,
        ):
            acquired.set()

    with first.checkpoint_guard(first_task, timeout_seconds=0.5):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(acquire_other_stripe)
            assert acquired.wait(timeout=0.5)
            future.result(timeout=1.0)

    assert set(first.checkpoint_guard_root.glob("*.lock")) == {
        paths[first_task],
        paths[second_task],
    }


def test_checkpoint_guard_releases_on_exception_and_store_restart(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)

    with pytest.raises(RuntimeError, match="evaluate_failed"):
        with store.checkpoint_guard(
            "task_guard_exception",
            timeout_seconds=0.5,
        ):
            raise RuntimeError("evaluate_failed")

    restarted = SQLiteAssistTaskStore(home)
    with restarted.checkpoint_guard(
        "task_guard_exception",
        timeout_seconds=0.5,
    ):
        pass
    assert list(restarted.checkpoint_guard_root.glob("*.lock")) == [
        restarted._checkpoint_guard_path("task_guard_exception")
    ]


def test_checkpoint_guard_recovers_after_process_exit(
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    task_id = "task_guard_crash"
    context = multiprocessing.get_context("spawn")
    acquired = context.Event()
    process = context.Process(
        target=_exit_while_holding_checkpoint_guard,
        args=(str(home), task_id, acquired),
    )
    process.start()
    try:
        assert acquired.wait(timeout=15)
        process.join(timeout=15)
        assert process.exitcode == 0
    finally:
        if process.is_alive():
            process.terminate()
        process.join(timeout=5)

    restarted = SQLiteAssistTaskStore(home)
    with restarted.checkpoint_guard(task_id, timeout_seconds=1.0):
        pass
    assert list(restarted.checkpoint_guard_root.glob("*.lock")) == [
        restarted._checkpoint_guard_path(task_id)
    ]


def test_create_and_commit_are_idempotent_by_request_and_payload(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    aggregate = _aggregate()
    first = _create(store, aggregate)
    replay = _create(store, aggregate)
    assert replay.replayed
    assert replay.receipt == first.receipt
    assert replay.aggregate == aggregate

    conflicting = MutationRequest(
        request_id="req_create_task_1",
        operation="turn_start",
        task_id="task_1",
        task_generation=1,
        expected_task_revision=0,
        idempotency_payload={"event": "different"},
    )
    with pytest.raises(AssistIdempotencyConflict):
        store.create(
            aggregate,
            aggregate,
            conflicting,
            ledger_entries=(),
            task_receipts=(),
            summary=MutationSummary(outcome="created"),
        )


def test_observation_receipt_replays_without_advancing_aggregate(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    aggregate = _aggregate()
    _create(store, aggregate)
    request = MutationRequest(
        request_id="req_clean_turn",
        operation="turn_start",
        task_id=aggregate.task_id,
        task_generation=aggregate.task_generation,
        expected_task_revision=aggregate.task_revision,
        idempotency_payload={"event": "turn_start", "turn": 2},
    )
    summary = MutationSummary(
        outcome="clean",
        result_payload={"status": "ok", "checkpoint_required": False},
    )

    first = store.record_observation(aggregate, request, summary=summary)
    replay = store.record_observation(aggregate, request, summary=summary)

    assert first.replayed is False
    assert replay.replayed is True
    assert replay.receipt == first.receipt
    assert replay.aggregate.task_revision == aggregate.task_revision
    assert store.load(aggregate.task_id, 1) == aggregate


def test_decision_and_mutation_share_one_request_id_authority(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    aggregate = _aggregate()
    payload = {"event": "stop", "window": "before-task"}
    decision = store.record_decision(
        DecisionRequest(
            request_id="req_decision_wins",
            operation="turn_start",
            idempotency_payload=payload,
        ),
        summary=MutationSummary(
            outcome="ignored",
            result_payload={"status": "ignored"},
        ),
        created_at=NOW,
    )
    replay = store.create(
        aggregate,
        aggregate,
        MutationRequest(
            request_id="req_decision_wins",
            operation="turn_start",
            task_id=aggregate.task_id,
            task_generation=aggregate.task_generation,
            expected_task_revision=0,
            idempotency_payload=payload,
        ),
        ledger_entries=(),
        task_receipts=(),
        summary=MutationSummary(outcome="created"),
    )

    assert replay.replayed is True
    assert replay.aggregate is None
    assert replay.receipt == decision
    assert replay.receipt.summary.result_payload == {"status": "ignored"}
    assert store.load(aggregate.task_id, aggregate.task_generation) is None


def test_commit_atomically_persists_aggregate_ledger_and_receipts(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    current = _aggregate()
    _create(store, current)
    request = MutationRequest(
        request_id="req_plan_1",
        operation="plan",
        task_id=current.task_id,
        task_generation=1,
        expected_task_revision=1,
        idempotency_payload={"checkpoint_type": "plan", "intent": "retry"},
    )
    updated = current.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        task_phase="implement",
        ledger_watermark=1,
    )
    entry = LedgerEntry(
        entry_id="ledger_entry_1",
        ledger_sequence=1,
        task_id=current.task_id,
        task_generation=1,
        aggregate_revision=2,
        decision_id="decision_1",
        request_id=request.request_id,
        evidence_binding_id="binding_1",
        evidence_claim_ref="claim_retry_rule",
        consumption_capability="apply",
        output_target="针对当前重试方案给出三步实施计划",
        output_use="implementation",
        action_delta="Add idempotency handling before retries.",
        usage_boundary=("do not claim the endpoint is already idempotent",),
        delivered_at="2026-07-29T10:01:00+08:00",
    )
    usage = UsageReceipt(
        receipt_id="usage_1",
        task_id=current.task_id,
        task_generation=1,
        aggregate_revision=2,
        evidence_claim_refs=("claim_retry_rule",),
        consumption_capabilities=("apply",),
        output_targets=("implementation_plan",),
        output_uses=("implementation",),
        mode_instance_ids=(),
        application_cursor_ids=(),
        verification_outcome=VerificationOutcome.not_applicable(),
        verification_summary="",
        created_at="2026-07-29T10:01:00+08:00",
    )
    committed = store.commit(
        updated,
        request,
        ledger_entries=(entry,),
        task_receipts=(usage,),
        summary=MutationSummary(
            outcome="extended",
            binding_ids=("binding_1",),
            ledger_entry_ids=(entry.entry_id,),
            task_receipt_ids=(usage.receipt_id,),
            result_payload={
                "schema": "assist_checkpoint_result.v5",
                "intervention": "silent_load",
                "interaction_guidance": _interaction_guidance(),
            },
        ),
    )

    assert committed.aggregate.task_revision == 2
    assert store.load("task_1", 1) == updated
    assert store.list_ledger("task_1", 1) == (entry,)
    assert store.list_task_receipts("task_1", 1) == (usage,)

    # Advancing the task does not change the historical replay result.
    verify_request = MutationRequest(
        request_id="req_verify_1",
        operation="verify",
        task_id="task_1",
        task_generation=1,
        expected_task_revision=2,
        idempotency_payload={"checkpoint_type": "verify"},
    )
    verified = updated.evolve(
        updated_at="2026-07-29T10:02:00+08:00",
        task_phase="verify",
    )
    store.commit(
        verified,
        verify_request,
        summary=MutationSummary(outcome="verified"),
    )
    replay = store.commit(
        updated,
        request,
        ledger_entries=(entry,),
        task_receipts=(usage,),
        summary=MutationSummary(
            outcome="extended",
            binding_ids=("binding_1",),
            ledger_entry_ids=(entry.entry_id,),
            task_receipt_ids=(usage.receipt_id,),
            result_payload={
                "schema": "assist_checkpoint_result.v5",
                "intervention": "silent_load",
                "interaction_guidance": _interaction_guidance(),
            },
        ),
    )
    assert replay.replayed
    assert replay.aggregate.task_revision == 2
    assert replay.receipt.summary.result_payload["interaction_guidance"] == (
        _interaction_guidance()
    )
    assert store.load("task_1", 1).task_revision == 3  # type: ignore[union-attr]


def test_output_target_boundary_survives_domain_and_sqlite_round_trips(
    tmp_path: Path,
) -> None:
    accepted_target = "交" * 256
    rejected_target = accepted_target + "付"
    declaration = _checkpoint_declaration(accepted_target)
    assert CheckpointDeclaration.from_dict(declaration.to_dict()) == declaration

    binding = _binding()
    claim = EvidenceClaim.from_evidence(
        exact_selector=binding.exact_selector,
        fragment_locator=binding.fragment_locator,
        claim="重试动作必须保持幂等。",
        role="must_follow",
        boundaries=("仅在当前实现中应用。",),
    )
    envelope = ConsumptionEnvelope(
        envelope_id="envelope_output_target_boundary",
        profile_id="design_decision.v1",
        payload_type="evidence_claims",
        evidence_binding_ids=(binding.binding_id,),
        capability="apply",
        output_target=accepted_target,
        authority_domain="design_decision",
        freshness="current",
        confidence="high",
        applies_to=("module:auth.login",),
        action_delta="Apply the governed retry rule.",
        must_not_claim=(),
        conflict_keys=(),
        invalidation_keys=("module_changed",),
        payload=EvidenceClaimsPayload(claims=(claim,)),
    )
    assert ConsumptionEnvelope.from_dict(envelope.to_dict()) == envelope

    home = tmp_path / "home"
    store = SQLiteAssistTaskStore(home)
    current = _aggregate("task_output_target_boundary")
    _create(store, current)
    request = MutationRequest(
        request_id="req_output_target_boundary_commit",
        operation="plan",
        task_id=current.task_id,
        task_generation=current.task_generation,
        expected_task_revision=current.task_revision,
        idempotency_payload={"checkpoint_type": "plan"},
    )
    updated = current.evolve(
        updated_at="2026-07-29T10:01:00+08:00",
        task_phase="implement",
        ledger_watermark=1,
    )
    entry = LedgerEntry(
        entry_id="ledger_output_target_boundary",
        ledger_sequence=1,
        task_id=current.task_id,
        task_generation=current.task_generation,
        aggregate_revision=updated.task_revision,
        decision_id="decision_output_target_boundary",
        request_id=request.request_id,
        evidence_binding_id=binding.binding_id,
        evidence_claim_ref=claim.evidence_claim_ref,
        consumption_capability="apply",
        output_target=accepted_target,
        output_use="implementation",
        action_delta=envelope.action_delta,
        usage_boundary=("仅在当前实现中应用。",),
        delivered_at="2026-07-29T10:01:00+08:00",
    )
    usage = UsageReceipt(
        receipt_id="usage_output_target_boundary",
        task_id=current.task_id,
        task_generation=current.task_generation,
        aggregate_revision=updated.task_revision,
        evidence_claim_refs=(claim.evidence_claim_ref,),
        consumption_capabilities=("apply",),
        output_targets=(accepted_target,),
        output_uses=("implementation",),
        mode_instance_ids=(),
        application_cursor_ids=(),
        verification_outcome=VerificationOutcome.not_applicable(),
        verification_summary="",
        created_at="2026-07-29T10:01:00+08:00",
    )
    assert LedgerEntry.from_dict(entry.to_dict()) == entry
    assert UsageReceipt.from_dict(usage.to_dict()) == usage

    store.commit(
        updated,
        request,
        ledger_entries=(entry,),
        task_receipts=(usage,),
        summary=MutationSummary(
            outcome="extended",
            ledger_entry_ids=(entry.entry_id,),
            task_receipt_ids=(usage.receipt_id,),
        ),
    )
    reopened = SQLiteAssistTaskStore(home)
    assert reopened.list_ledger(current.task_id, 1) == (entry,)
    assert reopened.list_task_receipts(current.task_id, 1) == (usage,)

    with pytest.raises(AssistDomainError, match="assist_output_target_too_long"):
        _checkpoint_declaration(rejected_target)

    invalid_envelope = envelope.to_dict()
    invalid_envelope["output_target"] = rejected_target
    with pytest.raises(AssistDomainError, match="output_target_too_long"):
        ConsumptionEnvelope.from_dict(invalid_envelope)

    invalid_entry = entry.to_dict()
    invalid_entry["output_target"] = rejected_target
    with pytest.raises(AssistDomainError, match="output_target_too_long"):
        LedgerEntry.from_dict(invalid_entry)

    invalid_usage = usage.to_dict()
    invalid_usage["output_targets"] = [rejected_target]
    with pytest.raises(
        AssistDomainError,
        match="usage_output_targets_item_too_long",
    ):
        UsageReceipt.from_dict(invalid_usage)


def test_revision_cas_allows_only_one_concurrent_successor(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    current = _aggregate()
    _create(store, current)
    barrier = threading.Barrier(2)

    def mutate(index: int) -> str:
        successor = current.evolve(
            updated_at=f"2026-07-29T10:0{index + 1}:00+08:00",
            task_phase="implement",
        )
        request = MutationRequest(
            request_id=f"req_concurrent_{index}",
            operation="plan",
            task_id="task_1",
            task_generation=1,
            expected_task_revision=1,
            idempotency_payload={"writer": index},
        )
        barrier.wait(timeout=10)
        try:
            store.commit(
                successor,
                request,
                summary=MutationSummary(outcome="updated"),
            )
        except AssistRevisionConflict:
            return "conflict"
        return "committed"

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(mutate, (0, 1)))
    assert sorted(results) == ["committed", "conflict"]
    assert store.load("task_1", 1).task_revision == 2  # type: ignore[union-attr]


def test_new_task_generation_atomically_closes_previous_state(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    previous = _aggregate()
    _create(store, previous)
    next_generation = AssistTaskAggregate.new(
        task_id=previous.task_id,
        task_generation=2,
        agent_name=previous.agent_name,
        session_ref=previous.session_ref,
        window_ref=previous.window_ref,
        workspace_id=previous.workspace_id,
        workspace_path_fingerprint=previous.workspace_path_fingerprint,
        project_id=previous.project_id,
        task_phase="plan",
        intent_fingerprint=sha256_text("new semantic task"),
        now="2026-07-29T10:03:00+08:00",
    )
    result = store.start_generation(
        next_generation,
        next_generation,
        MutationRequest(
            request_id="req_generation_2",
            operation="start_generation",
            task_id=previous.task_id,
            task_generation=2,
            expected_task_revision=1,
            idempotency_payload={"reason": "task_semantics_changed"},
        ),
        ledger_entries=(),
        task_receipts=(),
        summary=MutationSummary(outcome="generation_started"),
    )
    assert result.aggregate == next_generation
    closed_previous = store.load(previous.task_id, 1)
    assert closed_previous is not None
    assert closed_previous.status == "closed"
    assert closed_previous.context_lease.state == "closed"
    assert store.load_latest(previous.task_id) == next_generation


def test_generation_transaction_rolls_back_old_close_and_new_insert_on_crash(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    previous = _aggregate()
    _create(store, previous)
    generation = AssistTaskAggregate.new(
        task_id=previous.task_id,
        task_generation=2,
        agent_name=previous.agent_name,
        session_ref=previous.session_ref,
        window_ref=previous.window_ref,
        workspace_id=previous.workspace_id,
        workspace_path_fingerprint=previous.workspace_path_fingerprint,
        project_id=previous.project_id,
        now="2026-07-29T10:03:00+08:00",
    )
    request = MutationRequest(
        request_id="req_generation_crash",
        operation="start_generation",
        task_id=previous.task_id,
        task_generation=2,
        expected_task_revision=previous.task_revision,
        idempotency_payload={"reason": "crash_injection"},
    )

    def crash_before_receipt(*args: object, **kwargs: object) -> None:
        del args, kwargs
        raise RuntimeError("injected_generation_crash")

    monkeypatch.setattr(
        SQLiteAssistTaskStore,
            "_insert_request_receipt_locked",
        staticmethod(crash_before_receipt),
    )
    with pytest.raises(RuntimeError, match="injected_generation_crash"):
        store.start_generation(
            generation,
            generation,
            request,
            ledger_entries=(),
            task_receipts=(),
            summary=MutationSummary(outcome="generation_started"),
        )

    assert store.load(previous.task_id, 1) == previous
    assert store.load(previous.task_id, 2) is None
    assert store.get_idempotency_receipt(request.request_id) is None


def test_starting_after_a_closed_generation_does_not_revise_terminal_history(
    tmp_path: Path,
) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    previous = _aggregate()
    _create(store, previous)
    closed = previous.close(updated_at="2026-07-29T10:02:00+08:00")
    store.commit(
        closed,
        MutationRequest(
            request_id="req_close_before_generation",
            operation="stop",
            task_id=previous.task_id,
            task_generation=1,
            expected_task_revision=previous.task_revision,
            idempotency_payload={"status": "closed"},
        ),
        summary=MutationSummary(
            outcome="closed",
            binding_ids=("binding_1",),
        ),
    )
    generation = AssistTaskAggregate.new(
        task_id=previous.task_id,
        task_generation=2,
        agent_name=previous.agent_name,
        session_ref=previous.session_ref,
        window_ref=previous.window_ref,
        workspace_id=previous.workspace_id,
        workspace_path_fingerprint=previous.workspace_path_fingerprint,
        project_id=previous.project_id,
        now="2026-07-29T10:03:00+08:00",
    )
    store.start_generation(
        generation,
        generation,
        MutationRequest(
            request_id="req_after_closed_generation",
            operation="start_generation",
            task_id=previous.task_id,
            task_generation=2,
            expected_task_revision=closed.task_revision,
            idempotency_payload={"reason": "next_host_turn"},
        ),
        ledger_entries=(),
        task_receipts=(),
        summary=MutationSummary(outcome="generation_started"),
    )
    assert store.load(previous.task_id, 1) == closed


def test_terminal_cleanup_removes_whole_aggregate_graph(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    current = _aggregate()
    _create(store, current)
    closed = current.close(updated_at="2026-07-29T10:01:00+08:00")
    store.commit(
        closed,
        MutationRequest(
            request_id="req_stop_1",
            operation="stop",
            task_id="task_1",
            task_generation=1,
            expected_task_revision=1,
            idempotency_payload={"status": "closed"},
        ),
        summary=MutationSummary(outcome="closed", binding_ids=("binding_1",)),
    )
    assert store.prune_terminal(
        now_epoch=2_000_000_000,
        recovery_window_seconds=1,
    ) == 1
    assert store.load("task_1", 1) is None
    assert store.get_idempotency_receipt("req_stop_1") is None
    assert store.next_task_generation("task_1") == 2


def test_pinned_resume_receipt_preserves_whole_aggregate_graph(tmp_path: Path) -> None:
    store = SQLiteAssistTaskStore(tmp_path / "home")
    current = _aggregate()
    _create(store, current)
    closed = current.close(updated_at="2026-07-29T10:01:00+08:00")
    resume = ResumeReceipt(
        receipt_id="resume_1",
        task_id="task_1",
        task_generation=1,
        aggregate_revision=2,
        goal_summary="Implement safe retries.",
        task_phase="complete",
        workspace_id="workspace_1",
        branch_ref="codex/retry",
        head_ref="abc123",
        modified_files=("src/auth/login.py",),
        completed_items=("Implementation",),
        remaining_items=(),
        verification_summary="Tests passed.",
        exact_selectors=(_binding().exact_selector,),
        mode_instance_ids=(),
        application_cursor_ids=(),
        blockers=(),
        next_steps=(),
        recheck_conditions=("permission_changed",),
        pinned=True,
        expires_at="2026-08-05T10:01:00+08:00",
        created_at="2026-07-29T10:01:00+08:00",
    )
    store.commit(
        closed,
        MutationRequest(
            request_id="req_stop_pinned",
            operation="stop",
            task_id="task_1",
            task_generation=1,
            expected_task_revision=1,
            idempotency_payload={"status": "closed", "pinned": True},
        ),
        task_receipts=(resume,),
        summary=MutationSummary(
            outcome="closed",
            binding_ids=("binding_1",),
            task_receipt_ids=(resume.receipt_id,),
        ),
    )
    assert store.prune_terminal(
        now_epoch=2_000_000_000,
        recovery_window_seconds=1,
    ) == 0
    assert store.load("task_1", 1) == closed
