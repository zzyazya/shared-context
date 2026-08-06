from __future__ import annotations

from contextlib import nullcontext
from dataclasses import replace
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.models import ContextEvent, Identity, WorkspaceRecord
from shared_context.contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
)
from shared_context.contracts.utils import sha256_text, stable_id
from shared_context.plugin.public_project_work_progress.models import (
    AttentionItem,
    BackgroundSnapshot,
    BoundDocumentRef,
    CatalogObjectCandidate,
    ParticipationGrant,
    ProjectAuthority,
    PublicProjectWorkProgressModelError,
    coerce_background_snapshot,
    snapshot_policy_epoch,
)
from shared_context.plugin.public_project_work_progress.llm import (
    PROGRESS_EFFECT_MAX_COMPLETION_TOKENS,
    PROGRESS_LLM_MAX_INPUT_BYTES,
    PublicProjectWorkProgressLLMError,
    PublicProjectWorkProgressLLM,
    progress_analysis_input_bytes,
    progress_history_triage_input_bytes,
    progress_llm_timeout_seconds,
    progress_triage_completion_tokens,
    validate_catalog_extractions,
    validate_history_triage,
    validate_work_extractions,
)
from shared_context.plugin.public_project_work_progress.route import (
    PROGRESS_CONTEXT_MATERIAL_BYTES,
    PROGRESS_OWNER_MATERIAL_BYTES,
    ProgressLLMContinuationRequired,
    ProgressLLMRunBudget,
    PublicProjectWorkProgressRoute,
    attention_background_authorized,
    bounded_progress_material,
    bound_document_reconcile_page,
    build_contribution_observation,
    build_maintainer_catalog_proposal,
    build_member_promotion_proposal,
    catalog_proposal_is_resultant_no_op,
    catalog_llm_candidate,
    classify_outbox_http_error,
    contribution_source_risk_flags,
    eligible_background_attention,
    outbox_authority_failure,
    outbox_authority_failure_is_terminal,
    outbox_reactivation_failure,
    normalize_receipt_lookup,
    normalize_submission_response,
    progress_adoption_lookback_days,
    progress_llm_call_material,
    progress_material_has_factual_evidence,
    progress_message_text_is_reliable,
    projection_material,
    recall_attention_candidate_batches,
    recall_catalog_candidates,
    validate_progress_effect_evidence,
    validate_outbox_terminal_receipt,
)
from shared_context.plugin.public_project_work_progress.storage import (
    PublicProjectWorkProgressConflict,
    PublicProjectWorkProgressStore,
    canonical_json,
)
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.state import LocalState


def authority(*, catalog_revision: int = 1, acl_version: int = 1) -> ProjectAuthority:
    return ProjectAuthority(
        project_id="project-a",
        governed_scope_ref="project:project-a",
        acl_version=acl_version,
        lifecycle_epoch=1,
        catalog_revision=catalog_revision,
        role="member",
    )


def target_selector(*, catalog_revision: int = 1) -> dict[str, object]:
    return {
        "selector_version": PUBLIC_PROJECT_WORK_TARGET_SELECTOR_VERSION,
        "project_id": "project-a",
        "governed_scope_ref": "project:project-a",
        "acl_version": 1,
        "lifecycle_epoch": 1,
        "catalog_revision": catalog_revision,
        "feature_id": "feature-a",
        "work_package_id": "work-package-a",
    }


def attention(*, state: str = "hot") -> AttentionItem:
    return AttentionItem(
        workstream_id="workstream-a",
        feature_id="feature-a",
        work_package_id="work-package-a",
        title="Verify the final route",
        attention_state=state,
        attention_modes=("verify",),
        business_lifecycle="active",
        participant_roles=("tester",),
        aliases=(),
        planned_stage_ids=("verification",),
        bound_document_refs=(),
        target_selector=target_selector(),
    )


def extracted_work_effect(
    *,
    observed_stage: str = "",
    verification_claim: str = "",
    promotion_kind: str = "stay_in_note",
    promotion_title: str = "",
    promotion_goal_and_boundary: str = "",
) -> dict[str, object]:
    return {
        "matched_feature_id": "feature-a",
        "matched_work_package_id": "work-package-a",
        "observed_stage": observed_stage,
        "understanding_delta": "",
        "approach_delta": "",
        "execution_plan_delta": "",
        "progress_delta": "",
        "blocker_delta": "",
        "next_action_delta": "",
        "completion_claim": False,
        "verification_claim": verification_claim,
        "evidence_ref_ids": [],
        "promotion_kind": promotion_kind,
        "promotion_title": promotion_title,
        "promotion_goal_and_boundary": promotion_goal_and_boundary,
        "risk_flags": [],
    }


def indexed_attention(
    index: int,
    *,
    aliases: tuple[str, ...] = (),
) -> AttentionItem:
    item = attention()
    work_package_id = f"work-package-{index:03d}"
    return replace(
        item,
        work_package_id=work_package_id,
        title=f"Work package {index:03d}",
        aliases=aliases,
        target_selector={
            **item.target_selector,
            "work_package_id": work_package_id,
        },
    )


def history_triage_candidates() -> list[dict[str, object]]:
    return [
        {
            "feature_id": "feature-a",
            "work_package_id": "work-package-a",
            "title": "Verify the final route",
            "aliases": [],
            "goal_and_boundary": "Verify only the final public progress route.",
            "feature_title": "Public project progress",
            "feature_goal_and_boundary": "Track public project delivery.",
        }
    ]


def cancellation_test_contribution(
    observation_id: str,
) -> dict[str, object]:
    return {
        "observation_id": observation_id,
        "payload_hash": sha256_text(observation_id),
        "target_selector": target_selector(),
        "contributor_role": "tester",
        "observed_stage": "",
        "understanding_delta": "",
        "approach_delta": "",
        "execution_plan_delta": "",
        "progress_delta": "",
        "blocker_delta": "",
        "next_action_delta": "",
        "completion_claim": False,
        "verification_claim": "The bounded verification check passed.",
        "source": {"occurred_at": "2026-07-29T14:00:00+08:00"},
    }


def window_silence_payload(
    window_id_hash: str,
    *,
    generation: int = 1,
    high_watermark: int = 8,
    slice_available: bool = True,
    repeat_index: int = 0,
) -> dict[str, object]:
    return {
        "schema_version": "agent_window_long_silence_observed.v4",
        "raw_text_included": False,
        "workspace_id": "workspace-a",
        "window_id_hash": window_id_hash,
        "window_identity_reliable": True,
        "window_episode_id": f"window-episode-{window_id_hash}",
        "inbox_ref_id": (
            f"inbox_{sha256_text(window_id_hash)[7:27]}"
            if slice_available
            else ""
        ),
        "inbox_high_watermark": (
            high_watermark if slice_available else 0
        ),
        "conversation_slice_available": slice_available,
        "silence_seconds": 600,
        "threshold_seconds": 600,
        "repeat_interval_seconds": 1800,
        "silence_period_id_hash": f"period-{window_id_hash}",
        "repeat_index": repeat_index,
        "active_operation_count": 0,
        "activity_generation": generation,
    }


def verify_snapshot(*, state: str = "hot") -> BackgroundSnapshot:
    return BackgroundSnapshot(
        status="ready",
        project=authority(),
        participation=ParticipationGrant(
            project_id="project-a",
            principal_user_id="gz1001",
            participation_mode="background_contribution",
            allowed_attention_modes=("verify",),
            grant_revision=1,
            background_enabled=True,
            scope_binding_current=True,
        ),
        attention_items=(attention(state=state),),
    )


def maintainer_snapshot(*, active_background: bool = True) -> BackgroundSnapshot:
    current = verify_snapshot()
    participation = current.participation
    if not active_background:
        participation = replace(
            participation,
            participation_mode="explicit_only",
            allowed_attention_modes=(),
            background_enabled=False,
        )
    return replace(
        current,
        project=replace(current.project, role="maintainer"),
        participation=participation,
        attention_items=(),
    )


def test_verify_only_background_produces_claim_only_contribution() -> None:
    snapshot = verify_snapshot()
    item = snapshot.attention_items[0]

    assert attention_background_authorized(snapshot, item) is True
    assert eligible_background_attention(snapshot) == [item]

    observation = build_contribution_observation(
        {
            "observed_stage": "",
            "understanding_delta": "",
            "approach_delta": "",
            "execution_plan_delta": "",
            "progress_delta": "",
            "blocker_delta": "",
            "next_action_delta": "",
            "completion_claim": False,
            "verification_claim": "The natural-language test report says it passed.",
            "risk_flags": [],
        },
        attention=item,
        source_kind="conversation_window",
        source_ref_id="opaque-window-a",
        source_revision="1:2",
        source_hash=sha256_text("projection-a"),
        occurred_at="2026-07-27T08:10:00+00:00",
        evidence_refs=(),
        processing_unit_id="processing-unit-a",
        snapshot=snapshot,
    )

    assert observation["observation_kind"] == "work_package_contribution"
    assert observation["contributor_role"] == "tester"
    assert observation["observed_stage"] == ""
    assert observation["verification_claim"]
    assert "attestation_action" not in observation
    assert "check_results" not in observation


def test_agent_report_can_supply_progress_but_not_catalog_or_verification() -> None:
    evidence_refs = [
        {
            "evidence_ref": "conversation-message-evidence_agent",
            "evidence_kind": "conversation_message",
            "digest": sha256_text("agent implementation report"),
            "observed_at": "2026-07-27T08:10:00+00:00",
            "coverage": [
                "evidence_role:agent_progress_report",
                "speaker_role:assistant",
            ],
        }
    ]
    effect = extracted_work_effect()
    effect["progress_delta"] = "Implementation and route tests completed."
    effect["completion_claim"] = True

    validate_progress_effect_evidence(
        effect,
        source_kind="conversation_window",
        evidence_refs=evidence_refs,
        has_contribution=True,
        has_promotion=False,
    )
    assert contribution_source_risk_flags(effect, evidence_refs) == [
        "agent_reported_completion_unverified",
        "agent_reported_progress",
    ]

    with pytest.raises(
        ValueError,
        match="progress_agent_report_catalog_promotion_forbidden",
    ):
        validate_progress_effect_evidence(
            effect,
            source_kind="conversation_window",
            evidence_refs=evidence_refs,
            has_contribution=True,
            has_promotion=True,
        )

    effect["verification_claim"] = "Tests passed."
    with pytest.raises(
        ValueError,
        match="progress_agent_report_verification_claim_forbidden",
    ):
        validate_progress_effect_evidence(
            effect,
            source_kind="conversation_window",
            evidence_refs=evidence_refs,
            has_contribution=True,
            has_promotion=False,
        )


def test_tester_role_rejects_delivery_facts_even_with_contribute_mode() -> None:
    base = verify_snapshot()
    item = replace(
        base.attention_items[0],
        attention_modes=("contribute", "verify"),
    )
    snapshot = replace(
        base,
        participation=replace(
            base.participation,
            allowed_attention_modes=("contribute", "verify"),
        ),
        attention_items=(item,),
    )
    effect = extracted_work_effect(observed_stage="verification")
    with pytest.raises(
        ValueError,
        match="progress_verification_only_contribution_required",
    ):
        build_contribution_observation(
            effect,
            attention=item,
            source_kind="conversation_window",
            source_ref_id="opaque-window-role-boundary",
            source_revision="1:2",
            source_hash=sha256_text("role-boundary"),
            occurred_at="2026-07-27T08:10:00+00:00",
            evidence_refs=(),
            processing_unit_id="processing-unit-role-boundary",
            snapshot=snapshot,
        )

    invalid_outbox = {
        "project_id": "project-a",
        "message_kind": "work_package_contribution",
        "payload": {
            "target_selector": target_selector(),
            "contributor_role": "tester",
            "observed_stage": "verification",
            "understanding_delta": "",
            "approach_delta": "",
            "execution_plan_delta": "",
            "progress_delta": "",
            "blocker_delta": "",
            "next_action_delta": "",
            "completion_claim": False,
            "verification_claim": "The scenario passed.",
        },
        "authority_acl_version": 1,
        "authority_lifecycle_epoch": 1,
        "authority_catalog_revision": 1,
        "authority_grant_revision": 1,
    }
    assert (
        outbox_authority_failure(invalid_outbox, snapshot)
        == "outbox_payload_invalid"
    )


def test_maintainer_background_requires_active_participation_without_wp_attention(
    tmp_path: Path,
) -> None:
    inactive = maintainer_snapshot(active_background=False)

    class BackgroundPort:
        def fetch_background_snapshot(self, **_kwargs):
            return inactive

        def __getattr__(self, name: str):
            raise AssertionError(f"inactive_maintainer_called_central:{name}")

    class ConversationRuntime:
        def __init__(self) -> None:
            self.suspend_reason = ""

        def adoption_reactivation_state(self, **_kwargs):
            return {
                "status": "not_adopted",
                "boundary_at": "",
                "ever_adopted": False,
            }

        def suspend_adoption(self, **kwargs):
            self.suspend_reason = str(kwargs["reason"])
            return {"status": "suspended", "reason": self.suspend_reason}

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = ConversationRuntime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=BackgroundPort(),  # type: ignore[arg-type]
    )
    route.store.register_event_job(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:00:00+00:00",
        safe_payload={},
    )
    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["status"] == "idle"
    assert result["reason"] == "background_contribution_not_granted"
    assert result["discarded_jobs"] == 1
    assert runtime.suspend_reason == "background_contribution_not_granted"


def test_maintainer_catalog_branch_uses_active_grant_not_wp_attention(
    tmp_path: Path,
) -> None:
    class CatalogLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def extract_catalog_proposals(self, **kwargs):
            self.calls.append(dict(kwargs))
            return []

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_progress_llm_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    llm = CatalogLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    active = maintainer_snapshot()

    def projection(unit_id: str) -> dict[str, object]:
        return {
            "processing_unit_id": unit_id,
            "source_ref_id": f"window-{unit_id}",
            "cursor_range": "1:2",
            "projection_digest": sha256_text(unit_id),
            "text": "The maintainer discussed a bounded Catalog change.",
            "projected_messages": [],
            "occurred_at": "2026-07-27T08:10:00+00:00",
        }

    route._process_projection(
        projection("active-unit"),
        identity=identity,
        workspace=workspace,
        snapshot=active,
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert len(llm.calls) == 1
    assert llm.calls[0]["catalog_candidates"] == []
    assert active.attention_items == ()

    route._process_projection(
        projection("explicit-only-unit"),
        identity=identity,
        workspace=workspace,
        snapshot=maintainer_snapshot(active_background=False),
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert len(llm.calls) == 1


@pytest.mark.parametrize(
    ("disabled_field", "expected_reason", "expected_snapshot_calls"),
    [
        ("team_broker_enabled", "team_broker_disabled", 0),
        ("upload_enabled", "upload_disabled", 1),
        ("share_enabled", "share_disabled", 1),
    ],
)
def test_disabled_transport_policy_stops_before_processing_or_new_outbox(
    tmp_path: Path,
    disabled_field: str,
    expected_reason: str,
    expected_snapshot_calls: int,
) -> None:
    class BackgroundPort:
        def __init__(self) -> None:
            self.snapshot_calls = 0

        def fetch_background_snapshot(self, **_kwargs):
            self.snapshot_calls += 1
            return maintainer_snapshot()

        def __getattr__(self, name: str):
            raise AssertionError(f"disabled_policy_called_central:{name}")

    class ConversationRuntime:
        def __init__(self) -> None:
            self.suspend_reason = ""

        def adoption_reactivation_state(self, **_kwargs):
            return {
                "status": "not_adopted",
                "boundary_at": "",
                "ever_adopted": False,
            }

        def suspend_adoption(self, **kwargs):
            self.suspend_reason = str(kwargs["reason"])
            return {"status": "suspended", "reason": self.suspend_reason}

        def __getattr__(self, name: str):
            raise AssertionError(f"disabled_policy_processed_source:{name}")

    class MustNotRunLLM:
        def __getattr__(self, name: str):
            raise AssertionError(f"disabled_policy_called_llm:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    background = BackgroundPort()
    runtime = ConversationRuntime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=background,  # type: ignore[arg-type]
        llm=MustNotRunLLM(),  # type: ignore[arg-type]
    )
    route.store.register_event_job(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:00:00+00:00",
        safe_payload={},
    )
    route.store.record_processing_effects(
        processing_unit_id="preexisting-authorized-effect",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-before-disable",
        source_revision="1:2",
        source_hash=sha256_text("source-before-disable"),
        projection_digest=sha256_text("projection-before-disable"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": {
                    "observation_id": "observation-before-disable",
                    "payload_hash": sha256_text(
                        "observation-before-disable"
                    ),
                    "target_selector": target_selector(),
                    "source": {
                        "occurred_at": "2026-07-27T07:59:00+00:00"
                    },
                },
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )
    transport_policies = {
        "team_broker_enabled": True,
        "upload_enabled": True,
        "share_enabled": True,
    }
    transport_policies[disabled_field] = False
    policies = replace(state.get_policies(), **transport_policies)
    state.save_policies(policies)

    result = route.drain_due_work(identity, workspace, policies)

    assert result["status"] == "disabled"
    assert result["reason"] == expected_reason
    assert result["discarded_jobs"] == 1
    assert result["suspended_outbox"] == 1
    assert result["source_boundary"] == {
        "inactive_attention": 0,
        "document_baselines": 0,
    }
    assert runtime.suspend_reason == expected_reason
    assert background.snapshot_calls == expected_snapshot_calls
    assert route.store.due_summary(
        identity.user_id, workspace.workspace_id
    ) == {
        "route_jobs": {"count": 0, "next_due_at_epoch": 0},
        "outbox": {"count": 0, "next_due_at_epoch": 0},
    }
    suspended = route.store.suspended_outbox(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert len(suspended) == 1
    assert suspended[0]["processing_unit_id"] == (
        "preexisting-authorized-effect"
    )


def test_run_event_only_registers_a_safe_durable_marker(tmp_path: Path) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )

    class MustNotBeCalled:
        def __getattr__(self, name: str):
            raise AssertionError(f"run_event_called_external_port:{name}")

    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=MustNotBeCalled(),
        background_port=MustNotBeCalled(),
    )
    result = route.run_event(
        ContextEvent(
            actor_user_id=identity.user_id,
            action="service_reconcile",
            source="test",
            workspace_path=workspace.root_path,
            payload={"raw_text": "must not persist", "repeat_index": 2},
        ),
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["status"] == "ok"
    assert result["runtime_summary"] == {
        "registered": 1,
        "llm_calls": 0,
        "central_calls": 0,
    }
    assert result["marker"]["payload"] == {
        "raw_text_included": False,
        "repeat_index": 2,
    }
    assert route.store.due_summary(identity.user_id, workspace.workspace_id) == {
        "route_jobs": {"count": 1, "next_due_at_epoch": 0},
        "outbox": {"count": 0, "next_due_at_epoch": 0},
    }
    document_event = ContextEvent(
        actor_user_id=identity.user_id,
        action="agent_document_candidate_changed",
        source="agent_hook_derived",
        workspace_path=workspace.root_path,
        payload={"relative_path": "plans/adapter.md"},
        created_at="2026-07-27T08:01:00+00:00",
    )
    hook_off = replace(
        state.get_policies(),
        hook_observation_enabled=False,
        workspace_index_enabled=True,
    )
    assert route.run_event(
        document_event,
        identity,
        workspace,
        hook_off,
    )["status"] == "ok"
    index_off = replace(
        state.get_policies(),
        hook_observation_enabled=True,
        workspace_index_enabled=False,
    )
    skipped = route.run_event(
        document_event,
        identity,
        workspace,
        index_off,
    )
    assert skipped["status"] == "skipped"
    assert skipped["reason"] == "workspace_index_disabled"

    workspace_event = ContextEvent(
        actor_user_id=identity.user_id,
        action="workspace_opened",
        source="agent_hook_codex",
        workspace_path=workspace.root_path,
        payload={},
        created_at="2026-07-27T08:02:00+00:00",
    )
    workspace_skipped = route.run_event(
        workspace_event,
        identity,
        workspace,
        hook_off,
    )
    assert workspace_skipped["status"] == "skipped"
    assert workspace_skipped["reason"] == "hook_observation_disabled"
    assert route.run_event(
        workspace_event,
        identity,
        workspace,
        index_off,
    )["status"] == "ok"


def test_progress_window_job_is_boundary_idempotent_and_selector_aware(
    tmp_path: Path,
) -> None:
    assert PublicProjectWorkProgressRoute.durable_window_partition_aware is True
    assert "agent_turn_completed" not in (
        PublicProjectWorkProgressRoute.subscriptions
    )
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    first = store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="agent_window_long_silence_observed",
        event_source="sidecar_window_activity_tracker",
        event_created_at="2026-07-29T14:00:00+08:00",
        safe_payload=window_silence_payload("window-a"),
    )
    repeated_payload = window_silence_payload(
        "window-a",
        repeat_index=9,
    )
    repeated_payload["window_episode_id"] = "retry-episode-identity"
    repeated = store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="agent_window_long_silence_observed",
        event_source="sidecar_window_activity_tracker",
        event_created_at="2026-07-29T15:00:00+08:00",
        safe_payload=repeated_payload,
    )
    assert first["registration_status"] == "registered"
    assert repeated["registration_status"] == "already_registered"
    assert repeated["job_id"] == first["job_id"]
    with store.transaction() as db:
        assert int(
            db.execute("SELECT COUNT(*) FROM route_jobs").fetchone()[0]
        ) == 1

    store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="agent_window_long_silence_observed",
        event_source="sidecar_window_activity_tracker",
        event_created_at="2026-07-29T14:01:00+08:00",
        safe_payload=window_silence_payload("window-b"),
    )
    for action in ("service_reconcile", "agent_document_candidate_changed"):
        store.register_event_job(
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            event_action=action,
            event_source="test",
            event_created_at=f"2026-07-29T14:02:00+08:00:{action}",
            safe_payload=(
                {"relative_path": "plans/task.md"}
                if action == "agent_document_candidate_changed"
                else {}
            ),
        )
    store.record_processing_effects(
        processing_unit_id="detached-window-selector-effect",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-already-governed",
        source_revision="1:2",
        source_hash=sha256_text("detached-window-selector-source"),
        projection_digest=sha256_text(
            "detached-window-selector-projection"
        ),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": cancellation_test_contribution(
                    "detached-window-selector-observation"
                ),
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )

    exact_due = store.due_summary(
        "gz1001",
        "workspace-a",
        origin_window_id_hash="window-a",
    )
    assert exact_due["route_jobs"]["count"] == 1
    assert exact_due["outbox"]["count"] == 1
    sibling_due = store.due_summary(
        "gz1001",
        "workspace-a",
        excluded_origin_window_id_hashes=("window-a",),
    )
    assert sibling_due["route_jobs"]["count"] == 3
    assert sibling_due["outbox"]["count"] == 1
    with pytest.raises(
        ValueError,
        match="excluded_origin_window_id_hashes_invalid",
    ):
        store.due_summary(
            "gz1001",
            "workspace-a",
            origin_window_id_hash="window-a",
            excluded_origin_window_id_hashes=("window-a",),
        )
    with pytest.raises(
        ValueError,
        match="excluded_origin_window_id_hashes_invalid",
    ):
        store.claim_route_jobs(
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            excluded_origin_window_id_hashes=tuple(
                f"window-{index}" for index in range(129)
            ),
        )
    claimed = store.claim_route_jobs(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        excluded_origin_window_id_hashes=("window-a",),
    )
    assert {item["event_action"] for item in claimed} == {
        "agent_window_long_silence_observed",
        "service_reconcile",
        "agent_document_candidate_changed",
    }
    assert {item["origin_window_id_hash"] for item in claimed} == {
        "",
        "window-b",
    }
    with store.transaction() as db:
        persisted_payload = json.loads(
            str(
                db.execute(
                    "SELECT payload_json FROM route_jobs WHERE job_id=?",
                    (first["job_id"],),
                ).fetchone()[0]
            )
        )
    assert persisted_payload["window_episode_id"] == "window-episode-window-a"
    assert persisted_payload["repeat_index"] == 0
    next_generation = store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="agent_window_long_silence_observed",
        event_source="sidecar_window_activity_tracker",
        event_created_at="2026-07-29T15:01:00+08:00",
        safe_payload=window_silence_payload("window-a", generation=2),
    )
    next_cursor = store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="agent_window_long_silence_observed",
        event_source="sidecar_window_activity_tracker",
        event_created_at="2026-07-29T15:02:00+08:00",
        safe_payload=window_silence_payload("window-a", high_watermark=9),
    )
    assert len(
        {first["job_id"], next_generation["job_id"], next_cursor["job_id"]}
    ) == 3

    with pytest.raises(
        ValueError,
        match="progress_window_route_job_boundary_invalid",
    ):
        store.register_event_job(
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            event_action="agent_window_long_silence_observed",
            event_source="forged",
            event_created_at="2026-07-29T14:03:00+08:00",
            safe_payload=window_silence_payload("window-forged"),
        )
    for field, invalid_value in (
        ("schema_version", "agent_window_long_silence_observed.v3"),
        ("raw_text_included", True),
        ("silence_seconds", 599),
        ("repeat_interval_seconds", 0),
        ("repeat_index", -1),
        ("window_identity_reliable", False),
        ("activity_generation", 0),
        ("active_operation_count", 1),
        ("conversation_slice_available", False),
    ):
        invalid_payload = window_silence_payload(f"window-invalid-{field}")
        invalid_payload[field] = invalid_value
        with pytest.raises(
            ValueError,
            match="progress_window_route_job_.*_invalid",
        ):
            store.register_event_job(
                owner_user_id="gz1001",
                workspace_id="workspace-a",
                event_action="agent_window_long_silence_observed",
                event_source="sidecar_window_activity_tracker",
                event_created_at="2026-07-29T14:03:30+08:00",
                safe_payload=invalid_payload,
            )
    with pytest.raises(
        RuntimeError,
        match="progress_route_job_action_invalid",
    ):
        store.register_event_job(
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            event_action="agent_turn_completed",
            event_source="agent_hook_codex",
            event_created_at="2026-07-29T14:04:00+08:00",
            safe_payload={},
        )


def test_progress_window_jobs_reconcile_only_their_origin_and_hook_off_is_not_a_gate(
    tmp_path: Path,
) -> None:
    class Runtime:
        def __init__(self) -> None:
            self.events: list[ContextEvent] = []

        def reconcile(self, **kwargs):
            event = kwargs.get("governance_event")
            assert isinstance(event, ContextEvent)
            self.events.append(event)
            return {
                "status": "no_conversation_slice",
                "next_history_discovery_at_epoch": 0,
            }

    state = LocalState(tmp_path / "local", tmp_path / "team")
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=Runtime(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "workspace"),
        display_name="Workspace A",
    )
    for window_id in ("window-a", "window-b"):
        route.store.register_event_job(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            event_action="agent_window_long_silence_observed",
            event_source="sidecar_window_activity_tracker",
            event_created_at=f"2026-07-29T14:00:00+08:00:{window_id}",
            safe_payload=window_silence_payload(
                window_id,
                slice_available=False,
            ),
        )
    jobs = route.store.claim_route_jobs(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )

    def window_guard(origin_window_id_hash: str = "") -> None:
        if origin_window_id_hash == "window-a":
            raise LeaseLostError("window_operation_active")

    result = route._process_jobs(
        jobs,
        identity=identity,
        workspace=workspace,
        policies=replace(
            state.get_policies(),
            hook_observation_enabled=False,
        ),
        snapshot=verify_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=window_guard,
    )

    runtime = route.conversation_runtime
    assert [
        event.payload["window_id_hash"] for event in runtime.events
    ] == ["window-b"]
    assert runtime.events[0].payload["conversation_slice_available"] is False
    assert result["reconcile"]["run_count"] == 1
    assert result["released"][0]["origin_window_id_hash"] == "window-a"
    with route.store.transaction() as db:
        states = {
            json.loads(str(row["payload_json"]))["window_id_hash"]: str(
                row["status"]
            )
            for row in db.execute("SELECT status, payload_json FROM route_jobs")
        }
    assert states == {"window-a": "retryable", "window-b": "completed"}


def test_progress_window_same_origin_preserves_completed_job_when_later_episode_is_released(
    tmp_path: Path,
) -> None:
    class Runtime:
        def __init__(self) -> None:
            self.events: list[ContextEvent] = []

        def reconcile(self, **kwargs):
            self.events.append(kwargs["governance_event"])
            return {
                "status": "no_conversation_slice",
                "next_history_discovery_at_epoch": 0,
            }

    state = LocalState(tmp_path / "local", tmp_path / "team")
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=Runtime(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "workspace"),
        display_name="Workspace A",
    )
    for high_watermark in (8, 12):
        route.store.register_event_job(
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            event_action="agent_window_long_silence_observed",
            event_source="sidecar_window_activity_tracker",
            event_created_at=(
                f"2026-07-29T14:{high_watermark}:00+08:00"
            ),
            safe_payload=window_silence_payload(
                "window-a",
                high_watermark=high_watermark,
            ),
        )
    jobs = route.store.claim_route_jobs(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    exact_checks = 0

    def window_guard(origin_window_id_hash: str = "") -> None:
        nonlocal exact_checks
        if origin_window_id_hash == "window-a":
            exact_checks += 1
            if exact_checks == 2:
                raise LeaseLostError("window_operation_active")

    result = route._process_jobs(
        jobs,
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=verify_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=window_guard,
    )

    assert len(result["completed"]) == 1
    assert result["completed"][0]["status"] == "window_slice_reconciled"
    assert result["released"] == [
        {
            "job_id": jobs[1]["job_id"],
            "origin_window_id_hash": "window-a",
        }
    ]
    assert result["reconcile"]["run_count"] == 1
    assert len(route.conversation_runtime.events) == 1
    with route.store.transaction() as db:
        states = [
            str(row["status"])
            for row in db.execute(
                "SELECT status FROM route_jobs ORDER BY event_created_at"
            )
        ]
    assert states == ["completed", "retryable"]


def test_progress_window_no_slice_runs_end_to_end_when_hook_observation_is_disabled(
    tmp_path: Path,
) -> None:
    class BackgroundPort:
        def fetch_background_snapshot(self, **_kwargs):
            return verify_snapshot()

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_background_call:{name}")

    class Runtime:
        def __init__(self) -> None:
            self.events: list[ContextEvent] = []
            self.due_selectors: list[tuple[str | None, tuple[str, ...]]] = []

        def adoption_reactivation_state(self, **_kwargs):
            return {
                "status": "first_adoption",
                "boundary_at": "",
                "ever_adopted": False,
            }

        def ensure_adoption(self, **_kwargs):
            return {"status": "created"}

        def reconcile(self, **kwargs):
            event = kwargs.get("governance_event")
            assert isinstance(event, ContextEvent)
            self.events.append(event)
            return {
                "status": "no_conversation_slice",
                "next_history_discovery_at_epoch": 0,
            }

        def due_projection_work(self, **kwargs):
            self.due_selectors.append(
                (
                    kwargs.get("origin_window_id_hash"),
                    tuple(kwargs.get("excluded_origin_window_id_hashes", ())),
                )
            )
            return {
                "status": "idle",
                "due_count": 0,
                "pending_count": 0,
                "next_due_at_epoch": 0,
            }

        def due_history_triage_work(self, **kwargs):
            self.due_selectors.append(
                (
                    kwargs.get("origin_window_id_hash"),
                    tuple(kwargs.get("excluded_origin_window_id_hashes", ())),
                )
            )
            return {
                "status": "idle",
                "due_count": 0,
                "pending_count": 0,
                "next_due_at_epoch": 0,
            }

        def is_route_backlog_caught_up(self, **_kwargs):
            return False

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_conversation_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    policies = replace(
        state.get_policies(),
        hook_observation_enabled=False,
    )
    state.save_policies(policies)
    runtime = Runtime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=BackgroundPort(),  # type: ignore[arg-type]
    )
    event = ContextEvent(
        actor_user_id=identity.user_id,
        action="agent_window_long_silence_observed",
        source="sidecar_window_activity_tracker",
        workspace_path=workspace.root_path,
        payload=window_silence_payload(
            "window-quiet",
            slice_available=False,
        ),
        created_at="2026-07-29T14:00:00+08:00",
    )

    registration = route.run_event(
        event,
        identity,
        workspace,
        policies,
    )
    result = route.drain_due_work(
        identity,
        workspace,
        policies,
        origin_window_id_hash="window-quiet",
        excluded_origin_window_id_hashes=("window-active",),
    )

    assert registration["status"] == "ok"
    assert result["status"] == "ok"
    assert {
        key: result["jobs"]["completed"][0][key]
        for key in ("status", "reconcile")
    } == {
        "status": "window_slice_reconciled",
        "reconcile": {
            "status": "no_conversation_slice",
            "next_history_discovery_at_epoch": 0,
        },
    }
    assert len(runtime.events) == 1
    assert runtime.events[0].payload["window_id_hash"] == "window-quiet"
    assert runtime.events[0].payload["conversation_slice_available"] is False
    assert runtime.due_selectors
    assert set(runtime.due_selectors) == {
        ("window-quiet", ("window-active",))
    }
    assert result["remaining_due"]["route_jobs"]["count"] == 0


def test_due_summary_reports_future_retry_and_only_expired_running_as_due(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:00:00+00:00",
        safe_payload={},
    )
    store.record_processing_effects(
        processing_unit_id="due-summary-unit",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("due-summary-source"),
        projection_digest=sha256_text("due-summary-projection"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": {
                    "observation_id": "due-summary-observation",
                    "payload_hash": sha256_text("due-summary-observation"),
                },
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )

    assert store.defer_workspace_due_work(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        retry_after_epoch=1_060,
        reason="background_authority_unavailable",
        now_epoch=1_000,
    ) == {
        "route_jobs": 1,
        "outbox": 1,
        "retry_after_epoch": 1_060,
    }
    assert store.due_summary(
        "gz1001", "workspace-a", now_epoch=1_000
    ) == {
        "route_jobs": {"count": 0, "next_due_at_epoch": 1_060},
        "outbox": {"count": 0, "next_due_at_epoch": 1_060},
    }

    with store.transaction() as db:
        db.execute(
            "UPDATE route_jobs SET status='running', lease_token='job-lease', "
            "lease_expires_at_epoch=1100"
        )
        db.execute(
            "UPDATE progress_outbox SET status='running', "
            "lease_token='outbox-lease', lease_expires_at_epoch=1100"
        )
    assert store.due_summary(
        "gz1001", "workspace-a", now_epoch=1_099
    ) == {
        "route_jobs": {"count": 0, "next_due_at_epoch": 1_100},
        "outbox": {"count": 0, "next_due_at_epoch": 1_100},
    }
    assert store.due_summary(
        "gz1001", "workspace-a", now_epoch=1_100
    ) == {
        "route_jobs": {"count": 1, "next_due_at_epoch": 1_100},
        "outbox": {"count": 1, "next_due_at_epoch": 1_100},
    }


def test_progress_route_terminalizes_unsubscribed_durable_job_without_retry(
    tmp_path: Path,
) -> None:
    class MustNotBeCalled:
        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_runtime_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=MustNotBeCalled(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "workspace"),
        display_name="Workspace A",
    )
    with route.store.transaction() as db:
        db.execute(
            """INSERT INTO route_jobs(
                   job_id, owner_user_id, workspace_id, event_action,
                   event_source, event_created_at, payload_json, status,
                   retry_after_epoch, lease_token, lease_expires_at_epoch,
                   terminal_at_epoch
               ) VALUES(?,?,?,?,?,?,?,'pending',0,'',0,0)""",
            (
                "unsubscribed-durable-job",
                identity.user_id,
                workspace.workspace_id,
                "agent_turn_completed",
                "agent_hook_codex",
                "2026-07-29T14:00:00+08:00",
                canonical_json({"raw_text_included": False}),
            ),
        )
    jobs = route.store.claim_route_jobs(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )

    result = route._process_jobs(
        jobs,
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=verify_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert result["completed"] == [
        {
            "job_id": "unsubscribed-durable-job",
            "status": "rejected",
            "reason": "progress_route_job_action_invalid",
        }
    ]
    assert result["deferred"] == []
    with route.store.transaction() as db:
        row = db.execute(
            "SELECT status, retry_after_epoch FROM route_jobs WHERE job_id=?",
            ("unsubscribed-durable-job",),
        ).fetchone()
    assert str(row["status"]) == "completed"
    assert int(row["retry_after_epoch"]) == 0


def test_catalog_and_grant_revisions_do_not_replace_conversation_adoption() -> None:
    initial = verify_snapshot()
    revised = replace(
        initial,
        project=replace(
            initial.project,
            acl_version=4,
            lifecycle_epoch=3,
            catalog_revision=8,
        ),
        participation=replace(initial.participation, grant_revision=9),
    )
    moved_project = replace(
        initial,
        project=replace(
            initial.project,
            project_id="project-b",
            governed_scope_ref="project:project-b",
        ),
    )

    assert snapshot_policy_epoch(initial) == snapshot_policy_epoch(revised)
    assert snapshot_policy_epoch(initial) != snapshot_policy_epoch(moved_project)
    assert progress_adoption_lookback_days(
        {"ever_adopted": False, "boundary_at": ""}
    ) == 30
    assert progress_adoption_lookback_days(
        {"ever_adopted": True, "boundary_at": ""}
    ) == 0


def test_cold_tombstone_becomes_a_persistent_per_work_package_boundary(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    cold = verify_snapshot(state="cold")
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=cold,
    )
    assert store.reactivation_boundaries(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_ids=["work-package-a"],
    ) == {}

    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(),
    )
    boundary = store.reactivation_boundaries(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_ids=["work-package-a"],
    )
    assert set(boundary) == {"work-package-a"}
    assert boundary["work-package-a"]

    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(),
    )
    assert store.reactivation_boundaries(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_ids=["work-package-a"],
    ) == boundary


@pytest.mark.parametrize("inactive_kind", ["cold", "grant_revoked"])
def test_inactive_bound_document_requires_baseline_when_reactivated(
    tmp_path: Path,
    inactive_kind: str,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    bound_item = replace(
        attention(state="cold" if inactive_kind == "cold" else "hot"),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text("catalog baseline"),
                document_role="implementation_plan",
            ),
        ),
    )
    inactive_snapshot = replace(
        verify_snapshot(),
        attention_items=(bound_item,),
    )
    if inactive_kind == "grant_revoked":
        store.apply_snapshot(
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            snapshot=inactive_snapshot,
            active_work_package_ids=[bound_item.work_package_id],
        )
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=inactive_snapshot,
        active_work_package_ids=(
            [] if inactive_kind == "grant_revoked" else None
        ),
    )
    active_item = replace(bound_item, attention_state="hot")
    active_snapshot = replace(
        verify_snapshot(),
        attention_items=(active_item,),
    )
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=active_snapshot,
        active_work_package_ids=(
            [active_item.work_package_id]
            if inactive_kind == "grant_revoked"
            else None
        ),
    )

    assert set(
        store.reactivation_boundaries(
            project_id="project-a",
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            work_package_ids=[active_item.work_package_id],
        )
    ) == {active_item.work_package_id}
    assert store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_id=active_item.work_package_id,
        relative_path="plans/adapter.md",
    ) is True


def test_later_hot_assignment_baselines_documents_without_hook_history(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    initial = verify_snapshot()
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=initial,
    )

    added = replace(
        attention(),
        work_package_id="work-package-b",
        title="Newly assigned package",
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/newly-assigned.md",
                document_revision="catalog-revision-2",
                content_hash=sha256_text("catalog baseline b"),
                document_role="implementation_plan",
            ),
        ),
        target_selector={
            **target_selector(),
            "work_package_id": "work-package-b",
        },
    )
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=replace(
            initial,
            attention_items=(*initial.attention_items, added),
        ),
    )

    assert set(
        store.reactivation_boundaries(
            project_id="project-a",
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            work_package_ids=[added.work_package_id],
        )
    ) == {added.work_package_id}
    assert store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_id=added.work_package_id,
        relative_path="plans/newly-assigned.md",
    ) is True


def test_background_snapshot_negative_branch_is_closed_and_fail_closed() -> None:
    negative = {
        "schema_version": "public_project_work_background_snapshot.v1",
        "project": {
            "status": "not_public_project",
            "reason": "workspace_public_project_not_found",
        },
        "participation": {
            "project_id": "",
            "principal_user_id": "gz1001",
            "participation_mode": "disabled",
            "allowed_attention_modes": [],
            "grant_revision": 0,
            "background_enabled": False,
            "scope_binding_current": False,
        },
        "attention_items": [],
        "catalog_candidates": [],
        "pending_clarifications": [],
        "catalog_pointer": None,
    }

    snapshot = coerce_background_snapshot(negative)
    assert snapshot.status == "not_public_project"
    assert snapshot.ready is False
    with pytest.raises(
        PublicProjectWorkProgressModelError,
        match="negative_collections_must_be_empty",
    ):
        coerce_background_snapshot(
            {**negative, "attention_items": [{}]}
        )


def test_background_snapshot_accepts_roleless_workstream_candidate() -> None:
    snapshot = coerce_background_snapshot(
        {
            "schema_version": "public_project_work_background_snapshot.v1",
            "project": {
                "project_id": "project-a",
                "governed_scope_ref": "project:project-a",
                "acl_version": 1,
                "lifecycle_epoch": 1,
                "role": "member",
            },
            "participation": {
                "project_id": "project-a",
                "principal_user_id": "gz1001",
                "participation_mode": "explicit_only",
                "allowed_attention_modes": [],
                "grant_revision": 0,
                "background_enabled": False,
                "scope_binding_current": True,
            },
            "attention_items": [],
            "catalog_candidates": [
                {
                    "object_kind": "workstream",
                    "workstream_id": "workstream-a",
                    "feature_id": "",
                    "work_package_id": "",
                    "title": "Workstream A",
                    "aliases": [],
                    "goal_and_boundary": "Directory grouping only.",
                    "business_lifecycle": "active",
                    "participant_roles": {},
                    "planned_stage_ids": [],
                }
            ],
            "pending_clarifications": [],
            "catalog_pointer": {
                "catalog_revision": 1,
                "governed_scope_ref": "project:project-a",
                "acl_version": 1,
                "lifecycle_epoch": 1,
            },
        }
    )
    assert snapshot.catalog_candidates[0].participant_roles == {}


def test_warm_to_hot_and_pruned_history_still_create_reactivation_boundary(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    warm = verify_snapshot(state="warm")
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=warm,
    )
    with store.transaction() as db:
        assert db.execute("SELECT COUNT(*) FROM attention_items").fetchone()[0] == 0
        assert {
            row[1] for row in db.execute("PRAGMA table_info(local_tombstones)")
        } == {
            "project_id",
            "user_id",
            "workspace_id",
            "work_package_id",
            "reactivation_boundary_at",
            "is_reactivated",
        }
    assert store.prune_caught_up_tombstones(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
    ) == 0
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(),
        new_hot_requires_boundary=True,
    )
    assert set(
        store.reactivation_boundaries(
            project_id="project-a",
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            work_package_ids=["work-package-a"],
        )
    ) == {"work-package-a"}
    assert store.prune_caught_up_tombstones(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
    ) == 1
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(),
        active_work_package_ids=[],
    )
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(),
        active_work_package_ids=["work-package-a"],
    )
    assert set(
        store.reactivation_boundaries(
            project_id="project-a",
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            work_package_ids=["work-package-a"],
        )
    ) == {"work-package-a"}


def test_pregrant_snapshot_does_not_turn_first_takeover_into_reactivation(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    hot = verify_snapshot()
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=replace(
            hot,
            participation=replace(
                hot.participation,
                participation_mode="explicit_only",
                allowed_attention_modes=(),
                background_enabled=False,
            ),
        ),
        active_work_package_ids=[],
    )
    assert store.reactivation_boundaries(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_ids=["work-package-a"],
    ) == {}

    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=hot,
        new_hot_requires_boundary=False,
        active_work_package_ids=["work-package-a"],
    )

    assert store.reactivation_boundaries(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_ids=["work-package-a"],
    ) == {}


def test_catalog_resultant_no_op_is_filtered_against_snapshot() -> None:
    candidate = CatalogObjectCandidate(
        object_kind="feature",
        workstream_id="",
        feature_id="feature-a",
        work_package_id="",
        title="Feature A",
        aliases=("feature alias",),
        goal_and_boundary="Deliver the final feature boundary.",
        business_lifecycle="active",
        participant_roles={
            "primary_owner": ("gz1001",),
            "participant": ("gz1001", "gz1002"),
            "coordinator": ("gz1001",),
        },
    )
    snapshot = replace(
        maintainer_snapshot(),
        catalog_candidates=(candidate,),
    )
    proposal = {
        "target": {
            "target_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-a",
            "work_package_id": "",
        },
        "patch": {
            "change_kind": "patch",
            "set_fields": {
                "title": "Feature A",
                "aliases": ["feature alias"],
                "goal_and_boundary": "Deliver the final feature boundary.",
                "business_lifecycle": "active",
                "primary_owner_user_id": "gz1001",
                "participant_user_ids": ["gz1001", "gz1002"],
                "coordinator_user_ids": ["gz1001"],
            },
        },
    }

    assert catalog_proposal_is_resultant_no_op(proposal, snapshot) is True
    assert (
        catalog_proposal_is_resultant_no_op(
            {
                **proposal,
                "patch": {
                    "change_kind": "patch",
                    "set_fields": {"title": "Feature A revised"},
                },
            },
            snapshot,
        )
        is False
    )
    assert (
        catalog_proposal_is_resultant_no_op(
            {
                **proposal,
                "patch": {
                    "change_kind": "patch",
                    "set_fields": {"planned_end": "2026-08-10"},
                },
            },
            snapshot,
        )
        is False
    )


def test_work_package_role_no_op_uses_object_identity_not_parent_workstream() -> None:
    candidate = CatalogObjectCandidate(
        object_kind="work_package",
        workstream_id="workstream-a",
        feature_id="feature-a",
        work_package_id="work-package-a",
        title="Work package A",
        participant_roles={
            "primary_owner": ("gz1270",),
            "contributor": ("gz1270",),
            "tester": ("gz1270",),
            "acceptance_owner": ("gz1270",),
        },
    )
    snapshot = replace(
        maintainer_snapshot(),
        catalog_candidates=(candidate,),
    )
    proposal = {
        "target": {
            "target_kind": "work_package",
            "workstream_id": "",
            "feature_id": "feature-a",
            "work_package_id": "work-package-a",
        },
        "patch": {
            "change_kind": "patch",
            "set_fields": {
                "primary_owner_user_id": "gz1270",
                "contributor_user_ids": ["gz1270"],
                "tester_user_ids": ["gz1270"],
                "acceptance_owner_user_ids": ["gz1270"],
            },
        },
    }

    assert catalog_proposal_is_resultant_no_op(proposal, snapshot) is True
    changed = {
        **proposal,
        "patch": {
            "change_kind": "patch",
            "set_fields": {
                **proposal["patch"]["set_fields"],
                "tester_user_ids": ["gz2000"],
            },
        },
    }
    assert catalog_proposal_is_resultant_no_op(changed, snapshot) is False


@pytest.mark.parametrize(
    "needle",
    ["work-package-target", "Critical integration rollout"],
)
def test_catalog_recall_reaches_rank_41_and_keeps_parent_closure_bounded(
    needle: str,
) -> None:
    fillers = [
        CatalogObjectCandidate(
            object_kind="workstream",
            workstream_id=f"workstream-filler-{index:03d}",
            feature_id="",
            work_package_id="",
            title=f"Filler stream {index:03d}",
        )
        for index in range(40)
    ]
    target = CatalogObjectCandidate(
        object_kind="work_package",
        workstream_id="workstream-target",
        feature_id="feature-target",
        work_package_id="work-package-target",
        title="Critical integration rollout",
    )
    feature = CatalogObjectCandidate(
        object_kind="feature",
        workstream_id="workstream-target",
        feature_id="feature-target",
        work_package_id="",
        title="Target feature",
    )
    workstream = CatalogObjectCandidate(
        object_kind="workstream",
        workstream_id="workstream-target",
        feature_id="",
        work_package_id="",
        title="Target stream",
    )
    recalled = recall_catalog_candidates(
        {
            "text": f"Please update {needle} now.",
            "projected_messages": [],
        },
        [*fillers, target, feature, workstream],
    )
    identities = {
        (item.object_kind, item.stable_object_id) for item in recalled
    }
    assert len(recalled) <= 40
    assert {
        ("work_package", "work-package-target"),
        ("feature", "feature-target"),
        ("workstream", "workstream-target"),
    }.issubset(identities)


def test_catalog_recall_fails_closed_when_required_set_exceeds_k() -> None:
    candidates = [
        CatalogObjectCandidate(
            object_kind="workstream",
            workstream_id=f"workstream-{index:03d}",
            feature_id="",
            work_package_id="",
            title=f"Stream {index:03d}",
        )
        for index in range(41)
    ]
    with pytest.raises(
        ValueError,
        match="progress_catalog_recall_required_exceeds_limit",
    ):
        recall_catalog_candidates(
            {
                "text": " ".join(item.workstream_id for item in candidates),
                "projected_messages": [],
            },
            candidates,
        )


def test_work_recall_batches_all_strong_hits_and_keeps_ambiguous_alias_together() -> None:
    candidates = [indexed_attention(index) for index in range(30)]
    strong_batches = recall_attention_candidate_batches(
        {
            "text": " ".join(item.work_package_id for item in candidates),
            "projected_messages": [],
        },
        candidates,
        source_kind="conversation_window",
    )
    assert [len(batch) for batch in strong_batches] == [24, 6]
    assert {
        item.work_package_id for batch in strong_batches for item in batch
    } == {item.work_package_id for item in candidates}

    ambiguous_candidates = [indexed_attention(index) for index in range(30)]
    ambiguous_candidates[28] = indexed_attention(
        28, aliases=("shared adapter alias",)
    )
    ambiguous_candidates[29] = indexed_attention(
        29, aliases=("shared adapter alias",)
    )
    ambiguous_batches = recall_attention_candidate_batches(
        {
            "text": "shared adapter alias",
            "projected_messages": [],
        },
        ambiguous_candidates,
        source_kind="conversation_window",
    )
    assert any(
        {item.work_package_id for item in batch}.issuperset(
            {"work-package-028", "work-package-029"}
        )
        for batch in ambiguous_batches
    )
    assert sum(len(batch) for batch in ambiguous_batches) == 2

    assert recall_attention_candidate_batches(
        {
            "text": "This window implements an unrelated design route.",
            "projected_messages": [],
        },
        ambiguous_candidates,
        source_kind="conversation_window",
    ) == []

    affinity_batches = recall_attention_candidate_batches(
        {
            "text": "Continue the already-bound task.",
            "projected_messages": [],
            "work_package_affinity_ids": ["work-package-029"],
        },
        ambiguous_candidates,
        source_kind="conversation_window",
    )
    assert [
        item.work_package_id
        for batch in affinity_batches
        for item in batch
    ] == ["work-package-029"]

    document_batches = recall_attention_candidate_batches(
        {"text": "", "projected_messages": []},
        candidates,
        source_kind="bound_document",
    )
    assert [len(batch) for batch in document_batches] == [24, 6]


def test_history_triage_requires_an_in_bounds_work_package_affinity() -> None:
    windows = [
        {
            "binding_id": "binding-a",
            "preview_digest": "preview-a",
            "preview": {"summary": "Design Route revision cleanup"},
        }
    ]
    candidates = history_triage_candidates()
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match="progress_history_triage_binding_required",
    ):
        validate_history_triage(
            {
                "results": [
                    {
                        "binding_id": "binding-a",
                        "preview_digest": "preview-a",
                        "decision": "relevant",
                        "matched_work_package_ids": [],
                        "catalog_proposal_candidate": False,
                        "reason": "shared implementation terms only",
                    }
                ]
            },
            windows,
            candidates,
            False,
        )
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match="progress_history_triage_work_package_out_of_bounds",
    ):
        validate_history_triage(
            {
                "results": [
                    {
                        "binding_id": "binding-a",
                        "preview_digest": "preview-a",
                        "decision": "relevant",
                        "matched_work_package_ids": ["design-route-task"],
                        "catalog_proposal_candidate": False,
                        "reason": "another route is not a candidate",
                    }
                ]
            },
            windows,
            candidates,
            False,
        )

    catalog_only = validate_history_triage(
        {
            "results": [
                {
                    "binding_id": "binding-a",
                    "preview_digest": "preview-a",
                    "decision": "relevant",
                    "matched_work_package_ids": [],
                    "catalog_proposal_candidate": True,
                    "reason": "maintainer explicitly planned a new feature",
                }
            ]
        },
        windows,
        candidates,
        True,
    )
    assert catalog_only[0]["catalog_proposal_candidate"] is True
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match="progress_history_triage_catalog_candidate_unauthorized",
    ):
        validate_history_triage(
            {
                "results": [
                    {
                        "binding_id": "binding-a",
                        "preview_digest": "preview-a",
                        "decision": "relevant",
                        "matched_work_package_ids": [],
                        "catalog_proposal_candidate": True,
                        "reason": "a member cannot open the catalog channel",
                    }
                ]
            },
            windows,
            candidates,
            False,
        )


def test_document_reconcile_cursor_is_bounded_rotating_and_rebinds_on_change() -> None:
    page, state, more = bound_document_reconcile_page(
        ["a.md", "b.md", "c.md"],
        {},
    )
    assert page == ["a.md"] and more is True
    page, state, more = bound_document_reconcile_page(
        ["a.md", "b.md", "c.md"],
        state,
    )
    assert page == ["b.md"] and more is True
    page, state, more = bound_document_reconcile_page(
        ["a.md", "c.md", "d.md"],
        state,
    )
    assert page == ["c.md"] and more is True
    page, state, more = bound_document_reconcile_page(
        ["a.md", "c.md", "d.md"],
        state,
    )
    assert page == ["d.md"] and more is True
    page, state, more = bound_document_reconcile_page(
        ["a.md", "c.md", "d.md"],
        state,
    )
    assert page == ["a.md"] and more is False
    next_cycle, _state, _more = bound_document_reconcile_page(
        ["a.md", "c.md", "d.md"],
        {"document_reconcile_after": state["document_reconcile_after"]},
    )
    assert next_cycle == ["c.md"]


def test_route_job_cursor_is_durable_without_dead_retry_columns(tmp_path: Path) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    first = store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:00:00+00:00",
        safe_payload={},
    )
    claimed = store.claim_route_jobs(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        now_epoch=100,
    )[0]
    store.continue_route_job(
        claimed["job_id"],
        claimed["lease_token"],
        payload={
            "document_reconcile_after": "b.md",
            "document_reconcile_remaining": 1,
            "document_reconcile_collection_digest": sha256_text("docs"),
        },
        retry_after_epoch=100,
    )
    reclaimed = store.claim_route_jobs(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        now_epoch=100,
    )[0]
    store.complete_route_job(
        reclaimed["job_id"],
        reclaimed["lease_token"],
        final_payload={"document_reconcile_after": "c.md"},
    )
    second = store.register_event_job(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:01:00+00:00",
        safe_payload={},
    )
    assert first["job_id"] != second["job_id"]
    assert store.latest_document_reconcile_cursor(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        exclude_job_id=second["job_id"],
    ) == "c.md"
    with store.transaction() as db:
        columns = {
            row[1] for row in db.execute("PRAGMA table_info(route_jobs)")
        }
    assert not {"dedupe_key", "attempt_count", "last_error"} & columns


def test_existing_catalog_patch_needs_no_title_and_new_ids_are_semantic_stable() -> None:
    snapshot = replace(
        verify_snapshot(),
        project=replace(verify_snapshot().project, role="maintainer"),
    )
    existing = {
        "target_kind": "work_package",
        "workstream_id": "workstream-a",
        "feature_id": "feature-a",
        "work_package_id": "work-package-a",
        "change_kind": "patch",
        "set_fields": {"goal_and_boundary": "Keep the adapter bounded."},
        "explicitness": "inferred",
        "missing_fact": "",
        "risk_flags": [],
    }
    proposal = build_maintainer_catalog_proposal(
        existing,
        processing_unit_id="unit-a",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("source-a"),
        occurred_at="2026-07-27T08:00:00+00:00",
        snapshot=snapshot,
    )
    assert proposal["patch"]["set_fields"] == existing["set_fields"]

    new_package = {
        **existing,
        "work_package_id": "",
        "change_kind": "upsert",
        "set_fields": {
            "title": "Implement the final adapter",
            "goal_and_boundary": "One final adapter only.",
        },
    }
    first = build_maintainer_catalog_proposal(
        new_package,
        processing_unit_id="unit-a",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("source-a"),
        occurred_at="2026-07-27T08:00:00+00:00",
        snapshot=snapshot,
    )
    second = build_maintainer_catalog_proposal(
        new_package,
        processing_unit_id="unit-b",
        source_ref_id="window-b",
        source_revision="3:4",
        source_hash=sha256_text("source-b"),
        occurred_at="2026-07-27T09:00:00+00:00",
        snapshot=snapshot,
    )
    assert first["target"]["work_package_id"] == second["target"]["work_package_id"]
    assert first["target"]["workstream_id"] == ""
    assert first["proposal_id"] != second["proposal_id"]
    assert first["explicitness"] == "ambiguous"
    assert "primary owner" in first["missing_fact"]

    member_item = replace(
        attention(),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
    )
    member_snapshot = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(member_item,),
    )
    promotion = {
        "promotion_kind": "new_work_package_candidate",
        "promotion_title": "Implement the final adapter",
        "promotion_goal_and_boundary": "One final adapter only.",
        "risk_flags": [],
    }
    member_first = build_member_promotion_proposal(
        promotion,
        attention=member_item,
        processing_unit_id="member-unit-a",
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("member-source-a"),
        occurred_at="2026-07-27T08:00:00+00:00",
        snapshot=member_snapshot,
    )
    member_second = build_member_promotion_proposal(
        promotion,
        attention=member_item,
        processing_unit_id="member-unit-b",
        source_kind="bound_document",
        source_ref_id="document-b",
        source_revision="revision-b",
        source_hash=sha256_text("member-source-b"),
        occurred_at="2026-07-27T09:00:00+00:00",
        snapshot=member_snapshot,
    )
    assert (
        member_first["target"]["work_package_id"]
        == member_second["target"]["work_package_id"]
    )
    assert member_first["proposal_id"] != member_second["proposal_id"]
    assert member_first["target"]["workstream_id"] == ""


def test_maintainer_catalog_outbox_requires_active_participation_and_survives_revision_advance() -> None:
    current = replace(
        maintainer_snapshot(),
        project=replace(
            maintainer_snapshot().project,
            role="maintainer",
            catalog_revision=2,
        ),
    )
    proposal_outbox = {
        "project_id": "project-a",
        "message_kind": "catalog_proposal",
        "payload": {"proposal_kind": "maintainer_catalog_change"},
        "authority_acl_version": 1,
        "authority_lifecycle_epoch": 1,
        "authority_catalog_revision": 1,
        "authority_grant_revision": 1,
    }

    assert outbox_authority_failure(proposal_outbox, current) == ""
    assert (
        outbox_authority_failure(
            proposal_outbox,
            maintainer_snapshot(active_background=False),
        )
        == "participation_grant_revoked"
    )
    assert (
        outbox_authority_failure(
            proposal_outbox,
            replace(
                maintainer_snapshot(),
                participation=replace(
                    maintainer_snapshot().participation,
                    background_enabled=False,
                    scope_binding_current=False,
                ),
            ),
        )
        == "participation_grant_revoked"
    )
    assert (
        outbox_authority_failure(
            {**proposal_outbox, "authority_acl_version": 0},
            current,
        )
        == "exact_authority_stale"
    )

    contribution_outbox = {
        **proposal_outbox,
        "message_kind": "work_package_contribution",
        "payload": {"target_selector": target_selector(catalog_revision=1)},
    }
    assert (
        outbox_authority_failure(contribution_outbox, current)
        == "exact_authority_stale"
    )


def test_grant_revision_fence_terminalizes_old_effect_but_resumes_same_grant_policy_suspend(
    tmp_path: Path,
) -> None:
    class ReceiptOnlyPort:
        def __init__(self) -> None:
            self.lookup_message_ids: list[str] = []
            self.submission_calls = 0

        def get_submission_receipt(
            self,
            *,
            project_id: str,
            message_id: str,
            payload_hash: str,
        ) -> dict[str, object]:
            self.lookup_message_ids.append(message_id)
            assert message_id == "observation-current-grant"
            return {
                "status": "terminal",
                "terminal_receipt": {
                    "status": "accepted",
                    "observation_id": message_id,
                    "submission_id": message_id,
                    "observation_kind": "work_package_contribution",
                    "project_id": project_id,
                    "payload_hash": payload_hash,
                },
            }

        def submit_work_package_contribution(self, _payload):
            self.submission_calls += 1
            raise AssertionError("terminal receipt must prevent resubmission")

    def contribution_payload(observation_id: str) -> dict[str, object]:
        return {
            "observation_id": observation_id,
            "payload_hash": sha256_text(observation_id),
            "target_selector": target_selector(),
            "contributor_role": "tester",
            "observed_stage": "",
            "understanding_delta": "",
            "approach_delta": "",
            "execution_plan_delta": "",
            "progress_delta": "",
            "blocker_delta": "",
            "next_action_delta": "",
            "completion_claim": False,
            "verification_claim": "Verification-only local claim.",
            "source": {"occurred_at": "2026-07-27T08:00:00+00:00"},
        }

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    port = ReceiptOnlyPort()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=port,  # type: ignore[arg-type]
    )
    for observation_id, grant_revision in (
        ("observation-old-grant", 1),
        ("observation-current-grant", 3),
    ):
        route.store.record_processing_effects(
            processing_unit_id=f"unit-{observation_id}",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id="project-a",
            source_kind="conversation_window",
            source_ref_id=f"window-{observation_id}",
            source_revision="1:2",
            source_hash=sha256_text(f"source-{observation_id}"),
            projection_digest=sha256_text(f"projection-{observation_id}"),
            outbox_messages=[
                {
                    "message_kind": "work_package_contribution",
                    "payload": contribution_payload(observation_id),
                    "authority_acl_version": 1,
                    "authority_lifecycle_epoch": 1,
                    "authority_catalog_revision": 1,
                    "authority_grant_revision": grant_revision,
                }
            ],
        )
    claimed = route.store.claim_due_outbox(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        limit=10,
    )
    assert len(claimed) == 2
    for item in claimed:
        route.store.suspend_outbox(
            outbox_id=str(item["outbox_id"]),
            lease_token=str(item["lease_token"]),
            reason="share_disabled",
        )

    active = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            grant_revision=3,
        ),
    )
    old = next(
        item for item in claimed if item["message_id"] == "observation-old-grant"
    )
    assert outbox_authority_failure(old, active) == (
        "participation_grant_revision_changed"
    )
    assert outbox_authority_failure_is_terminal(
        "participation_grant_revision_changed"
    ) is True

    assert route._rebind_current_outbox(identity, workspace, active) == {
        "resumed": 1,
        "terminalized": 1,
    }
    with route.store.transaction() as db:
        rows = db.execute(
            "SELECT message_id, status, authority_grant_revision, "
            "terminal_receipt_json FROM progress_outbox ORDER BY message_id"
        ).fetchall()
    by_message = {str(row["message_id"]): row for row in rows}
    assert by_message["observation-old-grant"]["status"] == "terminal"
    assert "participation_grant_revision_changed" in str(
        by_message["observation-old-grant"]["terminal_receipt_json"]
    )
    assert by_message["observation-current-grant"]["status"] == "pending"
    assert (
        int(by_message["observation-current-grant"]["authority_grant_revision"])
        == 3
    )

    drained = route._drain_outbox(
        identity,
        workspace,
        active,
        policies=state.get_policies(),
        execution_guard=lambda: None,
    )
    assert drained["claimed"] == 1
    assert len(drained["terminal"]) == 1
    assert port.lookup_message_ids == ["observation-current-grant"]
    assert port.submission_calls == 0


def test_new_catalog_objects_missing_formal_facts_are_forced_to_clarification() -> None:
    effects = validate_catalog_extractions(
        {
            "effects": [
                {
                    "target_kind": "feature",
                    "workstream_id": "",
                    "feature_id": "",
                    "work_package_id": "",
                    "change_kind": "upsert",
                    "set_fields_json": '{"title":"Final Feature"}',
                    "explicitness": "inferred",
                    "missing_fact": "",
                    "risk_flags": [],
                }
            ]
        },
        [],
    )
    assert effects[0]["explicitness"] == "ambiguous"
    assert "goal and boundary" in effects[0]["missing_fact"]
    assert "verification policy" in effects[0]["missing_fact"]
    existing = validate_catalog_extractions(
        {
            "effects": [
                {
                    "target_kind": "feature",
                    "workstream_id": "",
                    "feature_id": "feature-a",
                    "work_package_id": "",
                    "change_kind": "upsert",
                    "set_fields_json": '{"title":"Existing Feature"}',
                    "explicitness": "inferred",
                    "missing_fact": "",
                    "risk_flags": [],
                }
            ]
        },
        [
            {
                "object_kind": "feature",
                "workstream_id": "",
                "feature_id": "feature-a",
                "work_package_id": "",
            }
        ],
    )
    assert existing[0]["explicitness"] == "ambiguous"
    assert existing[0]["missing_fact"]

    active_feature = validate_catalog_extractions(
        {
            "effects": [
                {
                    "target_kind": "feature",
                    "workstream_id": "",
                    "feature_id": "",
                    "work_package_id": "",
                    "change_kind": "upsert",
                    "set_fields_json": (
                        '{"title":"Active Feature",'
                        '"goal_and_boundary":"Deliver it.",'
                        '"business_lifecycle":"active",'
                        '"verification_policy":'
                        '{"aggregation_mode":'
                        '"derived_from_required_work_packages"}}'
                    ),
                    "explicitness": "inferred",
                    "missing_fact": "",
                    "risk_flags": [],
                }
            ]
        },
        [],
    )
    assert active_feature[0]["explicitness"] == "ambiguous"
    assert "primary owner" in active_feature[0]["missing_fact"]

    work_package = validate_catalog_extractions(
        {
            "effects": [
                {
                    "target_kind": "work_package",
                    "workstream_id": "",
                    "feature_id": "feature-a",
                    "work_package_id": "",
                    "change_kind": "upsert",
                    "set_fields_json": '{"title":"New Work Package"}',
                    "explicitness": "inferred",
                    "missing_fact": "",
                    "risk_flags": [],
                }
            ]
        },
        [
            {
                "object_kind": "feature",
                "workstream_id": "",
                "feature_id": "feature-a",
                "work_package_id": "",
            }
        ],
    )
    assert work_package[0]["explicitness"] == "ambiguous"
    assert "goal and boundary" in work_package[0]["missing_fact"]
    assert "primary owner" in work_package[0]["missing_fact"]


def test_catalog_extraction_rejects_fields_outside_the_target_contract() -> None:
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match=(
            "progress_catalog_set_fields_unknown_fields:participant_roles"
        ),
    ):
        validate_catalog_extractions(
            {
                "effects": [
                    {
                        "target_kind": "feature",
                        "workstream_id": "",
                        "feature_id": "feature-a",
                        "work_package_id": "",
                        "change_kind": "patch",
                        "set_fields_json": json.dumps(
                            {
                                "participant_roles": {
                                    "developer": ["gz1001"]
                                }
                            }
                        ),
                        "explicitness": "inferred",
                        "missing_fact": "",
                        "risk_flags": [],
                    }
                ]
            },
            [
                {
                    "object_kind": "feature",
                    "workstream_id": "",
                    "feature_id": "feature-a",
                    "work_package_id": "",
                }
            ],
        )


def test_catalog_provider_material_discloses_the_exact_patch_field_contract() -> None:
    candidate = CatalogObjectCandidate(
        object_kind="feature",
        workstream_id="workstream-a",
        feature_id="feature-a",
        work_package_id="",
        title="Feature A",
    )
    payload = catalog_llm_candidate(candidate)
    material = progress_llm_call_material(
        {"projection_digest": sha256_text("catalog-field-contract")},
        phase="catalog",
        candidate_ids=[canonical_json(payload)],
    )

    assert "participant_roles" not in payload
    assert "participant_roles" not in payload["allowed_set_fields"]
    assert "participant_user_ids" in payload["allowed_set_fields"]
    assert "tester_user_ids" in material[
        "catalog_patch_allowed_fields"
    ]["work_package"]


def test_invalid_cached_catalog_shard_is_discarded_and_reextracted(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    snapshot = maintainer_snapshot()
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "workspace"),
        display_name="Workspace A",
    )
    processing_unit_id = "processing-unit-poisoned-catalog"
    projection_digest = sha256_text("poisoned-catalog-projection")
    operation_id = "progress-llm-operation-poisoned"
    candidate_payloads = [
        {
            "object_kind": "feature",
            "workstream_id": "",
            "feature_id": "feature-a",
            "work_package_id": "",
        }
    ]
    candidate_digest = sha256_text(
        canonical_json(
            sorted(canonical_json(item) for item in candidate_payloads)
        )
    )
    shard_id = stable_id(
        "progress-llm-shard",
        f"{processing_unit_id}:catalog:{candidate_digest}",
    )
    invalid_effect = {
        "target_kind": "feature",
        "workstream_id": "",
        "feature_id": "feature-a",
        "work_package_id": "",
        "change_kind": "patch",
        "set_fields": {
            "participant_roles": {"developer": ["gz1001"]}
        },
        "explicitness": "inferred",
        "missing_fact": "",
        "risk_flags": [],
    }
    valid_effect = {
        **invalid_effect,
        "set_fields": {"primary_owner_user_id": "gz1001"},
    }
    shard_identity = {
        "shard_id": shard_id,
        "processing_unit_id": processing_unit_id,
        "owner_user_id": identity.user_id,
        "workspace_id": workspace.workspace_id,
        "project_id": "project-a",
        "projection_digest": projection_digest,
        "phase": "catalog",
        "operation_id": operation_id,
        "candidate_digest": candidate_digest,
    }
    route.store.record_llm_shard(
        **shard_identity,
        result={"effects": [invalid_effect]},
    )
    llm_calls = 0

    def validate_effects(effects: list[dict[str, object]]) -> None:
        for effect in effects:
            build_maintainer_catalog_proposal(
                effect,
                processing_unit_id=processing_unit_id,
                source_ref_id="window-a",
                source_revision="1:2",
                source_hash=projection_digest,
                occurred_at="2026-07-27T08:00:00+00:00",
                snapshot=snapshot,
            )

    def invoke() -> list[dict[str, object]]:
        nonlocal llm_calls
        llm_calls += 1
        return [valid_effect]

    replay = route._load_or_run_llm_shard(
        processing_unit_id=processing_unit_id,
        projection_digest=projection_digest,
        phase="catalog",
        material={"operation_id": operation_id},
        candidate_payloads=candidate_payloads,
        identity=identity,
        workspace=workspace,
        snapshot=snapshot,
        llm_run_budget=ProgressLLMRunBudget(),
        validate_effects=validate_effects,
        invoke=invoke,
    )

    assert replay == [valid_effect]
    assert llm_calls == 1
    assert route.store.load_llm_shard(**shard_identity) == {
        "effects": [valid_effect]
    }


def test_outbox_reactivation_and_http_classification_are_fail_closed() -> None:
    outbox = {
        "message_kind": "work_package_contribution",
        "payload": {
            "target_selector": {"work_package_id": "work-package-a"},
            "source": {"occurred_at": "2026-07-27T08:00:00+00:00"},
        },
    }
    assert outbox_reactivation_failure(
        outbox,
        {"work-package-a": "2026-07-27T08:00:00+00:00"},
    ) == "source_precedes_reactivation_boundary"
    assert outbox_reactivation_failure(
        outbox,
        {"work-package-a": "2026-07-27T07:59:59+00:00"},
    ) == ""
    assert classify_outbox_http_error(
        HTTPError("https://central", 401, "", {}, None)
    ) == ("suspend", "conflict")
    assert classify_outbox_http_error(
        HTTPError("https://central", 403, "", {}, None)
    ) == ("terminal", "conflict")
    assert classify_outbox_http_error(
        HTTPError("https://central", 400, "", {}, None)
    ) == ("terminal", "rejected")
    assert classify_outbox_http_error(
        HTTPError("https://central", 409, "", {}, None)
    ) == ("terminal", "conflict")
    assert classify_outbox_http_error(
        HTTPError("https://central", 500, "", {}, None)
    ) == ("retry", "")


@pytest.mark.parametrize("terminal_status", ["accepted", "rejected"])
def test_submission_and_lookup_accept_only_final_terminal_contract(
    terminal_status: str,
) -> None:
    receipt = {"status": terminal_status, "identity": "opaque"}
    assert normalize_submission_response(receipt) == {
        "terminal_status": terminal_status,
        "receipt": receipt,
    }
    assert normalize_receipt_lookup(
        {"status": "terminal", "terminal_receipt": receipt}
    ) == {
        "terminal_status": terminal_status,
        "receipt": receipt,
    }


@pytest.mark.parametrize(
    "legacy_status",
    [
        "committed",
        "resolved",
        "conflict",
        "expired",
        "superseded",
        "processing",
        "retryable",
        "pending",
    ],
)
def test_submission_and_lookup_reject_all_legacy_status_aliases(
    legacy_status: str,
) -> None:
    with pytest.raises(
        ValueError,
        match="progress_submission_response_status_invalid",
    ):
        normalize_submission_response({"status": legacy_status})
    with pytest.raises(
        ValueError,
        match="progress_terminal_receipt_status_invalid",
    ):
        normalize_receipt_lookup(
            {
                "status": "terminal",
                "terminal_receipt": {"status": legacy_status},
            }
        )


def test_catalog_terminal_receipt_requires_complete_final_identity() -> None:
    outbox = {
        "message_kind": "catalog_proposal",
        "message_id": "proposal-a",
        "project_id": "project-a",
        "payload_hash": "proposal-hash-a",
    }
    accepted = {
        "status": "accepted",
        "proposal_id": "proposal-a",
        "project_id": "project-a",
        "payload_hash": "proposal-hash-a",
        "proposal_state": "pending",
    }
    validate_outbox_terminal_receipt(outbox, accepted)
    validate_outbox_terminal_receipt(
        outbox,
        {**accepted, "status": "rejected", "proposal_state": "expired"},
    )
    validate_outbox_terminal_receipt(
        outbox,
        {**accepted, "proposal_state": "no_op"},
    )

    for field, invalid in (
        ("status", "committed"),
        ("proposal_id", "proposal-b"),
        ("project_id", "project-b"),
        ("payload_hash", "proposal-hash-b"),
        ("proposal_state", "processing"),
    ):
        with pytest.raises(ValueError):
            validate_outbox_terminal_receipt(
                outbox,
                {**accepted, field: invalid},
            )
    for required_field in (
        "status",
        "proposal_id",
        "project_id",
        "payload_hash",
        "proposal_state",
    ):
        incomplete = dict(accepted)
        incomplete.pop(required_field)
        with pytest.raises(ValueError):
            validate_outbox_terminal_receipt(outbox, incomplete)
    with pytest.raises(
        ValueError,
        match="progress_terminal_receipt_proposal_state_invalid",
    ):
        validate_outbox_terminal_receipt(
            outbox,
            {**accepted, "status": "rejected"},
        )


def test_contribution_terminal_receipt_requires_both_ids_and_final_identity() -> None:
    outbox = {
        "message_kind": "work_package_contribution",
        "message_id": "observation-a",
        "project_id": "project-a",
        "payload_hash": "observation-hash-a",
    }
    accepted = {
        "status": "accepted",
        "observation_id": "observation-a",
        "submission_id": "observation-a",
        "observation_kind": "work_package_contribution",
        "project_id": "project-a",
        "payload_hash": "observation-hash-a",
    }
    validate_outbox_terminal_receipt(outbox, accepted)
    validate_outbox_terminal_receipt(
        outbox,
        {**accepted, "status": "rejected"},
    )

    for field, invalid in (
        ("status", "committed"),
        ("observation_id", "observation-b"),
        ("submission_id", "submission-b"),
        ("observation_kind", "verification_attestation"),
        ("project_id", "project-b"),
        ("payload_hash", "observation-hash-b"),
    ):
        with pytest.raises(ValueError):
            validate_outbox_terminal_receipt(
                outbox,
                {**accepted, field: invalid},
            )
    for required_field in (
        "status",
        "observation_id",
        "submission_id",
        "observation_kind",
        "project_id",
        "payload_hash",
    ):
        incomplete = dict(accepted)
        incomplete.pop(required_field)
        with pytest.raises(ValueError):
            validate_outbox_terminal_receipt(outbox, incomplete)


@pytest.mark.parametrize(
    "response_error",
    [
        ValueError("response_body_invalid_after_request"),
        TimeoutError("response_deadline_exceeded_after_request"),
        URLError("connection_closed_after_request"),
        ConnectionError("connection_reset_after_request"),
    ],
    ids=("malformed-response", "timeout", "url-error", "connection-error"),
)
def test_submission_response_loss_waits_for_receipt_instead_of_rejecting(
    tmp_path: Path,
    response_error: Exception,
) -> None:
    class ResponseLostPort:
        def get_submission_receipt(self, **_kwargs):
            return {"status": "not_found"}

        def submit_work_package_contribution(self, _payload):
            raise response_error

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=ResponseLostPort(),  # type: ignore[arg-type]
    )
    observation_id = "observation-response-lost"
    route.store.record_processing_effects(
        processing_unit_id="processing-response-lost",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-response-lost",
        source_revision="1:2",
        source_hash=sha256_text("response-lost-source"),
        projection_digest=sha256_text("response-lost-projection"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": {
                    "observation_id": observation_id,
                    "payload_hash": sha256_text(observation_id),
                    "target_selector": target_selector(),
                    "contributor_role": "tester",
                    "observed_stage": "",
                    "understanding_delta": "",
                    "approach_delta": "",
                    "execution_plan_delta": "",
                    "progress_delta": "",
                    "blocker_delta": "",
                    "next_action_delta": "",
                    "completion_claim": False,
                    "verification_claim": "Bounded verification claim.",
                    "source": {
                        "occurred_at": "2026-07-27T08:00:00+00:00"
                    },
                },
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )

    result = route._drain_outbox(
        identity,
        workspace,
        verify_snapshot(),
        policies=state.get_policies(),
        execution_guard=lambda: None,
    )

    assert result["terminal"] == []
    assert len(result["awaiting_receipt"]) == 1
    with route.store.transaction() as db:
        row = db.execute(
            "SELECT status, terminal_status FROM progress_outbox"
        ).fetchone()
    assert row["status"] == "awaiting_receipt"
    assert row["terminal_status"] == ""


def test_outbox_preemption_before_submission_releases_claim_immediately(
    tmp_path: Path,
) -> None:
    class MustNotCallPort:
        def get_submission_receipt(self, **_kwargs):
            raise AssertionError("receipt_lookup_after_preemption")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=MustNotCallPort(),  # type: ignore[arg-type]
    )
    for index in range(2):
        observation_id = f"observation-preempted-before-submit-{index}"
        route.store.record_processing_effects(
            processing_unit_id=f"processing-preempted-before-submit-{index}",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id="project-a",
            source_kind="conversation_window",
            source_ref_id=f"window-preempted-before-submit-{index}",
            source_revision="1:2",
            source_hash=sha256_text(
                f"source-preempted-before-submit-{index}"
            ),
            projection_digest=sha256_text(
                f"projection-preempted-before-submit-{index}"
            ),
            outbox_messages=[
                {
                    "message_kind": "work_package_contribution",
                    "payload": cancellation_test_contribution(observation_id),
                    "authority_acl_version": 1,
                    "authority_lifecycle_epoch": 1,
                    "authority_catalog_revision": 1,
                    "authority_grant_revision": 1,
                }
            ],
        )

    with pytest.raises(LeaseLostError, match="window_operation_active"):
        route._drain_outbox(
            identity,
            workspace,
            verify_snapshot(),
            policies=state.get_policies(),
            execution_guard=lambda: (_ for _ in ()).throw(
                LeaseLostError("window_operation_active")
            ),
        )

    with route.store.transaction() as db:
        rows = db.execute(
            "SELECT status, lease_token, lease_expires_at_epoch, last_error "
            "FROM progress_outbox ORDER BY outbox_id"
        ).fetchall()
    assert len(rows) == 2
    assert {str(row["status"]) for row in rows} == {"retryable"}
    assert {str(row["lease_token"]) for row in rows} == {""}
    assert {int(row["lease_expires_at_epoch"]) for row in rows} == {0}
    assert {str(row["last_error"]) for row in rows} == {
        "foreground_preempted"
    }


def test_outbox_preemption_after_submission_recovers_by_receipt_lookup(
    tmp_path: Path,
) -> None:
    class ReceiptAfterSubmissionPort:
        def __init__(self) -> None:
            self.receipt_available = False
            self.submission_calls = 0

        def get_submission_receipt(
            self,
            *,
            project_id: str,
            message_id: str,
            payload_hash: str,
        ):
            if not self.receipt_available:
                return {"status": "not_found"}
            return {
                "status": "terminal",
                "terminal_receipt": {
                    "status": "accepted",
                    "observation_id": message_id,
                    "submission_id": message_id,
                    "observation_kind": "work_package_contribution",
                    "project_id": project_id,
                    "payload_hash": payload_hash,
                },
            }

        def submit_work_package_contribution(self, _payload):
            self.submission_calls += 1
            self.receipt_available = True
            return {"status": "accepted"}

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    port = ReceiptAfterSubmissionPort()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=port,  # type: ignore[arg-type]
    )
    observation_id = "observation-preempted-after-submit"
    route.store.record_processing_effects(
        processing_unit_id="processing-preempted-after-submit",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-preempted-after-submit",
        source_revision="1:2",
        source_hash=sha256_text("source-preempted-after-submit"),
        projection_digest=sha256_text("projection-preempted-after-submit"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": cancellation_test_contribution(observation_id),
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )
    def foreground_guard() -> None:
        if port.receipt_available:
            raise LeaseLostError("window_operation_active")

    with pytest.raises(LeaseLostError, match="window_operation_active"):
        route._drain_outbox(
            identity,
            workspace,
            verify_snapshot(),
            policies=state.get_policies(),
            execution_guard=foreground_guard,
        )

    with route.store.transaction() as db:
        row = db.execute(
            "SELECT status, lease_token, lease_expires_at_epoch "
            "FROM progress_outbox"
        ).fetchone()
    assert port.submission_calls == 1
    assert str(row["status"]) == "awaiting_receipt"
    assert str(row["lease_token"]) == ""
    assert int(row["lease_expires_at_epoch"]) == 0

    recovered = route._drain_outbox(
        identity,
        workspace,
        verify_snapshot(),
        policies=state.get_policies(),
        execution_guard=lambda: None,
    )
    assert len(recovered["terminal"]) == 1
    assert port.submission_calls == 1


def test_document_cursor_cas_rolls_back_a_second_processing_effect(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    content_hash = sha256_text("one document revision")
    observed = store.record_document_observation(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_id="work-package-a",
        relative_path="plans/adapter.md",
        content_hash=content_hash,
    )
    cursor = {
        "work_package_id": "work-package-a",
        "relative_path": "plans/adapter.md",
        "revision": int(observed["observed_revision"]),
        "content_hash": content_hash,
        "expected_last_processed_revision": int(
            observed["expected_last_processed_revision"]
        ),
        "expected_last_processed_hash": str(
            observed["expected_last_processed_hash"]
        ),
        "expected_authorization_baseline_required": bool(
            observed["expected_authorization_baseline_required"]
        ),
    }
    common = {
        "owner_user_id": "gz1001",
        "workspace_id": "workspace-a",
        "project_id": "project-a",
        "source_kind": "bound_document",
        "source_ref_id": "document-a",
        "source_revision": content_hash,
        "source_hash": content_hash,
        "document_cursors": [cursor],
        "no_op_reason": "document_has_no_safe_progress_delta",
    }
    store.record_processing_effects(
        processing_unit_id="document-unit-a",
        projection_digest=sha256_text("candidate-set-a"),
        **common,
    )
    with pytest.raises(
        PublicProjectWorkProgressConflict,
        match="progress_document_revision_conflict",
    ):
        store.record_processing_effects(
            processing_unit_id="document-unit-b",
            projection_digest=sha256_text("candidate-set-b"),
            **common,
        )

    with store.transaction() as db:
        units = db.execute(
            "SELECT processing_unit_id FROM processing_units"
        ).fetchall()
    assert [row["processing_unit_id"] for row in units] == [
        "document-unit-a"
    ]


def test_document_cursor_cas_preserves_a_new_authorization_baseline(
    tmp_path: Path,
) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    content_hash = sha256_text("content observed before revocation")
    observed = store.record_document_observation(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_id="work-package-a",
        relative_path="plans/adapter.md",
        content_hash=content_hash,
    )
    store.require_document_reauthorization_baseline(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        bindings=[("work-package-a", "plans/adapter.md")],
    )
    stale_cursor = {
        "work_package_id": "work-package-a",
        "relative_path": "plans/adapter.md",
        "revision": int(observed["observed_revision"]),
        "content_hash": content_hash,
        "expected_last_processed_revision": int(
            observed["expected_last_processed_revision"]
        ),
        "expected_last_processed_hash": str(
            observed["expected_last_processed_hash"]
        ),
        "expected_authorization_baseline_required": bool(
            observed["expected_authorization_baseline_required"]
        ),
    }

    with pytest.raises(
        PublicProjectWorkProgressConflict,
        match="progress_document_revision_conflict",
    ):
        store.record_processing_effects(
            processing_unit_id="document-unit-before-revocation",
            owner_user_id="gz1001",
            workspace_id="workspace-a",
            project_id="project-a",
            source_kind="bound_document",
            source_ref_id="document-a",
            source_revision=content_hash,
            source_hash=content_hash,
            projection_digest=sha256_text("candidate-before-revocation"),
            document_cursors=[stale_cursor],
            no_op_reason="document_has_no_safe_progress_delta",
        )

    assert store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        work_package_id="work-package-a",
        relative_path="plans/adapter.md",
    ) is True
    with store.transaction() as db:
        count = db.execute(
            "SELECT COUNT(*) FROM processing_units"
        ).fetchone()[0]
    assert count == 0


def test_tombstone_prune_waits_for_suspended_outbox(tmp_path: Path) -> None:
    store = PublicProjectWorkProgressStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(state="warm"),
    )
    store.apply_snapshot(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        snapshot=verify_snapshot(),
    )
    payload = {
        "observation_id": "observation-a",
        "payload_hash": sha256_text("observation-a"),
        "target_selector": target_selector(),
        "source": {"occurred_at": "2026-07-27T07:00:00+00:00"},
    }
    store.record_processing_effects(
        processing_unit_id="unit-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("source-a"),
        projection_digest=sha256_text("projection-a"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": payload,
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )
    claimed = store.claim_due_outbox(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
    )[0]
    store.suspend_outbox(
        outbox_id=claimed["outbox_id"],
        lease_token=claimed["lease_token"],
        reason="share_disabled",
    )
    assert store.prune_caught_up_tombstones(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
    ) == 0
    assert store.terminalize_workspace_outbox(
        owner_user_id="gz1001",
        workspace_id="workspace-a",
        reason="project_authority_changed",
    ) == 1
    assert store.prune_caught_up_tombstones(
        project_id="project-a",
        owner_user_id="gz1001",
        workspace_id="workspace-a",
    ) == 1


def test_ambiguous_binding_suspends_but_not_public_terminalizes(
    tmp_path: Path,
) -> None:
    class NegativePort:
        def __init__(self) -> None:
            self.status = "ambiguous_project_binding"

        def fetch_background_snapshot(self, **_kwargs):
            return {
                "schema_version": "public_project_work_background_snapshot.v1",
                "project": {
                    "status": self.status,
                    "reason": self.status,
                },
                "participation": {
                    "project_id": "",
                    "principal_user_id": "gz1001",
                    "participation_mode": "disabled",
                    "allowed_attention_modes": [],
                    "grant_revision": 0,
                    "background_enabled": False,
                    "scope_binding_current": False,
                },
                "attention_items": [],
                "catalog_candidates": [],
                "pending_clarifications": [],
                "catalog_pointer": None,
            }

    class SuspensionPort:
        def suspend_adoption(self, **_kwargs):
            return {"status": "suspended"}

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    background = NegativePort()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=SuspensionPort(),  # type: ignore[arg-type]
        background_port=background,  # type: ignore[arg-type]
    )
    bound_item = replace(
        attention(),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text("catalog baseline"),
                document_role="implementation_plan",
            ),
        ),
    )
    active_snapshot = replace(
        verify_snapshot(),
        attention_items=(bound_item,),
    )
    route.store.apply_snapshot(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        snapshot=active_snapshot,
    )
    route.store.record_document_observation(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=bound_item.work_package_id,
        relative_path="plans/adapter.md",
        content_hash=sha256_text("local document"),
    )
    route.store.register_event_job(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:01:00+00:00",
        safe_payload={},
    )
    route.store.record_processing_effects(
        processing_unit_id="unit-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("source-a"),
        projection_digest=sha256_text("projection-a"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": {
                    "observation_id": "observation-a",
                    "payload_hash": sha256_text("observation-a"),
                },
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )
    ambiguous = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )
    assert ambiguous["discarded_jobs"] == 0
    assert ambiguous["terminalized_outbox"] == 0
    assert ambiguous["suspended_outbox"] == 1
    assert ambiguous["cleared_authority_state"] == 0
    assert ambiguous["source_boundary"] == {
        "inactive_attention": 1,
        "document_baselines": 1,
    }
    assert route.store.due_summary(
        identity.user_id,
        workspace.workspace_id,
    )["route_jobs"]["count"] == 1
    assert route.store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=bound_item.work_package_id,
        relative_path="plans/adapter.md",
    ) is True
    assert route.store.suspended_outbox(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )

    background.status = "not_public_project"
    not_public = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )
    assert not_public["discarded_jobs"] == 1
    assert not_public["terminalized_outbox"] == 1
    assert not_public["suspended_outbox"] == 0
    assert not_public["cleared_authority_state"] == 2
    assert route.store.due_summary(
        identity.user_id,
        workspace.workspace_id,
    )["route_jobs"]["count"] == 0
    assert route.store.suspended_outbox(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    ) == []


def test_route_disable_suspends_source_state_for_reenable_baseline(
    tmp_path: Path,
) -> None:
    class SuspensionPort:
        def suspend_adoption(self, **_kwargs):
            return {"status": "suspended"}

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=SuspensionPort(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    bound_item = replace(
        attention(),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text("catalog baseline"),
                document_role="implementation_plan",
            ),
        ),
    )
    active_snapshot = replace(
        verify_snapshot(),
        attention_items=(bound_item,),
    )
    route.store.apply_snapshot(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        snapshot=active_snapshot,
    )
    route.store.record_document_observation(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=bound_item.work_package_id,
        relative_path="plans/adapter.md",
        content_hash=sha256_text("local document"),
    )
    disabled = replace(state.get_policies(), route_enabled=False)
    state.save_policies(disabled)
    result = route.drain_due_work(identity, workspace, disabled)
    assert result["status"] == "disabled"
    assert result["source_boundary"] == {
        "inactive_attention": 1,
        "document_baselines": 1,
    }
    assert route.store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=bound_item.work_package_id,
        relative_path="plans/adapter.md",
    ) is True
    route.store.apply_snapshot(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        snapshot=active_snapshot,
        new_hot_requires_boundary=True,
    )
    assert set(
        route.store.reactivation_boundaries(
            project_id="project-a",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            work_package_ids=["work-package-a"],
        )
    ) == {"work-package-a"}


def test_projection_llm_receives_bounded_material_without_owner_duplication(
    tmp_path: Path,
) -> None:
    owner_marker = "OWNER_ONLY_PROGRESS_EVIDENCE"
    context_marker = "ASSISTANT_CONTEXT_ONLY"

    class CapturingLLM:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        def extract_catalog_proposals(self, **kwargs):
            self.calls.append(dict(kwargs))
            return []

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_progress_llm_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    llm = CapturingLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    digest = sha256_text("bounded-provider-material")
    route._process_projection(
        {
            "processing_unit_id": "bounded-provider-unit",
            "source_ref_id": "bounded-provider-window",
            "cursor_range": "1:3",
            "projection_digest": digest,
            "text": "unused-full-projection-" + "z" * 80_000,
            "projected_messages": [
                {
                    "cursor": 1,
                    "role": "user",
                    "text": owner_marker + "x" * 40_000,
                    "content_hash": sha256_text("owner-message"),
                    "timestamp": "2026-07-27T08:00:00+00:00",
                    "evidence_role": "owner_statement",
                },
                {
                    "cursor": 2,
                    "role": "assistant",
                    "text": context_marker + "y" * 40_000,
                    "content_hash": sha256_text("context-message"),
                    "timestamp": "2026-07-27T08:01:00+00:00",
                    "evidence_role": "context_only",
                },
            ],
            "occurred_at": "2026-07-27T08:01:00+00:00",
        },
        identity=identity,
        workspace=workspace,
        snapshot=maintainer_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert len(llm.calls) == 1
    material = llm.calls[0]["material"]
    assert isinstance(material, dict)
    assert owner_marker in material["text"]
    assert len(material["text"].encode("utf-8")) <= PROGRESS_OWNER_MATERIAL_BYTES
    context_messages = material["projected_messages"]
    assert isinstance(context_messages, list)
    assert context_marker in "".join(str(item["text"]) for item in context_messages)
    assert owner_marker not in "".join(
        str(item["text"]) for item in context_messages
    )
    assert all(
        item["evidence_role"] == "agent_progress_report"
        for item in context_messages
    )
    assert material["text_evidence_ref_ids"]
    assert context_messages[0]["evidence_ref"]
    assert sum(
        len(str(item["text"]).encode("utf-8")) for item in context_messages
    ) <= PROGRESS_CONTEXT_MATERIAL_BYTES
    assert progress_analysis_input_bytes(
        "extract_public_project_work_catalog_proposal",
        material,
        llm.calls[0]["catalog_candidates"],
        pending_clarifications=llm.calls[0]["pending_clarifications"],
    ) <= PROGRESS_LLM_MAX_INPUT_BYTES


def test_projection_material_rejects_mojibake_as_factual_evidence() -> None:
    damaged = (
        "浣犲厛鏀?锛屾垜浠?闇?瑕佹?鏌ョ湅浠诲姟瀹屾垚鎯呭喌锛?"
        "Agent 鎶ュ憡璺?鐢卞凡瀹屾垚锛屾祴璇?閫氳繃銆?"
    )
    projection = {
        "projection_digest": sha256_text("damaged-projection"),
        "occurred_at": "2026-07-28T20:00:00+08:00",
        "text": damaged,
        "projected_messages": [
            {
                "cursor": 1,
                "role": "user",
                "text": damaged,
                "content_hash": sha256_text(damaged),
                "timestamp": "2026-07-28T20:00:00+08:00",
                "evidence_role": "owner_statement",
            },
            {
                "cursor": 2,
                "role": "assistant",
                "text": damaged,
                "content_hash": sha256_text("assistant:" + damaged),
                "timestamp": "2026-07-28T20:01:00+08:00",
                "evidence_role": "agent_progress_report",
            },
        ],
    }

    material = projection_material(projection)

    assert progress_message_text_is_reliable(damaged) is False
    assert material["text"] == ""
    assert material["projected_messages"] == []
    assert material["evidence_refs"] == []
    assert progress_material_has_factual_evidence(material) is False


def test_projection_material_keeps_valid_code_question_marks() -> None:
    owner_text = "任务已完成：使用 value?.result ?? fallback，并等待负责人验收。"
    projection = {
        "projection_digest": sha256_text("valid-question-marks"),
        "occurred_at": "2026-07-28T20:00:00+08:00",
        "text": owner_text,
        "projected_messages": [
            {
                "cursor": 1,
                "role": "user",
                "text": owner_text,
                "content_hash": sha256_text(owner_text),
                "timestamp": "2026-07-28T20:00:00+08:00",
                "evidence_role": "owner_statement",
            }
        ],
    }

    material = projection_material(projection)

    assert progress_message_text_is_reliable(owner_text) is True
    assert material["text"] == owner_text
    assert len(material["projected_messages"]) == 1
    assert progress_material_has_factual_evidence(material) is True


def test_catalog_only_history_projection_never_enters_work_extractor(
    tmp_path: Path,
) -> None:
    class CatalogOnlyLLM:
        def __init__(self) -> None:
            self.catalog_calls = 0

        def extract_catalog_proposals(self, **_kwargs):
            self.catalog_calls += 1
            return []

        def extract_work_package_contributions(self, **_kwargs):
            raise AssertionError("catalog_only_history_entered_work_extractor")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    llm = CatalogOnlyLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    owner_text = "建立一个新的公开项目功能，并补充负责人和验收条件。"
    digest = sha256_text("catalog-only-history-projection")
    budget = ProgressLLMRunBudget()

    result = route._process_projection(
        {
            "processing_unit_id": "catalog-only-history-unit",
            "source_ref_id": "catalog-only-history-window",
            "cursor_range": "1:1",
            "projection_digest": digest,
            "text": owner_text,
            "coverage": {
                "history_projection_mode": "bounded_preview",
                "work_package_affinity_ids": [],
                "catalog_proposal_candidate": True,
            },
            "projected_messages": [
                {
                    "cursor": 1,
                    "role": "user",
                    "text": owner_text,
                    "content_hash": sha256_text(owner_text),
                    "timestamp": "2026-07-28T20:00:00+08:00",
                    "evidence_role": "owner_statement",
                }
            ],
            "occurred_at": "2026-07-28T20:00:00+08:00",
        },
        identity=identity,
        workspace=workspace,
        snapshot=maintainer_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=budget,
        execution_guard=lambda: None,
    )

    assert llm.catalog_calls == 1
    assert budget.used == 1
    assert result["receipts"][0]["effect_kind"] == "durable_no_op"


def test_projection_with_only_mojibake_is_durable_no_op_without_llm(
    tmp_path: Path,
) -> None:
    class LLMmustNotRun:
        def __getattr__(self, name: str):
            raise AssertionError(f"mojibake_started_llm:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=LLMmustNotRun(),  # type: ignore[arg-type]
    )
    damaged = (
        "浣犲厛鏀?锛屾垜浠?闇?瑕佹?鏌ョ湅浠诲姟瀹屾垚鎯呭喌锛?"
        "Agent 鎶ュ憡璺?鐢卞凡瀹屾垚锛屾祴璇?閫氳繃銆?"
    )
    digest = sha256_text("mojibake-no-op")
    budget = ProgressLLMRunBudget()

    result = route._process_projection(
        {
            "processing_unit_id": "mojibake-no-op-unit",
            "source_ref_id": "mojibake-window",
            "cursor_range": "1:2",
            "projection_digest": digest,
            "text": damaged,
            "projected_messages": [
                {
                    "cursor": 1,
                    "role": "user",
                    "text": damaged,
                    "content_hash": sha256_text(damaged),
                    "timestamp": "2026-07-28T20:00:00+08:00",
                    "evidence_role": "owner_statement",
                },
                {
                    "cursor": 2,
                    "role": "assistant",
                    "text": damaged,
                    "content_hash": sha256_text("assistant:" + damaged),
                    "timestamp": "2026-07-28T20:01:00+08:00",
                    "evidence_role": "agent_progress_report",
                },
            ],
            "occurred_at": "2026-07-28T20:01:00+08:00",
        },
        identity=identity,
        workspace=workspace,
        snapshot=maintainer_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=budget,
        execution_guard=lambda: None,
    )

    assert result["receipts"] == [
        {
            "receipt_schema": "public_project_work_local_effect.v1",
            "processing_unit_id": "mojibake-no-op-unit",
            "effect_kind": "durable_no_op",
            "reason": "no_reliable_progress_evidence",
        }
    ]
    assert budget.used == 0


def test_history_triage_dynamic_box_never_sends_oversized_request(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    oversized = {
        "binding_id": "binding-oversized",
        "lease_token": "lease-oversized",
        "preview_digest": "preview-oversized",
        "preview": {"padding": "x" * PROGRESS_LLM_MAX_INPUT_BYTES},
    }
    bounded = [
        {
            "binding_id": f"binding-{index}",
            "lease_token": f"lease-{index}",
            "preview_digest": f"preview-{index}",
            "preview": {"padding": "y" * 18_000},
        }
        for index in range(5)
    ]
    claimed = [oversized, *bounded]

    class Runtime:
        def __init__(self) -> None:
            self.continued: list[str] = []
            self.deferred: list[str] = []
            self.committed: list[str] = []

        def due_history_triage_work(self, **_kwargs):
            return {"status": "due", "due_count": len(claimed), "pending_count": len(claimed)}

        def claim_history_triage_batch(self, **_kwargs):
            return list(claimed)

        def continue_history_triage(self, **kwargs):
            self.continued.append(str(kwargs["binding_id"]))

        def defer_history_triage(self, **kwargs):
            self.deferred.append(str(kwargs["binding_id"]))

        def commit_history_triage(self, **kwargs):
            self.committed.append(str(kwargs["binding_id"]))
            return {"binding_id": str(kwargs["binding_id"]), "status": "rejected"}

    class CapturingLLM:
        def __init__(self) -> None:
            self.windows: list[dict[str, object]] = []
            self.candidates: list[dict[str, object]] = []

        def triage_history_windows(
            self,
            windows,
            work_package_candidates,
            catalog_proposal_authorized,
        ):
            self.windows = [dict(item) for item in windows]
            self.candidates = [dict(item) for item in work_package_candidates]
            assert catalog_proposal_authorized is False
            return [
                {
                    "binding_id": str(item["binding_id"]),
                    "preview_digest": str(item["preview_digest"]),
                    "decision": "rejected",
                    "matched_work_package_ids": [],
                    "catalog_proposal_candidate": False,
                    "reason": "bounded preview is unrelated",
                }
                for item in windows
            ]

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = Runtime()
    llm = CapturingLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    budget = ProgressLLMRunBudget()
    result = route._drain_history_triage(
        identity,
        workspace,
        verify_snapshot(),
        llm_run_budget=budget,
        execution_guard=lambda: None,
    )

    assert result["status"] == "partial"
    assert llm.windows
    assert (
        progress_history_triage_input_bytes(
            llm.windows, llm.candidates, False
        )
        <= PROGRESS_LLM_MAX_INPUT_BYTES
    )
    assert "binding-oversized" in runtime.deferred
    assert "binding-oversized" not in runtime.committed
    assert set(runtime.continued) | set(runtime.deferred) | set(runtime.committed) == {
        str(item["binding_id"]) for item in claimed
    }
    assert budget.used == 1


def test_bounded_progress_material_is_the_only_provider_shape() -> None:
    material = bounded_progress_material(
        {
            "projection_digest": sha256_text("bounded-shape"),
            "source_kind": "conversation_window",
            "text": "fallback" * 20_000,
            "projected_messages": [],
            "occurred_at": "2026-07-27T08:00:00+00:00",
            "evidence_refs": [],
        },
        candidate_phrases=(),
    )
    assert len(material["text"].encode("utf-8")) <= PROGRESS_OWNER_MATERIAL_BYTES
    assert material["projected_messages"] == []


def test_maintainer_catalog_history_triage_does_not_require_work_attention(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = {
        "binding_id": "binding-catalog-only",
        "lease_token": "lease-catalog-only",
        "preview_digest": "preview-catalog-only",
        "preview": {"summary": "Create a new governed feature."},
    }

    class Runtime:
        def __init__(self) -> None:
            self.committed: dict[str, object] = {}

        def due_history_triage_work(self, **_kwargs):
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_history_triage_batch(self, **_kwargs):
            return [item]

        def commit_history_triage(self, **kwargs):
            self.committed = dict(kwargs)
            return {
                "binding_id": str(kwargs["binding_id"]),
                "status": "relevant",
            }

    class CatalogOnlyLLM:
        def triage_history_windows(
            self,
            windows,
            work_package_candidates,
            catalog_proposal_authorized,
        ):
            assert work_package_candidates == []
            assert catalog_proposal_authorized is True
            return [
                {
                    "binding_id": str(windows[0]["binding_id"]),
                    "preview_digest": str(windows[0]["preview_digest"]),
                    "decision": "relevant",
                    "matched_work_package_ids": [],
                    "catalog_proposal_candidate": True,
                    "reason": "maintainer explicitly planned a new feature",
                }
            ]

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = Runtime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=CatalogOnlyLLM(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )

    result = route._drain_history_triage(
        identity,
        workspace,
        maintainer_snapshot(),
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert result["status"] == "ok"
    assert runtime.committed["work_package_affinity_ids"] == []
    assert runtime.committed["catalog_proposal_candidate"] is True


def test_history_triage_preemption_releases_only_uncommitted_claims(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        {
            "binding_id": f"binding-{index}",
            "lease_token": f"lease-{index}",
            "preview_digest": f"preview-{index}",
            "preview": {"summary": "Verify the final progress route."},
            "triage_attempts": 1,
        }
        for index in range(2)
    ]

    class Runtime:
        def __init__(self) -> None:
            self.committed: set[str] = set()
            self.released: list[str] = []

        def due_history_triage_work(self, **_kwargs):
            return {"status": "due", "due_count": 2, "pending_count": 2}

        def claim_history_triage_batch(self, **_kwargs):
            return items

        def commit_history_triage(self, **kwargs):
            binding_id = str(kwargs["binding_id"])
            self.committed.add(binding_id)
            return {"binding_id": binding_id, "status": "relevant"}

        def continue_history_triage(self, **kwargs):
            binding_id = str(kwargs["binding_id"])
            if binding_id in self.committed:
                raise RuntimeError("already_committed")
            self.released.append(binding_id)

    class TriageLLM:
        def triage_history_windows(
            self,
            windows,
            _work_package_candidates,
            _catalog_proposal_authorized,
        ):
            return [
                {
                    "binding_id": str(item["binding_id"]),
                    "preview_digest": str(item["preview_digest"]),
                    "decision": "relevant",
                    "matched_work_package_ids": ["work-package-a"],
                    "catalog_proposal_candidate": False,
                    "reason": "the window reports work on the assigned task",
                }
                for item in windows
            ]

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = Runtime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=TriageLLM(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    guard_calls = 0

    def foreground_guard() -> None:
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 5:
            raise LeaseLostError("window_operation_active")

    with pytest.raises(LeaseLostError, match="window_operation_active"):
        route._drain_history_triage(
            identity,
            workspace,
            verify_snapshot(),
            llm_run_budget=ProgressLLMRunBudget(),
            execution_guard=foreground_guard,
        )

    assert runtime.committed == {"binding-0"}
    assert runtime.released == ["binding-1"]


def test_progress_window_history_triage_partitions_origins_and_keeps_history_detached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    items = [
        {
            "binding_id": "binding-active",
            "lease_token": "lease-active",
            "preview_digest": "preview-active",
            "preview": {"summary": "Verify the progress route."},
            "triage_attempts": 1,
            "origin_window_id_hash": "window-active",
            "activity_generation": 2,
        },
        {
            "binding_id": "binding-quiet",
            "lease_token": "lease-quiet",
            "preview_digest": "preview-quiet",
            "preview": {"summary": "Verify the progress route."},
            "triage_attempts": 1,
            "origin_window_id_hash": "window-quiet",
            "activity_generation": 3,
        },
        {
            "binding_id": "binding-history",
            "lease_token": "lease-history",
            "preview_digest": "preview-history",
            "preview": {"summary": "Verify the progress route."},
            "triage_attempts": 1,
            "origin_window_id_hash": "detached-window-history",
            "activity_generation": 0,
        },
    ]

    class Runtime:
        def __init__(self) -> None:
            self.committed: list[str] = []
            self.released: list[str] = []
            self.due_kwargs: dict[str, object] = {}
            self.claim_kwargs: dict[str, object] = {}

        def due_history_triage_work(self, **kwargs):
            self.due_kwargs = dict(kwargs)
            return {"status": "due", "due_count": 3, "pending_count": 3}

        def claim_history_triage_batch(self, **kwargs):
            self.claim_kwargs = dict(kwargs)
            return items

        def commit_history_triage(self, **kwargs):
            binding_id = str(kwargs["binding_id"])
            self.committed.append(binding_id)
            return {"binding_id": binding_id, "status": "relevant"}

        def continue_history_triage(self, **kwargs):
            self.released.append(str(kwargs["binding_id"]))

    class LLM:
        def __init__(self) -> None:
            self.groups: list[list[str]] = []

        def triage_history_windows(
            self,
            windows,
            _work_package_candidates,
            _catalog_proposal_authorized,
        ):
            self.groups.append(
                [str(item["binding_id"]) for item in windows]
            )
            return [
                {
                    "binding_id": str(item["binding_id"]),
                    "preview_digest": str(item["preview_digest"]),
                    "decision": "relevant",
                    "matched_work_package_ids": ["work-package-a"],
                    "catalog_proposal_candidate": False,
                    "reason": "assigned task progress",
                }
                for item in windows
            ]

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = Runtime()
    llm = LLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )

    def guard(origin_window_id_hash: str = "") -> None:
        if origin_window_id_hash == "window-active":
            raise LeaseLostError("window_operation_active")

    result = route._drain_history_triage(
        identity,
        workspace,
        verify_snapshot(),
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=guard,
        excluded_origin_window_id_hashes=("window-excluded",),
    )

    assert runtime.due_kwargs["excluded_origin_window_id_hashes"] == (
        "window-excluded",
    )
    assert runtime.claim_kwargs["excluded_origin_window_id_hashes"] == (
        "window-excluded",
    )
    assert llm.groups == [["binding-quiet"], ["binding-history"]]
    assert runtime.committed == ["binding-quiet", "binding-history"]
    assert runtime.released == ["binding-active"]
    assert result["status"] == "partial"
    assert result["released"][0]["origin_window_id_hash"] == (
        "window-active"
    )


def test_history_triage_does_not_claim_without_an_authorized_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Runtime:
        def due_history_triage_work(self, **_kwargs):
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_history_triage_batch(self, **_kwargs):
            raise AssertionError("history_claimed_without_authorized_target")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=Runtime(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    snapshot = replace(verify_snapshot(), attention_items=())

    result = route._drain_history_triage(
        identity,
        workspace,
        snapshot,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert result["status"] == "idle"
    assert result["reason"] == (
        "progress_history_triage_candidates_unavailable"
    )


def test_history_triage_does_not_report_retry_when_durable_defer_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    item = {
        "binding_id": "binding-a",
        "lease_token": "lease-a",
        "preview_digest": "preview-a",
        "preview": {"summary": "bounded"},
        "triage_attempts": 1,
    }

    class Runtime:
        def due_history_triage_work(self, **_kwargs):
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_history_triage_batch(self, **_kwargs):
            return [item]

        def defer_history_triage(self, **_kwargs):
            raise RuntimeError("durable triage defer failed")

    class FailingLLM:
        def triage_history_windows(
            self,
            _windows,
            _work_package_candidates,
            _catalog_proposal_authorized,
        ):
            raise RuntimeError("provider failed")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=Runtime(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=FailingLLM(),  # type: ignore[arg-type]
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    with pytest.raises(RuntimeError, match="^durable triage defer failed$"):
        route._drain_history_triage(
            identity,
            workspace,
            verify_snapshot(),
            llm_run_budget=ProgressLLMRunBudget(),
            execution_guard=lambda: None,
        )


def test_projection_does_not_report_continued_when_persistence_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    projection = {
        "processing_unit_id": "processing-unit-a",
        "lease_token": "lease-a",
    }

    class Runtime:
        def due_projection_work(self, **_kwargs):
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(self, **_kwargs):
            return [projection]

        def projection_batch_lease(self, *_args, **_kwargs):
            return nullcontext(lambda: None)

        def validate_claimed_projection(self, *_args, **_kwargs):
            return None

        def continue_processing_unit(self, **_kwargs):
            raise RuntimeError("durable projection continuation failed")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=Runtime(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )

    def require_continuation(*_args, **_kwargs):
        raise ProgressLLMContinuationRequired("budget exhausted")

    monkeypatch.setattr(route, "_process_projection", require_continuation)
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    with pytest.raises(
        RuntimeError,
        match="^durable projection continuation failed$",
    ):
        route._drain_projections(
            identity,
            workspace,
            verify_snapshot(),
            reactivation_boundaries={},
            llm_run_budget=ProgressLLMRunBudget(),
            execution_guard=lambda: None,
        )


def test_projection_preemption_preserves_effects_and_releases_source_claim(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    projection_digest = sha256_text("preempted-projection")
    projection = {
        "processing_unit_id": "processing-unit-preempted",
        "source_ref_id": "window-preempted",
        "cursor_range": "1:2",
        "projection_digest": projection_digest,
        "lease_token": "lease-preempted",
    }

    class Runtime:
        def __init__(self) -> None:
            self.released: list[str] = []

        def due_projection_work(self, **_kwargs):
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(self, **_kwargs):
            return [projection]

        def projection_batch_lease(self, *_args, **kwargs):
            return nullcontext(kwargs["execution_guard"])

        def validate_claimed_projection(self, *_args, **_kwargs):
            return None

        def commit_processing_unit(self, **_kwargs):
            raise AssertionError("preempted_projection_was_committed")

        def release_projection_batch(self, **kwargs):
            self.released.extend(
                str(item["processing_unit_id"])
                for item in kwargs["projections"]
            )

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = Runtime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )

    def persist_effect(*_args, **_kwargs):
        receipts = route.store.record_processing_effects(
            processing_unit_id="processing-unit-preempted",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id="project-a",
            source_kind="conversation_window",
            source_ref_id="window-preempted",
            source_revision="1:2",
            source_hash=projection_digest,
            projection_digest=projection_digest,
            outbox_messages=[
                {
                    "message_kind": "work_package_contribution",
                    "payload": cancellation_test_contribution(
                        "preempted-projection-observation"
                    ),
                    "authority_acl_version": 1,
                    "authority_lifecycle_epoch": 1,
                    "authority_catalog_revision": 1,
                    "authority_grant_revision": 1,
                }
            ],
        )
        return {"receipts": receipts}

    monkeypatch.setattr(route, "_process_projection", persist_effect)
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    guard_calls = 0

    def foreground_guard() -> None:
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 2:
            raise LeaseLostError("window_operation_active")

    with pytest.raises(LeaseLostError, match="window_operation_active"):
        route._drain_projections(
            identity,
            workspace,
            verify_snapshot(),
            reactivation_boundaries={},
            llm_run_budget=ProgressLLMRunBudget(),
            execution_guard=foreground_guard,
        )

    assert runtime.released == ["processing-unit-preempted"]
    assert route.store.completed_processing_receipts(
        processing_unit_id="processing-unit-preempted",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-preempted",
        source_revision="1:2",
        source_hash=projection_digest,
        projection_digest=projection_digest,
    ) is not None
    assert route.store.due_summary(
        identity.user_id,
        workspace.workspace_id,
    )["outbox"]["count"] == 1


def test_progress_window_projection_preemption_is_origin_local_and_uses_atomic_release(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    projection_digest = sha256_text("quiet-window-projection")
    projection = {
        "processing_unit_id": "processing-unit-window-quiet",
        "source_ref_id": "window-source-quiet",
        "cursor_range": "8:12",
        "projection_digest": projection_digest,
        "lease_token": "lease-window-quiet",
        "origin_window_id_hash": "window-quiet",
        "activity_generation": 4,
    }

    class Runtime:
        def __init__(self) -> None:
            self.released: list[str] = []
            self.due_kwargs: dict[str, object] = {}
            self.claim_kwargs: dict[str, object] = {}

        def due_projection_work(self, **kwargs):
            self.due_kwargs = dict(kwargs)
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(self, **kwargs):
            self.claim_kwargs = dict(kwargs)
            return [projection]

        def projection_batch_lease(self, *_args, **kwargs):
            return nullcontext(kwargs["execution_guard"])

        def validate_claimed_projection(self, *_args, **_kwargs):
            return None

        def commit_processing_unit(self, **_kwargs):
            raise AssertionError("resumed_window_projection_was_committed")

        def release_projection_batch(self, **kwargs):
            self.released.extend(
                str(item["processing_unit_id"])
                for item in kwargs["projections"]
            )

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    runtime = Runtime()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )

    def persist_effect(*_args, **_kwargs):
        receipts = route.store.record_processing_effects(
            processing_unit_id="processing-unit-window-quiet",
            owner_user_id=identity.user_id,
            workspace_id=workspace.workspace_id,
            project_id="project-a",
            source_kind="conversation_window",
            source_ref_id="window-source-quiet",
            source_revision="8:12",
            source_hash=projection_digest,
            projection_digest=projection_digest,
            outbox_messages=[],
            no_op_reason="safe_no_op",
        )
        return {"receipts": receipts}

    monkeypatch.setattr(route, "_process_projection", persist_effect)
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.route.assert_llm_start_window",
        lambda _seconds: None,
    )
    origin_checks = 0

    def guard(origin_window_id_hash: str = "") -> None:
        nonlocal origin_checks
        if origin_window_id_hash == "window-quiet":
            origin_checks += 1
            if origin_checks == 2:
                raise LeaseLostError("window_operation_active")

    result = route._drain_projections(
        identity,
        workspace,
        verify_snapshot(),
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=guard,
        excluded_origin_window_id_hashes=("window-active",),
    )

    assert result["status"] == "released"
    assert runtime.released == ["processing-unit-window-quiet"]
    assert runtime.due_kwargs["excluded_origin_window_id_hashes"] == (
        "window-active",
    )
    assert runtime.claim_kwargs["excluded_origin_window_id_hashes"] == (
        "window-active",
    )
    assert route.store.completed_processing_receipts(
        processing_unit_id="processing-unit-window-quiet",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-source-quiet",
        source_revision="8:12",
        source_hash=projection_digest,
        projection_digest=projection_digest,
    ) is not None


def test_progress_window_projection_release_has_no_compatibility_fallback(
    tmp_path: Path,
) -> None:
    class Runtime:
        def __init__(self) -> None:
            self.release_calls = 0

        def release_projection_batch(self, **_kwargs):
            self.release_calls += 1
            raise OSError("projection_release_storage_failed")

    runtime = Runtime()
    route = PublicProjectWorkProgressRoute(
        LocalState(tmp_path / "local", tmp_path / "team"),
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
    )
    projection = {
        "processing_unit_id": "processing-unit-release-failure",
        "lease_token": "lease-release-failure",
        "origin_window_id_hash": "window-quiet",
        "activity_generation": 1,
    }

    with pytest.raises(
        OSError,
        match="projection_release_storage_failed",
    ):
        route._release_cancelled_projection_batch([projection])
    assert runtime.release_calls == 1


def test_progress_window_projection_persists_work_package_contribution(
    tmp_path: Path,
) -> None:
    projection_digest = sha256_text("window-progress-contribution")
    projection = {
        "processing_unit_id": "processing-unit-window-progress",
        "source_ref_id": "window-source-progress",
        "cursor_range": "12:16",
        "projection_digest": projection_digest,
        "lease_token": "lease-window-progress",
        "origin_window_id_hash": "window-quiet",
        "activity_generation": 5,
        "occurred_at": "2026-07-29T16:00:00+08:00",
        "text": "",
        "coverage": {
            "work_package_affinity_ids": ["work-package-a"],
            "catalog_proposal_candidate": False,
        },
        "projected_messages": [
            {
                "cursor": 12,
                "role": "user",
                "text": "继续完成 Verify the final route（work-package-a）。",
                "content_hash": sha256_text("window-progress-owner"),
                "timestamp": "2026-07-29T15:50:00+08:00",
                "evidence_role": "owner_statement",
            },
            {
                "cursor": 16,
                "role": "assistant",
                "text": (
                    "任务路由实现和专项测试已经完成；当前仍被服务尚未重启阻塞，"
                    "下一步是重启后进行真实窗口验收。"
                ),
                "content_hash": sha256_text("window-progress-agent"),
                "timestamp": "2026-07-29T16:00:00+08:00",
                "evidence_role": "agent_progress_report",
            },
        ],
    }

    class Runtime:
        def __init__(self) -> None:
            self.committed: list[dict[str, object]] = []
            self.due_kwargs: dict[str, object] = {}
            self.claim_kwargs: dict[str, object] = {}

        def due_projection_work(self, **kwargs):
            self.due_kwargs = dict(kwargs)
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(self, **kwargs):
            self.claim_kwargs = dict(kwargs)
            return [projection]

        def projection_batch_lease(self, *_args, **kwargs):
            return nullcontext(kwargs["execution_guard"])

        def validate_claimed_projection(self, *_args, **_kwargs):
            return None

        def commit_processing_unit(self, **kwargs):
            self.committed.append(dict(kwargs))

        def release_projection_batch(self, **_kwargs):
            raise AssertionError("quiet_window_projection_was_released")

    class LLM:
        def __init__(self) -> None:
            self.calls = 0

        def extract_work_package_contributions(self, **kwargs):
            self.calls += 1
            assistant_evidence = next(
                item
                for item in kwargs["material"]["evidence_refs"]
                if "evidence_role:agent_progress_report"
                in item["coverage"]
            )
            effect = extracted_work_effect(observed_stage="verification")
            effect.update(
                {
                    "progress_delta": (
                        "任务路由实现和专项测试已经完成。"
                    ),
                    "blocker_delta": "服务尚未重启。",
                    "next_action_delta": "重启服务并进行真实窗口验收。",
                    "evidence_ref_ids": [
                        assistant_evidence["evidence_ref"]
                    ],
                }
            )
            return [effect]

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_progress_llm_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    item = replace(
        attention(),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
    )
    base_snapshot = verify_snapshot()
    snapshot = replace(
        base_snapshot,
        participation=replace(
            base_snapshot.participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(item,),
    )
    runtime = Runtime()
    llm = LLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=runtime,  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    guard_origins: list[str] = []

    def guard(origin_window_id_hash: str = "") -> None:
        guard_origins.append(origin_window_id_hash)

    result = route._drain_projections(
        identity,
        workspace,
        snapshot,
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=guard,
        excluded_origin_window_id_hashes=("window-active",),
    )

    assert result["status"] == "ok"
    assert len(runtime.committed) == 1
    assert "window-quiet" in guard_origins
    assert runtime.due_kwargs["excluded_origin_window_id_hashes"] == (
        "window-active",
    )
    assert runtime.claim_kwargs["excluded_origin_window_id_hashes"] == (
        "window-active",
    )
    outbox = route.store.claim_due_outbox(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
    )
    assert len(outbox) == 1
    assert outbox[0]["message_kind"] == "work_package_contribution"
    contribution = outbox[0]["payload"]
    assert contribution["target_selector"]["work_package_id"] == (
        "work-package-a"
    )
    assert contribution["observed_stage"] == "verification"
    assert contribution["progress_delta"] == (
        "任务路由实现和专项测试已经完成。"
    )
    assert contribution["blocker_delta"] == "服务尚未重启。"
    assert contribution["next_action_delta"] == (
        "重启服务并进行真实窗口验收。"
    )
    assert contribution["source"] == {
        "source_kind": "conversation_window",
        "source_id": "window-source-progress",
        "source_revision": "12:16",
        "source_hash": projection_digest,
        "occurred_at": "2026-07-29T16:00:00+08:00",
        "risk_flags": ["agent_reported_progress"],
    }

    replay = route._process_projection(
        projection,
        identity=identity,
        workspace=workspace,
        snapshot=snapshot,
        reactivation_boundaries={},
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert replay["receipts"] == runtime.committed[0]["target_receipts"]
    assert llm.calls == 1


def test_progress_llm_timeout_and_route_slice_are_final_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_PROGRESS_LLM_TIMEOUT_SECONDS", "9999")
    assert progress_llm_timeout_seconds() == 110.0
    assert PublicProjectWorkProgressRoute.durable_time_slice_seconds == 240.0
    assert PublicProjectWorkProgressRoute.durable_minimum_start_seconds == 115.0
    assert ProgressLLMRunBudget().limit == 4


def test_progress_llm_accepts_exact_64_kib_and_rejects_the_next_byte_before_charge(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    analyzer_calls: list[dict[str, object]] = []
    charges: list[tuple[str, str]] = []
    monkeypatch.setenv(
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL",
        "configured-progress-model-" + "m" * 256,
    )

    def analyzer(payload: dict[str, object]) -> dict[str, object]:
        analyzer_calls.append(payload)
        return {
            "results": [
                {
                    "binding_id": str(item["binding_id"]),
                    "preview_digest": str(item["preview_digest"]),
                    "decision": "uncertain",
                    "matched_work_package_ids": ["work-package-a"],
                    "catalog_proposal_candidate": False,
                    "reason": "safe preview needs deeper analysis",
                }
                for item in payload["windows"]  # type: ignore[index]
            ]
        }

    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.assert_llm_start_window",
        lambda _seconds: None,
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.llm_provider_slot",
        lambda _seconds: nullcontext(),
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.charge_active_llm_call",
        lambda task, operation_id: charges.append((task, operation_id)),
    )
    window = {
        "binding_id": "binding-a",
        "preview_digest": "preview-a",
        "preview": {"text": ""},
    }
    candidates = history_triage_candidates()
    base_bytes = progress_history_triage_input_bytes(
        [window],
        candidates,
        False,
    )
    padding_bytes = PROGRESS_LLM_MAX_INPUT_BYTES - base_bytes
    assert padding_bytes > 0
    window["preview"]["text"] = "x" * padding_bytes
    assert (
        progress_history_triage_input_bytes([window], candidates, False)
        == PROGRESS_LLM_MAX_INPUT_BYTES
    )

    result = PublicProjectWorkProgressLLM(
        analyzer=analyzer  # type: ignore[arg-type]
    ).triage_history_windows([window], candidates, False)
    assert result[0]["decision"] == "uncertain"
    assert len(analyzer_calls) == 1
    assert len(charges) == 1

    window["preview"]["text"] += "x"
    assert (
        progress_history_triage_input_bytes([window], candidates, False)
        == PROGRESS_LLM_MAX_INPUT_BYTES + 1
    )
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match="^progress_llm_input_contract_exceeded$",
    ):
        PublicProjectWorkProgressLLM(
            analyzer=analyzer  # type: ignore[arg-type]
        ).triage_history_windows([window], candidates, False)
    assert len(analyzer_calls) == 1
    assert len(charges) == 1


@pytest.mark.parametrize("task_kind", ["triage", "catalog", "work"])
def test_all_progress_llm_tasks_apply_the_64_kib_gate_before_analyzer(
    monkeypatch: pytest.MonkeyPatch,
    task_kind: str,
) -> None:
    analyzer_calls = 0
    charges = 0

    def analyzer(_payload: dict[str, object]) -> dict[str, object]:
        nonlocal analyzer_calls
        analyzer_calls += 1
        raise AssertionError("oversized_progress_input_reached_analyzer")

    def charge(_task: str, _operation_id: str) -> None:
        nonlocal charges
        charges += 1

    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.charge_active_llm_call",
        charge,
    )
    llm = PublicProjectWorkProgressLLM(
        analyzer=analyzer  # type: ignore[arg-type]
    )
    oversized_text = "x" * PROGRESS_LLM_MAX_INPUT_BYTES
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match="^progress_llm_input_contract_exceeded$",
    ):
        if task_kind == "triage":
            llm.triage_history_windows(
                [
                    {
                        "binding_id": "binding-a",
                        "preview_digest": "preview-a",
                        "preview": {"text": oversized_text},
                    }
                ],
                history_triage_candidates(),
                False,
            )
        elif task_kind == "catalog":
                llm.extract_catalog_proposals(
                    material={
                        "operation_id": "oversized-catalog-operation",
                        "projection_digest": "projection-a",
                        "text": oversized_text,
                },
                catalog_candidates=[],
            )
        else:
                llm.extract_work_package_contributions(
                    material={
                        "operation_id": "oversized-work-operation",
                        "projection_digest": "projection-a",
                        "text": oversized_text,
                },
                attention_candidates=[],
            )
    assert analyzer_calls == 0
    assert charges == 0


def test_progress_provider_sends_the_measured_body_with_final_completion_caps(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class JsonResponse:
        def __init__(self, value: dict[str, object]):
            self.payload = json.dumps(value).encode("utf-8")
            self.offset = 0

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read1(self, size: int) -> bytes:
            chunk = self.payload[self.offset : self.offset + size]
            self.offset += len(chunk)
            return chunk

    sent_bodies: list[bytes] = []

    def urlopen(req, *, timeout):
        assert timeout > 0
        assert isinstance(req.data, bytes)
        sent_bodies.append(req.data)
        body = json.loads(req.data.decode("utf-8"))
        user_contract = json.loads(body["messages"][1]["content"])
        payload = user_contract["payload"]
        if user_contract["task"] == "triage_public_project_work_history":
            output = {
                "results": [
                    {
                        "binding_id": item["binding_id"],
                        "preview_digest": item["preview_digest"],
                        "decision": "rejected",
                        "matched_work_package_ids": [],
                        "catalog_proposal_candidate": False,
                        "reason": "safe preview is unrelated",
                    }
                    for item in payload["windows"]
                ]
            }
        else:
            output = {"effects": []}
        return JsonResponse(
            {
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(output),
                            "refusal": None,
                        },
                    }
                ]
            }
        )

    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "test-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "enabled")
    monkeypatch.setenv(
        "SHARED_CONTEXT_PLUGIN_LLM_ENDPOINT",
        "https://progress-llm.test/api",
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_PLUGIN_LLM_MODEL",
        "progress-test-model",
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.assert_llm_start_window",
        lambda _seconds: None,
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.llm_provider_slot",
        lambda _seconds: nullcontext(),
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.charge_active_llm_call",
        lambda _task, _operation_id: None,
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.request.urlopen",
        urlopen,
    )
    one_window = {
        "binding_id": "binding-one",
        "preview_digest": "preview-one",
        "preview": {"summary": "one safe preview"},
    }
    many_windows = [
        {
            "binding_id": f"binding-{index}",
            "preview_digest": f"preview-{index}",
            "preview": {"summary": f"safe preview {index}"},
        }
        for index in range(32)
    ]
    catalog_material = {
        "operation_id": "catalog-operation",
        "projection_digest": "catalog-projection",
        "text": "catalog update",
    }
    work_material = {
        "operation_id": "work-operation",
        "projection_digest": "work-projection",
        "text": "work update",
    }
    llm = PublicProjectWorkProgressLLM()
    candidates = history_triage_candidates()
    llm.triage_history_windows([one_window], candidates, False)
    llm.triage_history_windows(many_windows, candidates, False)
    llm.extract_catalog_proposals(
        material=catalog_material,
        catalog_candidates=[],
    )
    llm.extract_work_package_contributions(
        material=work_material,
        attention_candidates=[],
    )

    bodies = [json.loads(item.decode("utf-8")) for item in sent_bodies]
    assert [body["max_completion_tokens"] for body in bodies] == [
        420,
        4_000,
        PROGRESS_EFFECT_MAX_COMPLETION_TOKENS,
        PROGRESS_EFFECT_MAX_COMPLETION_TOKENS,
    ]
    assert progress_triage_completion_tokens(1) == 420
    assert progress_triage_completion_tokens(32) == 4_000
    assert len(sent_bodies[0]) == progress_history_triage_input_bytes(
        [one_window],
        candidates,
        False,
        model="progress-test-model",
    )
    assert len(sent_bodies[2]) == progress_analysis_input_bytes(
        "extract_public_project_work_catalog_proposal",
        catalog_material,
        [],
        model="progress-test-model",
    )
    assert len(sent_bodies[3]) == progress_analysis_input_bytes(
        "extract_public_project_work_package_contribution",
        work_material,
        [],
        model="progress-test-model",
    )
    for body in bodies:
        assert body["response_format"]["type"] == "json_schema"
        user_contract = json.loads(body["messages"][1]["content"])
        assert user_contract["rules"]
        assert user_contract["output_schema_enforced_by_provider"] is True


def test_oversized_progress_provider_input_is_not_sent_or_charged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    provider_calls = 0
    charges = 0

    def urlopen(*_args, **_kwargs):
        nonlocal provider_calls
        provider_calls += 1
        raise AssertionError("oversized_progress_input_reached_provider")

    def charge(_task: str, _operation_id: str) -> None:
        nonlocal charges
        charges += 1

    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_API_KEY", "test-key")
    monkeypatch.setenv("SHARED_CONTEXT_PLUGIN_LLM_ENABLED", "enabled")
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.request.urlopen",
        urlopen,
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.charge_active_llm_call",
        charge,
    )
    with pytest.raises(
        PublicProjectWorkProgressLLMError,
        match="^progress_llm_input_contract_exceeded$",
    ):
        PublicProjectWorkProgressLLM().extract_work_package_contributions(
            material={
                "operation_id": "oversized-provider-operation",
                "text": "x" * PROGRESS_LLM_MAX_INPUT_BYTES,
            },
            attention_candidates=[],
        )
    assert provider_calls == 0
    assert charges == 0


@pytest.mark.parametrize("analysis_kind", ["catalog", "work"])
def test_progress_analysis_uses_required_shard_operation_id(
    monkeypatch: pytest.MonkeyPatch,
    analysis_kind: str,
) -> None:
    payloads: list[dict[str, object]] = []

    def analyzer(payload: dict[str, object]) -> dict[str, object]:
        payloads.append(payload)
        return {"effects": []}

    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.assert_llm_start_window",
        lambda _seconds: None,
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.llm_provider_slot",
        lambda _seconds: nullcontext(),
    )
    monkeypatch.setattr(
        "shared_context.plugin.public_project_work_progress.llm.charge_active_llm_call",
        lambda _task, _operation_id: None,
    )
    material = {
        "operation_id": "material-operation",
        "projection_digest": "projection-a",
        "text": "bounded material",
    }
    llm = PublicProjectWorkProgressLLM(
        analyzer=analyzer  # type: ignore[arg-type]
    )
    if analysis_kind == "catalog":
        llm.extract_catalog_proposals(
            material=material,
            catalog_candidates=[],
        )
    else:
        llm.extract_work_package_contributions(
            material=material,
            attention_candidates=[],
        )
    assert payloads[0]["operation_id"] == "material-operation"


@pytest.mark.parametrize("analysis_kind", ["catalog", "work"])
def test_progress_analysis_rejects_missing_operation_id(
    analysis_kind: str,
) -> None:
    def analyzer(_payload: dict[str, object]) -> dict[str, object]:
        raise AssertionError("missing_operation_id_reached_analyzer")

    llm = PublicProjectWorkProgressLLM(analyzer=analyzer)
    material = {
        "projection_digest": "projection-a",
        "text": "bounded material",
    }
    with pytest.raises(ValueError, match="^progress_llm_operation_id_required$"):
        if analysis_kind == "catalog":
            llm.extract_catalog_proposals(
                material=material,
                catalog_candidates=[],
            )
        else:
            llm.extract_work_package_contributions(
                material=material,
                attention_candidates=[],
            )


def test_work_effect_stage_and_promotion_are_independent_final_effects() -> None:
    contribute_candidate = {
        "feature_id": "feature-a",
        "work_package_id": "work-package-a",
        "planned_stage_ids": ["verification"],
        "attention_modes": ["contribute"],
    }
    stage = validate_work_extractions(
        {"effects": [extracted_work_effect(observed_stage="verification")]},
        [contribute_candidate],
    )
    assert stage[0]["observed_stage"] == "verification"

    promotion = validate_work_extractions(
        {
            "effects": [
                extracted_work_effect(
                    promotion_kind="new_work_package_candidate",
                    promotion_title="Split the independent delivery",
                    promotion_goal_and_boundary=(
                        "Deliver and verify the independent package."
                    ),
                )
            ]
        },
        [contribute_candidate],
    )
    assert promotion[0]["promotion_kind"] == "new_work_package_candidate"

    verify_candidate = {
        **contribute_candidate,
        "attention_modes": ["verify"],
    }
    for invalid in (
        extracted_work_effect(observed_stage="verification"),
        extracted_work_effect(
            promotion_kind="new_work_package_candidate",
            promotion_title="Unauthorized split",
            promotion_goal_and_boundary="Must not be proposed by verify-only.",
        ),
    ):
        with pytest.raises(
            PublicProjectWorkProgressLLMError,
            match="progress_verify_only_effect_invalid",
        ):
            validate_work_extractions({"effects": [invalid]}, [verify_candidate])


def test_route_emits_stage_contribution_but_promotion_only_proposal(
    tmp_path: Path,
) -> None:
    class FixedLLM:
        def __init__(self, effect: dict[str, object]) -> None:
            self.effect = effect

        def extract_work_package_contributions(self, **_kwargs):
            return [dict(self.effect)]

    evidence_ref_id = "conversation-message-evidence_owner"
    stage_effect = extracted_work_effect(observed_stage="verification")
    stage_effect["evidence_ref_ids"] = [evidence_ref_id]
    llm = FixedLLM(stage_effect)
    state = LocalState(tmp_path / "local", tmp_path / "team")
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    item = replace(
        attention(),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
    )
    snapshot = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(item,),
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(tmp_path / "workspace"),
        display_name="Workspace A",
    )
    material = {
        "text": "work-package-a",
        "projected_messages": [],
        "occurred_at": "2026-07-27T10:00:00+00:00",
        "evidence_refs": [
            {
                "evidence_ref": evidence_ref_id,
                "evidence_kind": "conversation_message",
                "digest": sha256_text("work-package-a"),
                "observed_at": "2026-07-27T10:00:00+00:00",
                "coverage": [
                    "evidence_role:owner_statement",
                    "speaker_role:user",
                ],
            }
        ],
    }
    stage_digest = sha256_text("stage-projection")

    stage_result = route._extract_work_effects(
        processing_unit_id="stage-unit",
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="1:2",
        source_hash=sha256_text("stage-source"),
        projection_digest=stage_digest,
        material={**material, "projection_digest": stage_digest},
        identity=identity,
        workspace=workspace,
        snapshot=snapshot,
        candidates=[item],
        persist=False,
        llm_run_budget=ProgressLLMRunBudget(),
    )
    assert [
        entry["message_kind"] for entry in stage_result["outbox_messages"]
    ] == ["work_package_contribution"]
    assert stage_result["outbox_messages"][0]["payload"]["observed_stage"] == (
        "verification"
    )

    llm.effect = extracted_work_effect(
        promotion_kind="new_work_package_candidate",
        promotion_title="Split the independent delivery",
        promotion_goal_and_boundary="Deliver and verify it independently.",
    )
    llm.effect["evidence_ref_ids"] = [evidence_ref_id]
    promotion_digest = sha256_text("promotion-projection")
    promotion_result = route._extract_work_effects(
        processing_unit_id="promotion-unit",
        source_kind="conversation_window",
        source_ref_id="window-a",
        source_revision="2:3",
        source_hash=sha256_text("promotion-source"),
        projection_digest=promotion_digest,
        material={**material, "projection_digest": promotion_digest},
        identity=identity,
        workspace=workspace,
        snapshot=snapshot,
        candidates=[item],
        persist=False,
        llm_run_budget=ProgressLLMRunBudget(),
    )
    assert [
        entry["message_kind"]
        for entry in promotion_result["outbox_messages"]
    ] == ["catalog_proposal"]


def test_new_bound_document_matching_catalog_hash_is_still_governed(
    tmp_path: Path,
) -> None:
    class RecordingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def extract_work_package_contributions(self, **_kwargs):
            self.calls += 1
            return []

    state = LocalState(tmp_path / "local", tmp_path / "team")
    llm = RecordingLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    workspace_root = tmp_path / "workspace"
    document = workspace_root / "plans" / "adapter.md"
    document.parent.mkdir(parents=True)
    document_text = "catalog binding content"
    document.write_text(document_text, encoding="utf-8")
    item = replace(
        indexed_attention(1),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text(document_text),
                document_role="implementation_plan",
            ),
        ),
    )
    snapshot = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(item,),
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(workspace_root),
        display_name="Workspace A",
    )

    result = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot,
        observed_at="2026-07-27T10:00:00+00:00",
        reactivation_boundaries={},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert result["status"] == "processed"
    assert llm.calls == 1
    assert route.store.document_binding_processed(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=item.work_package_id,
        relative_path="plans/adapter.md",
    ) is True


def test_reactivated_document_revision_is_baselined_before_new_changes(
    tmp_path: Path,
) -> None:
    class RecordingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def extract_work_package_contributions(self, **_kwargs):
            self.calls += 1
            return []

    state = LocalState(tmp_path / "local", tmp_path / "team")
    llm = RecordingLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    workspace_root = tmp_path / "workspace"
    document = workspace_root / "plans" / "adapter.md"
    document.parent.mkdir(parents=True)
    document.write_text("changed while inactive", encoding="utf-8")
    before = datetime(2026, 7, 27, 8, 0, tzinfo=timezone.utc).timestamp()
    os.utime(document, (before, before))
    item = replace(
        indexed_attention(1),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text("catalog baseline"),
                document_role="implementation_plan",
            ),
        ),
    )
    snapshot = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(item,),
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(workspace_root),
        display_name="Workspace A",
    )
    boundary = "2026-07-27T09:00:00+00:00"
    first = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot,
        observed_at="2026-07-27T10:00:00+00:00",
        reactivation_boundaries={item.work_package_id: boundary},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert first["status"] == "baselined"
    assert llm.calls == 0

    document.write_text("changed after reactivation", encoding="utf-8")
    after = datetime(2026, 7, 27, 10, 0, tzinfo=timezone.utc).timestamp()
    os.utime(document, (after, after))
    second = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot,
        observed_at="2026-07-27T10:00:00+00:00",
        reactivation_boundaries={item.work_package_id: boundary},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert second["status"] == "processed"
    assert llm.calls == 1

    route.store.require_document_reauthorization_baseline(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        bindings=[(item.work_package_id, "plans/adapter.md")],
    )
    document.write_text("changed while index disabled", encoding="utf-8")
    disabled_change = datetime(
        2026, 7, 27, 11, 0, tzinfo=timezone.utc
    ).timestamp()
    os.utime(document, (disabled_change, disabled_change))
    third = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot,
        observed_at="2026-07-27T11:00:00+00:00",
        reactivation_boundaries={},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert third["status"] == "baselined"
    assert llm.calls == 1

    document.write_text("changed after index re-enabled", encoding="utf-8")
    enabled_change = datetime(
        2026, 7, 27, 12, 0, tzinfo=timezone.utc
    ).timestamp()
    os.utime(document, (enabled_change, enabled_change))
    fourth = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot,
        observed_at="2026-07-27T12:00:00+00:00",
        reactivation_boundaries={},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert fourth["status"] == "processed"
    assert llm.calls == 2


def test_bound_document_processing_identity_is_project_scoped(
    tmp_path: Path,
) -> None:
    class RecordingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def extract_work_package_contributions(self, **_kwargs):
            self.calls += 1
            return []

    state = LocalState(tmp_path / "local", tmp_path / "team")
    llm = RecordingLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=object(),  # type: ignore[arg-type]
        background_port=object(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    workspace_root = tmp_path / "workspace"
    document = workspace_root / "plans" / "adapter.md"
    document.parent.mkdir(parents=True)
    document.write_text("same document revision", encoding="utf-8")
    item_a = replace(
        attention(),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text("same document revision"),
                document_role="implementation_plan",
            ),
        ),
    )
    snapshot_a = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(item_a,),
    )
    project_b = replace(
        authority(),
        project_id="project-b",
        governed_scope_ref="project:project-b",
    )
    item_b = replace(
        item_a,
        target_selector={
            **item_a.target_selector,
            "project_id": "project-b",
            "governed_scope_ref": "project:project-b",
        },
    )
    snapshot_b = replace(
        snapshot_a,
        project=project_b,
        participation=replace(
            snapshot_a.participation,
            project_id="project-b",
        ),
        attention_items=(item_b,),
    )
    identity = Identity("gz1001", "device-a", team_id="team-a")
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path=str(workspace_root),
        display_name="Workspace A",
    )

    first = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot_a,
        observed_at="2026-07-27T10:00:00+00:00",
        reactivation_boundaries={},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    second = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot_b,
        observed_at="2026-07-27T10:00:00+00:00",
        reactivation_boundaries={},
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )

    assert first["status"] == "processed"
    assert second["status"] == "processed"
    assert llm.calls == 2
    with route.store.transaction() as db:
        rows = db.execute(
            "SELECT project_id, source_ref_id, projection_digest "
            "FROM processing_units ORDER BY project_id"
        ).fetchall()
    assert [str(row["project_id"]) for row in rows] == [
        "project-a",
        "project-b",
    ]
    assert len({str(row["source_ref_id"]) for row in rows}) == 2
    assert len({str(row["projection_digest"]) for row in rows}) == 2


def test_authority_unavailable_only_defers_due_work_and_preserves_document_delta(
    tmp_path: Path,
) -> None:
    class FailingAuthorityPort:
        def fetch_background_snapshot(self, **_kwargs):
            raise ConnectionError("authority unavailable")

    class AdoptionMustRemainUntouched:
        def __getattr__(self, name: str):
            raise AssertionError(f"transient_authority_touched_adoption:{name}")

    class RecordingLLM:
        def __init__(self) -> None:
            self.calls = 0

        def extract_work_package_contributions(self, **_kwargs):
            self.calls += 1
            return []

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    document = workspace_root / "plans" / "adapter.md"
    document.parent.mkdir(parents=True)
    document.write_text("before authority gap", encoding="utf-8")
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    llm = RecordingLLM()
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=AdoptionMustRemainUntouched(),  # type: ignore[arg-type]
        background_port=FailingAuthorityPort(),  # type: ignore[arg-type]
        llm=llm,  # type: ignore[arg-type]
    )
    item = replace(
        attention(),
        attention_modes=("contribute",),
        participant_roles=("contributor",),
        bound_document_refs=(
            BoundDocumentRef(
                relative_path="plans/adapter.md",
                document_revision="catalog-revision-1",
                content_hash=sha256_text("catalog baseline"),
                document_role="implementation_plan",
            ),
        ),
    )
    snapshot = replace(
        verify_snapshot(),
        participation=replace(
            verify_snapshot().participation,
            allowed_attention_modes=("contribute",),
        ),
        attention_items=(item,),
    )
    route.store.apply_snapshot(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        snapshot=snapshot,
        active_work_package_ids=[item.work_package_id],
    )
    before_hash = sha256_text("before authority gap")
    observation = route.store.record_document_observation(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=item.work_package_id,
        relative_path="plans/adapter.md",
        content_hash=before_hash,
    )
    route.store.mark_document_processed(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=item.work_package_id,
        relative_path="plans/adapter.md",
        revision=int(observation["observed_revision"]),
        content_hash=before_hash,
        expected_last_processed_revision=int(
            observation["expected_last_processed_revision"]
        ),
        expected_last_processed_hash=str(
            observation["expected_last_processed_hash"]
        ),
        expected_authorization_baseline_required=bool(
            observation["expected_authorization_baseline_required"]
        ),
    )
    assert route.store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=item.work_package_id,
        relative_path="plans/adapter.md",
    ) is False
    route.store.register_event_job(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-27T08:00:00+00:00",
        safe_payload={},
    )
    route.store.record_processing_effects(
        processing_unit_id="effect-before-authority-gap",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        project_id="project-a",
        source_kind="conversation_window",
        source_ref_id="window-before-authority-gap",
        source_revision="1:2",
        source_hash=sha256_text("source-before-authority-gap"),
        projection_digest=sha256_text("projection-before-authority-gap"),
        outbox_messages=[
            {
                "message_kind": "work_package_contribution",
                "payload": {
                    "observation_id": "observation-before-authority-gap",
                    "payload_hash": sha256_text(
                        "observation-before-authority-gap"
                    ),
                    "target_selector": target_selector(),
                    "contributor_role": "contributor",
                    "source": {
                        "occurred_at": "2026-07-27T08:00:00+00:00"
                    },
                },
                "authority_acl_version": 1,
                "authority_lifecycle_epoch": 1,
                "authority_catalog_revision": 1,
                "authority_grant_revision": 1,
            }
        ],
    )

    unavailable = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )
    assert unavailable["status"] == "retryable"
    retry_at = int(
        unavailable["deferred_due_work"]["retry_after_epoch"]
    )
    assert unavailable["deferred_due_work"] == {
        "route_jobs": 1,
        "outbox": 1,
        "retry_after_epoch": retry_at,
    }
    assert unavailable["due"] == {
        "route_jobs": {"count": 0, "next_due_at_epoch": retry_at},
        "outbox": {"count": 0, "next_due_at_epoch": retry_at},
    }
    assert unavailable["runnable_backlog"] is False
    assert route.store.document_authorization_baseline_required(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_id=item.work_package_id,
        relative_path="plans/adapter.md",
    ) is False
    with route.store.transaction() as db:
        attention_count = int(
            db.execute("SELECT COUNT(*) FROM attention_items").fetchone()[0]
        )
        tombstone_count = int(
            db.execute("SELECT COUNT(*) FROM local_tombstones").fetchone()[0]
        )
        job_status = str(
            db.execute("SELECT status FROM route_jobs").fetchone()[0]
        )
        outbox_status = str(
            db.execute("SELECT status FROM progress_outbox").fetchone()[0]
        )
    assert attention_count == 1
    assert tombstone_count == 0
    assert job_status == "retryable"
    assert outbox_status == "retryable"

    document.write_text("changed during authority gap", encoding="utf-8")
    boundaries = route.store.reactivation_boundaries(
        project_id="project-a",
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        work_package_ids=[item.work_package_id],
    )
    assert boundaries == {}

    recovered = route._process_bound_document(
        "plans/adapter.md",
        identity=identity,
        workspace=workspace,
        policies=state.get_policies(),
        snapshot=snapshot,
        observed_at="2026-07-28T10:00:00+00:00",
        reactivation_boundaries=boundaries,
        document_change_event=False,
        llm_run_budget=ProgressLLMRunBudget(),
        execution_guard=lambda: None,
    )
    assert recovered["status"] == "processed"
    assert recovered["baselined_work_packages"] == 0
    assert llm.calls == 1


@pytest.mark.parametrize(
    (
        "schedule_offset_seconds",
        "expected_status",
        "expected_runnable",
        "expected_pending",
    ),
    [
        (3600, "idle", False, 1),
        (-1, "due", True, 1),
        (None, "idle", False, 0),
    ],
)
def test_history_discovery_uses_durable_schedule_instead_of_spinning(
    tmp_path: Path,
    schedule_offset_seconds: int | None,
    expected_status: str,
    expected_runnable: bool,
    expected_pending: int,
) -> None:
    now_epoch = int(datetime.now(timezone.utc).timestamp())
    next_discovery_epoch = (
        0
        if schedule_offset_seconds is None
        else now_epoch + schedule_offset_seconds
    )

    class BackgroundPort:
        def fetch_background_snapshot(self, **_kwargs):
            return verify_snapshot()

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_background_call:{name}")

    class ConversationRuntime:
        def adoption_reactivation_state(self, **_kwargs):
            return {
                "status": "first_adoption",
                "boundary_at": "",
                "ever_adopted": False,
            }

        def ensure_adoption(self, **_kwargs):
            return {"status": "created"}

        def reconcile(self, **_kwargs):
            return {
                "status": "ok",
                "history_discovery_ran": True,
                "history_discovery_exhausted": next_discovery_epoch == 0,
                "next_history_discovery_at_epoch": next_discovery_epoch,
            }

        def due_projection_work(self, **_kwargs):
            return {
                "status": "idle",
                "due_count": 0,
                "pending_count": 0,
                "next_due_at_epoch": 0,
            }

        def due_history_triage_work(self, **_kwargs):
            return {
                "status": "idle",
                "due_count": 0,
                "pending_count": 0,
                "next_due_at_epoch": 0,
            }

        def is_route_backlog_caught_up(self, **_kwargs):
            return False

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_conversation_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=ConversationRuntime(),  # type: ignore[arg-type]
        background_port=BackgroundPort(),  # type: ignore[arg-type]
    )
    route.store.register_event_job(
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        event_action="service_reconcile",
        event_source="test",
        event_created_at="2026-07-29T14:00:00+08:00",
        safe_payload={},
    )

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert result["remaining_due"]["history_discovery"] == {
        "status": expected_status,
        "due_count": int(expected_runnable),
        "pending_count": expected_pending,
        "next_due_at_epoch": next_discovery_epoch,
    }
    assert result["runnable_backlog"] is expected_runnable


def test_new_history_projection_is_processed_and_submitted_in_same_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class BackgroundPort:
        def fetch_background_snapshot(self, **_kwargs):
            return verify_snapshot()

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_background_call:{name}")

    class ConversationRuntime:
        def adoption_reactivation_state(self, **_kwargs):
            return {
                "status": "first_adoption",
                "boundary_at": "",
                "ever_adopted": False,
            }

        def ensure_adoption(self, **_kwargs):
            return {"status": "created"}

        def due_projection_work(self, **_kwargs):
            return {
                "status": "idle",
                "due_count": 0,
                "pending_count": 0,
                "next_due_at_epoch": 0,
            }

        def due_history_triage_work(self, **_kwargs):
            return {
                "status": "idle",
                "due_count": 0,
                "pending_count": 0,
                "next_due_at_epoch": 0,
            }

        def is_route_backlog_caught_up(self, **_kwargs):
            return False

        def __getattr__(self, name: str):
            raise AssertionError(f"unexpected_conversation_call:{name}")

    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(
        workspace_root,
        workspace_id="workspace-a",
    )
    route = PublicProjectWorkProgressRoute(
        state,
        conversation_runtime=ConversationRuntime(),  # type: ignore[arg-type]
        background_port=BackgroundPort(),  # type: ignore[arg-type]
    )
    projection_calls: list[str] = []
    outbox_calls: list[str] = []

    def drain_projections(*_args, **_kwargs):
        projection_calls.append("projection")
        if len(projection_calls) == 1:
            return {
                "status": "idle",
                "processed": [],
                "deferred": [],
                "continued": [],
                "due": {"status": "idle", "due_count": 0},
            }
        return {
            "status": "ok",
            "processed": [{"processing_unit_id": "history-projection-a"}],
            "deferred": [],
            "continued": [],
            "due": {"status": "due", "due_count": 1},
        }

    monkeypatch.setattr(route, "_drain_projections", drain_projections)
    monkeypatch.setattr(
        route,
        "_drain_history_triage",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "processed": [{"binding_id": "history-binding-a"}],
            "continued": [],
            "deferred": [],
            "due": {"status": "due", "due_count": 1},
        },
    )

    def drain_outbox(*_args, **_kwargs):
        assert len(projection_calls) == 2
        outbox_calls.append("outbox")
        return {
            "claimed": 1,
            "terminal": [{"outbox_id": "outbox-a"}],
            "awaiting_receipt": [],
            "suspended": [],
            "retryable": [],
        }

    monkeypatch.setattr(route, "_drain_outbox", drain_outbox)

    result = route.drain_due_work(
        identity,
        workspace,
        state.get_policies(),
    )

    assert projection_calls == ["projection", "projection"]
    assert outbox_calls == ["outbox"]
    assert result["projections"]["status"] == "ok"
    assert result["projections"]["processed"] == [
        {"processing_unit_id": "history-projection-a"}
    ]
    assert result["outbox"]["claimed"] == 1
