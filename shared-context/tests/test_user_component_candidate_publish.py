from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedProposalEngine,
)
from shared_context.central.user_knowledge import (
    UserKnowledgeGeneratedStrategy,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.models import LocalPolicies
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.generated_assets import (
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    LocalGeneratedAssetRepository,
    proposal_wire_payload,
)
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation.adapters import (
    UserArtifactRegistryAdapter,
    UserGeneratedAssetAdapter,
)
from shared_context.plugin.user_distillation.engine import (
    UserDistillationRouteEngine,
    build_proposal,
    canonical_safe_method_component_refs,
    safe_card_metadata,
)
from shared_context.plugin.user_distillation.models import (
    EvidenceClaim,
    KnowledgeCardDraft,
    ScopeApplication,
)
from shared_context.plugin.user_distillation.receipt_projection import (
    UserArtifactBindingReconciler,
)
from shared_context.plugin.user_distillation.storage import (
    UserDistillationStore,
)


def test_user_route_publishes_only_a_component_selected_by_a_method_card(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    root = tmp_path / "workspace"
    root.mkdir()
    component = root / "learning-workflow.md"
    component.write_text("# 学习工作流\n\n先调研，再验证。", encoding="utf-8")
    workspace = state.enable_workspace(root)
    state.save_policies(
        LocalPolicies(
            route_enabled=True,
            distill_enabled=True,
            artifact_index_enabled=True,
            upload_enabled=True,
            team_broker_enabled=True,
        )
    )
    registry = LocalArtifactRegistry(state.paths.root)
    adapter = UserArtifactRegistryAdapter(
        registry,
        state,
        GovernedScopeDirectory(state.paths),
    )
    candidates = adapter.observe_referenced_components(
        identity,
        workspace,
        "opaque-history-source",
        [{"relative_path": "learning-workflow.md"}],
    )
    assert len(candidates) == 1
    assert registry.list_commands() == []

    principal = AuthenticatedPrincipal.from_identity(identity)
    resolved = adapter.resolve_component_candidate(
        principal=principal,
        candidate_ref=candidates[0]["artifact_candidate_ref"],
        operation="reference",
    )
    assert resolved is not None
    before_missing = registry.get_record(resolved["local_artifact_id"])
    assert before_missing is not None
    with pytest.raises(
        ValueError,
        match="method_component_claim_fields_invalid",
    ):
        adapter.attach_route_claim(
            principal=principal,
            local_artifact_id=resolved["local_artifact_id"],
            route_scope="user_distillation",
            claim={
                "claim_type": "method_component_ref",
                "component_ref_id": "component-learning-workflow",
            },
            expected_record_revision=resolved["record_revision"],
            processing_unit_id="processing-missing-strategy",
        )
    after_missing = registry.get_record(resolved["local_artifact_id"])
    assert after_missing is not None
    assert after_missing["record_revision"] == before_missing["record_revision"]
    assert registry.list_commands() == []
    attached = adapter.attach_route_claim(
        principal=principal,
        local_artifact_id=resolved["local_artifact_id"],
        route_scope="user_distillation",
        claim={
            "claim_type": "method_component_ref",
            "component_ref_id": "component-learning-workflow",
            "content_strategy": "owner_read_through",
        },
        expected_record_revision=resolved["record_revision"],
        processing_unit_id="processing-method-card",
    )

    assert attached["artifact_command_status"] == "queued"
    commands = registry.list_commands()
    assert len(commands) == 1
    assert commands[0]["operation"] == "publish_manifest"
    record = registry.get_record(resolved["local_artifact_id"])
    assert record is not None
    assert record["route_claims"]["user_distillation"]["claim_type"] == (
        "method_component_ref"
    )
    assert record["route_claims"]["user_distillation"]["metadata"] == {
        "content_strategy": "owner_read_through"
    }


def _completed_component_receipt(command: dict) -> dict:
    payload = command["payload"]
    return {
        "command_id": command["command_id"],
        "command_payload_hash": command["command_payload_hash"],
        "terminal_status": "completed",
        "action": "create",
        "canonical_resource_id": "cart_learning_workflow",
        "canonical_view_id": "cview_user_learning_workflow",
        "accepted_canonical_view_revision": 7,
        "artifact_view_id": payload["artifact_view_id"],
        "accepted_artifact_view_revision": payload[
            "artifact_view_revision"
        ],
        "route_scope": payload["route_scope"],
        "view_scope_ref": payload["view_scope_ref"],
        "accepted_canonical_record_revision": 5,
        "accepted_full_content_digest": payload["full_content_digest"],
        "local_artifact_id": payload["local_artifact_id"],
        "local_binding_id": payload["local_binding_id"],
        "accepted_local_record_revision": payload[
            "local_record_revision"
        ],
        "source_binding_id": "source-binding-learning-workflow",
        "binding_revision": 3,
        "read_grant_id": "agrant-learning-workflow",
        "read_grant_revision": 1,
        "read_grant_scope_ref": payload["view_scope_ref"],
        "binding_action": "created",
        "change_cursor": 5,
        "completed_at": "2026-07-15T00:00:00Z",
    }


def test_component_terminal_binding_automatically_revises_card_and_queues_exact_proposal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    root = tmp_path / "workspace"
    root.mkdir()
    component_path = root / "learning-workflow.md"
    component_path.write_text(
        "# 学习工作流\n\n先调研，再验证。",
        encoding="utf-8",
    )
    workspace = state.enable_workspace(root)
    state.save_policies(
        LocalPolicies(
            route_enabled=True,
            distill_enabled=True,
            artifact_index_enabled=True,
            upload_enabled=True,
            team_broker_enabled=True,
            owner_read_through_enabled=True,
        )
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    directory = GovernedScopeDirectory(state.paths)
    registry = LocalArtifactRegistry(state.paths.root)
    artifacts = UserArtifactRegistryAdapter(
        registry,
        state,
        directory,
    )
    candidates = artifacts.observe_referenced_components(
        identity,
        workspace,
        "opaque-history-source",
        [{"relative_path": "learning-workflow.md"}],
    )
    repository = LocalGeneratedAssetRepository(
        state.paths,
        store=state.store,
    )
    outbox = GeneratedProposalOutbox(
        state.paths,
        "user_distillation",
        store=state.store,
        repository=repository,
    )
    store = UserDistillationStore(state.paths)
    hmac_key_id, source_hmac_digest = store.source_hmac_digest(
        owner_user_id=identity.user_id,
        source_ref_id="opaque-source-component-auto-bind",
        source_generation=1,
        cursor_range="1:1",
        projection_digest=sha256_text("component-auto-bind-source"),
    )
    component_scope = directory.resolve_owner_private_scope(principal)
    owner_scope = directory.resolve_owner_team_handbook_scope(principal)
    scope = ScopeApplication(
        scope_ref=owner_scope.scope_ref,
        scope_role="primary",
        transfer_basis="route_team_publication",
        expected_acl_version=owner_scope.acl_version,
        observed_scope_lifecycle_epoch=owner_scope.lifecycle_epoch,
        safety_generalization_hash=sha256_text(
            f"route3-team:{principal.team_id}:{principal.user_id}"
        ),
    )
    claim = EvidenceClaim(
        claim_id="claim-component-auto-bind",
        owner_user_id=identity.user_id,
        candidate_anchor="subject-hmac:component-auto-bind",
        card_type="user_method_playbook",
        safe_summary="Owner 的技术学习方法包含一个独立计划组件。",
        evidence_mode="owner_authored_material",
        claim_basis="observed_pattern",
        cluster_id="subject-hmac:cluster-component-auto-bind",
        episode_id="subject-hmac:episode-component-auto-bind",
        episode_boundary_ref="safe-boundary-component-auto-bind",
        episode_slice_ref="safe-slice-component-auto-bind",
        source_ref_id="opaque-source-component-auto-bind",
        source_generation=1,
        source_range_class="message_cursor_range",
        source_hmac_digest=source_hmac_digest,
        hmac_key_id=hmac_key_id,
        projection_version="user-work-anchor.v3",
        occurred_at="2026-07-15T00:00:00Z",
        scope_applications=[scope],
    )
    store.append_evidence(claim)
    card = KnowledgeCardDraft(
        local_resource_id="local-method-auto-bind",
        owner_user_id=identity.user_id,
        resource_type="user_method_playbook",
        title="技术学习方法",
        summary="先调研，再制定计划并验证。",
        work_domain="technology",
        candidate_anchor="technical-learning-method",
        candidate_identity="sense-technical-learning-method",
            content_body=(
                "# 技术学习方法\n\n先调研，再制定计划并验证。\n\n"
                "## 步骤\n\n1. 调研。\n2. 制定计划。\n\n"
                "## 质量门\n\n- 关键问题已经验证。\n\n"
                "## 停止条件\n\n- 学习计划覆盖关键问题且验证结果可复查。\n\n"
                "## 个人归属\n\n- Owner 会先固化学习计划再进入验证。\n\n"
                "## 方法组件\n\n- 等待组件绑定。\n"
            ),
        scope_applications=[scope],
        evidence_refs=[claim.claim_id],
        future_use_questions=["怎样按这套方法学习一项新技术？"],
        question_types=["apply_method"],
        person_specific_delta=(
            "该方法要求先把调研结论固化为可检查的学习计划，再进入验证，"
            "而不是直接按通用教程顺序学习。"
        ),
        method_components=[
            {
                "component_ref_id": "component-learning-plan",
                "artifact_candidate_ref": candidates[0][
                    "artifact_candidate_ref"
                ],
                "step_key": "plan",
                "component_slot_key": "learning-plan",
                "component_role": "learning_plan_template",
                "component_kind": "template",
                "requiredness": "replaceable",
                "purpose": "制定学习计划",
                "input_contract": "调研结论",
                "output_contract": "学习计划",
                "quality_contract": "覆盖关键问题",
                "substitution_contract": "使用等价模板",
                "content_strategy": "local_only",
                "resolution_state": "candidate",
            }
        ],
    )
    engine = UserDistillationRouteEngine(
        state,
        conversation_runtime=object(),
        generated_assets=object(),
        scope_directory=directory,
        artifact_registry=artifacts,
    )
    engine._resolve_method_components(
        card,
        principal,
        "processing-component-auto-bind",
    )
    generated = UserGeneratedAssetAdapter(repository, outbox)
    local = generated.append_local_revision(
        route_scope="user_distillation",
        local_resource_id=card.local_resource_id,
        resource_type=card.resource_type,
        owner_user_id=card.owner_user_id,
        content=card.content_body,
        content_hash=card.content_hash,
        metadata=safe_card_metadata(card),
        based_on={
            "canonical_resource_id": "",
            "canonical_revision": 0,
            "canonical_content_hash": "",
        },
        processing_unit_id="processing-component-auto-bind",
    )
    store.record_card_control(
        card,
        int(local["local_revision"]),
        str(local["local_content_hash"]),
    )
    central_repository = CentralGeneratedAssetRepository(
        state.paths,
        scope_directory=directory,
    )
    def analyze_component_binding(
        payload: dict,
        _max_completion_tokens: int,
    ) -> dict:
        manifest = dict(payload["proposal"]["manifest"])
        return {
            "decision": (
                "evolve" if payload.get("current") else "new"
            ),
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": str(
                dict(payload.get("current") or {}).get(
                    "canonical_resource_id", ""
                )
            ),
            "canonical_content": str(
                dict(payload["proposal"])["proposed_content_body"]
            ),
            "canonical_projection": {
                "title": manifest["title"],
                "summary": manifest["summary"],
                "person_specific_delta": manifest[
                    "person_specific_delta"
                ],
                "domain_tags": manifest["domain_tags"],
                "transferable_application_contexts": manifest[
                    "transferable_application_contexts"
                ],
                "origin_examples": manifest["origin_examples"],
                "problem_types": manifest["problem_types"],
                "question_types": manifest["question_types"],
                "future_use_questions": manifest[
                    "future_use_questions"
                ],
            },
            "reason": "deterministic_component_binding_test",
        }

    strategy = UserKnowledgeGeneratedStrategy(
        central_repository,
        scope_directory=directory,
        analyzer=analyze_component_binding,
    )
    central_engine = GeneratedProposalEngine(
        central_repository,
        {"user_distillation": strategy},
    )

    def process_central(value: dict) -> dict:
        assert central_engine.submit(principal, value)["status"] == (
            "proposal_submitted"
        )
        claimed = central_engine.claim(
            "user_distillation",
            "component-binding-worker",
            limit=1,
        )
        selected = next(
            item
            for item in claimed
            if item["proposal"]["proposal_id"]
            == value["proposal_id"]
        )
        return central_engine.process(
            principal,
            value["proposal_id"],
            route_scope="user_distillation",
            lease_token=selected["status"]["lease_token"],
        )

    initial_proposal = build_proposal(
        card,
        int(local["local_revision"]),
        "processing-component-auto-bind",
        principal.endpoint_id,
        [claim],
    )
    initial_receipt = process_central(initial_proposal)
    card_receipt = GeneratedProposalReceipt(
        **{
            key: initial_receipt[key]
            for key in (
                "proposal_id",
                "proposal_payload_hash",
                "route_scope",
                "outcome",
                "engine_action",
                "route_decision_code",
                "binding_action",
                "owner_user_id",
                "origin_endpoint_id",
                "local_resource_id",
                "local_revision",
                "local_content_hash",
                "canonical_resource_id",
                "accepted_canonical_revision",
                "accepted_canonical_content_hash",
                "input_base_revision",
                "input_base_content_hash",
                "actual_committed_parent",
                "reason",
                "receipt_cursor",
                "completed_at",
            )
        }
    )
    canonical_card_id = card_receipt.canonical_resource_id
    repository.apply_receipt_binding(card.local_resource_id, card_receipt)
    store.record_card_control(
        card,
        int(local["local_revision"]),
        str(local["local_content_hash"]),
        canonical_resource_id=canonical_card_id,
        accepted_canonical_revision=1,
        accepted_canonical_content_hash=card.content_hash,
        binding_status="bound",
    )
    artifact_command = registry.list_commands()[0]
    registry.apply_terminal_receipt(
        _completed_component_receipt(artifact_command)
    )
    reconciler = UserArtifactBindingReconciler(
        store=store,
        repository=repository,
        proposal_outbox=outbox,
        artifacts=artifacts,
        scope_directory=directory,
    )
    local_asset = repository.get_asset(
        "user_distillation",
        card.local_resource_id,
    )
    assert local_asset is not None
    exact_manifest = dict(local_asset.manifest)
    stale_manifest = dict(exact_manifest)
    stale_manifest["method_components"] = [
        dict(item)
        for item in exact_manifest["method_components"]
    ]
    stale_manifest["method_components"][0][
        "expected_full_content_digest"
    ] = sha256_text("stale-component-body")
    repository.update_manifest(
        "user_distillation",
        card.local_resource_id,
        stale_manifest,
        expected_control_revision=local_asset.control_revision,
    )
    stale = reconciler(principal)
    assert stale["changed"] == 0
    assert stale["items"][0]["status"] == "review_required"
    assert len(
        repository.list_local_revisions(
            "user_distillation",
            card.local_resource_id,
        )
    ) == 1
    assert outbox.list_pending() == []
    stale_asset = repository.get_asset(
        "user_distillation",
        card.local_resource_id,
    )
    assert stale_asset is not None
    repository.update_manifest(
        "user_distillation",
        card.local_resource_id,
        exact_manifest,
        expected_control_revision=stale_asset.control_revision,
    )
    original_update_manifest = repository.update_manifest
    failed_once = False

    def fail_first_manifest_mirror(*args, **kwargs):
        nonlocal failed_once
        if not failed_once:
            failed_once = True
            raise OSError("injected_component_manifest_mirror_crash")
        return original_update_manifest(*args, **kwargs)

    monkeypatch.setattr(
        repository,
        "update_manifest",
        fail_first_manifest_mirror,
    )
    with pytest.raises(
        OSError,
        match="injected_component_manifest_mirror_crash",
    ):
        reconciler(principal)
    assert len(
        repository.list_local_revisions(
            "user_distillation",
            card.local_resource_id,
        )
    ) == 2
    assert len(outbox.list_pending()) == 1
    monkeypatch.setattr(
        repository,
        "update_manifest",
        original_update_manifest,
    )

    first = reconciler(principal)

    assert first["changed"] == 1
    revisions = repository.list_local_revisions(
        "user_distillation",
        card.local_resource_id,
    )
    assert len(revisions) == 2
    assert "已绑定" in revisions[-1].content
    pending = outbox.list_pending()
    assert len(pending) == 1
    component_contract = pending[0].route_payload[
        "method_component_refs"
    ][0]
    assert component_contract["component_target"] == {
        "kind": "canonical_artifact_view",
        "canonical_artifact_resource_id": "cart_learning_workflow",
        "canonical_artifact_view_id": "cview_user_learning_workflow",
        "route_scope": "user_distillation",
        "governed_scope_ref": component_scope.scope_ref,
        "canonical_view_revision": 7,
    }
    assert component_contract[
        "expected_canonical_artifact_record_revision"
    ] == 5
    assert component_contract["content_strategy"] == "owner_read_through"
    assert pending[0].base_canonical_revision == 1
    assert pending[0].base_canonical_content_hash == card.content_hash
    upgraded_receipt = process_central(
        proposal_wire_payload(pending[0])
    )
    assert upgraded_receipt["canonical_resource_id"] == canonical_card_id
    assert upgraded_receipt["accepted_canonical_revision"] == 2
    canonical_metadata = central_repository.get_revision_metadata(
        canonical_card_id,
        2,
    )
    assert canonical_metadata is not None
    canonical_component = canonical_metadata[
        "revision_manifest_snapshot"
    ]["method_component_refs"][0]
    assert canonical_component["component_target"] == (
        component_contract["component_target"]
    )
    assert canonical_component["content_strategy"] == (
        "owner_read_through"
    )

    second = reconciler(principal)
    assert second["changed"] == 0
    assert len(
        repository.list_local_revisions(
            "user_distillation",
            card.local_resource_id,
        )
    ) == 2
    assert len(outbox.list_pending()) == 1


def test_component_claim_rejects_other_principal_before_mutation_when_upload_disabled(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "workflow.md").write_text("# workflow", encoding="utf-8")
    workspace = state.enable_workspace(root)
    state.save_policies(
        LocalPolicies(
            route_enabled=True,
            distill_enabled=True,
            artifact_index_enabled=True,
            upload_enabled=False,
            team_broker_enabled=False,
        )
    )
    registry = LocalArtifactRegistry(state.paths.root)
    adapter = UserArtifactRegistryAdapter(
        registry,
        state,
        GovernedScopeDirectory(state.paths),
    )
    candidates = adapter.observe_referenced_components(
        identity,
        workspace,
        "source-a",
        [{"relative_path": "workflow.md"}],
    )
    resolved = adapter.resolve_component_candidate(
        principal=AuthenticatedPrincipal.from_identity(identity),
        candidate_ref=candidates[0]["artifact_candidate_ref"],
        operation="reference",
    )
    assert resolved is not None
    before = registry.get_record(resolved["local_artifact_id"])
    assert before is not None

    with pytest.raises(
        PermissionError,
        match="artifact_component_principal_mismatch",
    ):
        adapter.attach_route_claim(
            principal=AuthenticatedPrincipal(
                "gz2002",
                "other-endpoint",
                "team-a",
            ),
            local_artifact_id=resolved["local_artifact_id"],
            route_scope="user_distillation",
            claim={
                "claim_type": "method_component_ref",
                "component_ref_id": "component-a",
                "content_strategy": "local_only",
            },
            expected_record_revision=resolved["record_revision"],
            processing_unit_id="unauthorized-claim",
        )
    after = registry.get_record(resolved["local_artifact_id"])
    assert after == before
    assert registry.list_commands() == []


def test_published_user_component_resolves_to_exact_canonical_view(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    root = tmp_path / "workspace"
    root.mkdir()
    component = root / "learning-workflow.md"
    component.write_text(
        "# 学习工作流\n\n先调研，再验证。",
        encoding="utf-8",
    )
    workspace = state.enable_workspace(root)
    state.save_policies(
        LocalPolicies(
            route_enabled=True,
            distill_enabled=True,
            artifact_index_enabled=True,
            upload_enabled=True,
            team_broker_enabled=True,
            owner_read_through_enabled=True,
        )
    )
    scope_directory = GovernedScopeDirectory(state.paths)
    registry = LocalArtifactRegistry(state.paths.root)
    adapter = UserArtifactRegistryAdapter(
        registry,
        state,
        scope_directory,
    )
    candidates = adapter.observe_referenced_components(
        identity,
        workspace,
        "opaque-history-source",
        [{"relative_path": "learning-workflow.md"}],
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    initially_local = adapter.resolve_component_candidate(
        principal=principal,
        candidate_ref=candidates[0]["artifact_candidate_ref"],
        operation="reference",
    )
    assert initially_local is not None
    assert initially_local["canonical_resource_id"] == ""

    attached = adapter.attach_route_claim(
        principal=principal,
        local_artifact_id=initially_local["local_artifact_id"],
        route_scope="user_distillation",
        claim={
            "claim_type": "method_component_ref",
            "component_ref_id": "component-learning-workflow",
            "content_strategy": "owner_read_through",
        },
        expected_record_revision=initially_local["record_revision"],
        processing_unit_id="processing-first-reference",
    )
    command = registry.get_command(attached["artifact_command_id"])
    assert command is not None
    payload = command["payload"]
    registry.apply_terminal_receipt(
        {
            "command_id": command["command_id"],
            "command_payload_hash": command["command_payload_hash"],
            "terminal_status": "completed",
            "action": "create",
            "canonical_resource_id": "cart_learning_workflow",
            "canonical_view_id": "cview_user_learning_workflow",
            "accepted_canonical_view_revision": 7,
            "artifact_view_id": payload["artifact_view_id"],
            "accepted_artifact_view_revision": payload[
                "artifact_view_revision"
            ],
            "route_scope": payload["route_scope"],
            "view_scope_ref": payload["view_scope_ref"],
            "accepted_canonical_record_revision": 5,
            "accepted_full_content_digest": payload[
                "full_content_digest"
            ],
            "local_artifact_id": payload["local_artifact_id"],
            "local_binding_id": payload["local_binding_id"],
            "accepted_local_record_revision": payload[
                "local_record_revision"
            ],
            "source_binding_id": "source-binding-learning-workflow",
            "binding_revision": 3,
            "read_grant_id": "agrant-learning-workflow",
            "read_grant_revision": 1,
            "read_grant_scope_ref": payload["view_scope_ref"],
            "binding_action": "created",
            "change_cursor": 5,
            "completed_at": "2026-07-15T00:00:00Z",
        }
    )

    card = KnowledgeCardDraft(
        local_resource_id="local-method-card",
        owner_user_id=identity.user_id,
        resource_type="user_method_playbook",
        title="学习方法",
        summary="先调研，再验证。",
        work_domain="technology",
        candidate_anchor="learning-method",
        candidate_identity="learning-method",
        content_body="# 学习方法",
        scope_applications=[],
        evidence_refs=["evidence-learning-method"],
        method_components=[
            {
                "component_ref_id": "component-learning-workflow",
                "artifact_candidate_ref": candidates[0][
                    "artifact_candidate_ref"
                ],
                "step_key": "validate",
                "component_slot_key": "workflow",
                "component_role": "学习工作流",
                "component_kind": "workflow",
                "requiredness": "required",
                "purpose": "执行学习计划",
                "input_contract": "学习计划",
                "output_contract": "验证记录",
                "quality_contract": "关键问题已验证",
                "substitution_contract": "可替换为等价工作流",
            }
        ],
    )
    engine = UserDistillationRouteEngine(
        state,
        conversation_runtime=object(),
        generated_assets=object(),
        scope_directory=scope_directory,
        artifact_registry=adapter,
    )
    engine._resolve_method_components(
        card,
        principal,
        "processing-canonical-reference",
    )

    artifact_ref = card.method_components[0]["artifact_ref"]
    assert artifact_ref == {
        "identity_kind": "canonical_artifact",
        "canonical_resource_id": "cart_learning_workflow",
        "canonical_view_id": "cview_user_learning_workflow",
        "canonical_view_revision": 7,
        "route_scope": "user_distillation",
        "governed_scope_ref": payload["view_scope_ref"],
        "local_artifact_id": initially_local["local_artifact_id"],
        "expected_full_content_digest": payload[
            "full_content_digest"
        ],
    }
    serialized = canonical_safe_method_component_refs(
        card.method_components
    )
    assert serialized[0]["component_target"] == {
        "kind": "canonical_artifact_view",
        "canonical_artifact_resource_id": "cart_learning_workflow",
        "canonical_artifact_view_id": "cview_user_learning_workflow",
        "route_scope": "user_distillation",
        "governed_scope_ref": payload["view_scope_ref"],
        "canonical_view_revision": 7,
    }
    assert serialized[0][
        "expected_canonical_artifact_record_revision"
    ] == 5
    assert serialized[0]["expected_full_content_digest"] == payload[
        "full_content_digest"
    ]
    assert serialized[0]["content_strategy"] == "owner_read_through"


def test_user_component_observer_is_inert_while_distillation_is_disabled(
    tmp_path: Path,
) -> None:
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1001", team_id="team-a")
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "workflow.md").write_text("# workflow", encoding="utf-8")
    workspace = state.enable_workspace(root)
    registry = LocalArtifactRegistry(state.paths.root)
    adapter = UserArtifactRegistryAdapter(
        registry,
        state,
        GovernedScopeDirectory(state.paths),
    )

    assert adapter.observe_referenced_components(
        identity,
        workspace,
        "opaque-history-source",
        [{"relative_path": "workflow.md"}],
    ) == []
    assert registry.list_records()["items"] == []
