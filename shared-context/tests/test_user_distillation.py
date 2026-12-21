from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
import json
import sqlite3
from threading import Event

import pytest

from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialError,
    EndpointCredentialRegistry,
    GovernanceConflictError,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from shared_context.contracts.models import Identity, ProjectMaintainer, ProjectRecord, WorkspaceRecord
from shared_context.contracts.user_knowledge import USER_SCOPE_APPLICATION_LIMIT
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import make_id, sha256_text
from shared_context.plugin.user_distillation.admission import (
    deterministic_candidate_identity,
    deterministic_explicit_admission,
    deterministic_rejection_reason,
    infer_card_types,
    infer_work_domain,
    validate_admission_batch,
    validate_deep_cards_batch,
)
from shared_context.plugin.user_distillation.engine import (
    build_proposal,
    canonical_safe_method_component_refs,
    evidence_mode_for_claim_basis,
    safe_evidence_summary,
    safe_projection_payload,
    user_card_central_publication_decision,
)
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.user_distillation.llm import admission_schema
from shared_context.plugin.user_distillation.models import (
    EvidenceClaim,
    KnowledgeCardDraft,
    OwnerKnowledgeCommand,
    ScopeApplication,
    evidence_threshold,
    normalize_scope_applications,
)
from shared_context.plugin.user_distillation.storage import (
    UserDistillationBudgetExceeded,
    UserDistillationConflict,
    UserDistillationStore,
    canonical_json,
)


def test_admission_provider_contract_is_sparse_positive_only() -> None:
    schema = admission_schema()
    anchor = schema["properties"]["windows"]["items"]["properties"][
        "anchors"
    ]["items"]["properties"]

    assert anchor["admission_status"]["enum"] == [
        "admitted_work_candidate",
        "unbound_work_candidate",
    ]
    assert anchor["rejection_reason"]["enum"] == ["none"]
    assert anchor["route_classification"]["enum"] == [
        "person_knowledge"
    ]


def identity() -> Identity:
    return Identity(user_id="gz1001", local_device_id="device-a", team_id="team-a")


def test_durable_evidence_summary_never_copies_source_project_details() -> None:
    class Decision:
        work_domain = "technology"
        future_use_questions = ["How is CONFIDENTIAL_CUSTOMER_NEBULA handled?"]

    summary = safe_evidence_summary(
        Decision(),
        {
            "text": (
                "CONFIDENTIAL_CUSTOMER_NEBULA uses a private launch workflow "
                "with INTERNAL_FEATURE_ORBIT."
            )
        },
        "user_method_playbook",
    )

    assert "CONFIDENTIAL_CUSTOMER_NEBULA" not in summary
    assert "INTERNAL_FEATURE_ORBIT" not in summary
    assert "可复用步骤、分支或质量门" in summary


def test_route3_fallback_recalls_person_specific_terms_and_corrections() -> None:
    assert infer_card_types("这个技术文档没有阅读心流，结构要连续不要跳跃")[0] == "user_lexicon_entry"
    assert infer_card_types("这个动效没有“呼吸感”，停顿和节奏要更像活物")[0] == "user_lexicon_entry"
    assert infer_card_types("我说的工程味不是堆抽象，而是让维护路径稳定可预期")[0] == "user_lexicon_entry"
    assert "user_judgment_lens" in infer_card_types(
        "不要让使用者离线整理材料，Agent 应该主动补齐上下文"
    )
    assert "user_method_playbook" in infer_card_types(
        "做学习方案时先拆目标，再横向对比，最后产出分享提纲"
    )
    assert "user_collaboration_protocol" in infer_card_types(
        "先停一下，旧的用不上就删掉，再继续对齐"
    )


def principal() -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal.from_identity(identity())


def test_scope_applications_have_one_shared_limit_and_unique_identity() -> None:
    values = [
        ScopeApplication(
            scope_ref=f"project:{index}",
            scope_role="primary" if index == 0 else "applicable",
            transfer_basis=(
                "current_work_application"
                if index == 0
                else "explicit_owner_transfer"
            ),
            expected_acl_version=1,
            observed_scope_lifecycle_epoch=1,
        )
        for index in range(USER_SCOPE_APPLICATION_LIMIT + 1)
    ]
    with pytest.raises(ValueError, match="scope_application_limit_exceeded"):
        normalize_scope_applications(values)
    with pytest.raises(ValueError, match="duplicate_scope_application"):
        normalize_scope_applications([values[0], values[0]])


def replay_test_scope() -> ScopeApplication:
    return ScopeApplication(
        scope_ref="project:replay-tests",
        scope_role="primary",
        transfer_basis="route_team_publication",
        expected_acl_version=1,
        observed_scope_lifecycle_epoch=1,
    )


def replay_test_claim(
    store: UserDistillationStore,
    *,
    claim_id: str,
    summary: str,
) -> EvidenceClaim:
    key_id, digest = store.source_hmac_digest(
        owner_user_id="gz1001",
        source_ref_id=f"source-{claim_id}",
        source_generation=1,
        cursor_range="1:2",
        projection_digest=f"projection-{claim_id}",
    )
    return EvidenceClaim(
        claim_id=claim_id,
        owner_user_id="gz1001",
        candidate_anchor=f"anchor-{claim_id}",
        card_type="user_lexicon_entry",
        safe_summary=summary,
        evidence_mode="explicit_owner_statement",
        claim_basis="explicit_owner_statement",
        cluster_id=f"cluster-{claim_id}",
        episode_id=f"episode-{claim_id}",
        episode_boundary_ref=f"boundary-{claim_id}",
        episode_slice_ref=f"slice-{claim_id}",
        source_ref_id=f"source-{claim_id}",
        source_generation=1,
        source_range_class="message_cursor_range",
        source_hmac_digest=digest,
        hmac_key_id=key_id,
        projection_version="user-work-anchor.v3",
        occurred_at="2026-07-14T10:00:00+08:00",
        scope_applications=[replay_test_scope()],
        source_cursor_from=1,
        source_cursor_to=2,
        source_projection_digest=f"projection-{claim_id}",
        structure_complete=True,
    )


def replay_test_card(
    *,
    local_resource_id: str,
    claim_id: str,
    body_marker: str,
) -> KnowledgeCardDraft:
    return KnowledgeCardDraft(
        local_resource_id=local_resource_id,
        owner_user_id="gz1001",
        resource_type="user_lexicon_entry",
        title="个人术语",
        summary="用于验证删除边界。",
        work_domain="technology",
        candidate_anchor=f"anchor-{claim_id}",
        candidate_identity=f"identity-{claim_id}",
        content_body=(
            f"## 核心含义\n{body_marker}\n\n"
            "## 语境义项\n技术工作中的个人术语。\n\n"
            "## 行动翻译\n按该术语调整技术协作。\n\n"
            "## 常见误解\n不要按通用词典含义替代。"
        ),
        scope_applications=[replay_test_scope()],
        evidence_refs=[claim_id],
        person_specific_delta="这是 owner 在技术协作中的特定表达，不能用通用含义替代。",
        future_use_questions=["这个术语在技术工作中表示什么？"],
        extraction_confidence=1.0,
    )


def test_central_publication_gate_keeps_narrow_judgment_local_but_allows_repeated_pattern(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    card = replay_test_card(
        local_resource_id="lcard-publication-gate",
        claim_id="claim-one",
        body_marker="判断方案时先看可维护性，再看局部速度。",
    )
    card.resource_type = "user_judgment_lens"
    card.content_body = (
        "# 可维护性优先\n\n"
        "## 决策问题\n如何取舍维护成本和局部速度？\n\n"
        "## 判断信号优先级\n1. 维护边界\n2. 局部速度\n\n"
        "## 权衡方式\n优先减少长期维护分叉。\n\n"
        "## 例外与反例\n一次性实验允许短期实现。\n\n"
        "## 对协作者行动的影响\n先说明维护代价再推荐方案。\n"
    )
    card.transferable_application_contexts = ["技术架构", "产品实现"]
    card.extraction_confidence = 0.75
    first = replay_test_claim(
        store,
        claim_id="claim-one",
        summary="owner 在一次技术讨论中强调维护边界。",
    )
    first.card_type = "user_judgment_lens"
    first.evidence_mode = "repeated_usage"
    first.claim_basis = "observed_pattern"

    local_only = user_card_central_publication_decision(card, [first])
    assert local_only["eligible"] is False
    assert local_only["reason"] == "judgment_needs_independent_episode"

    second = replay_test_claim(
        store,
        claim_id="claim-two",
        summary="owner 在另一项产品实现中重复同一取舍。",
    )
    second.card_type = "user_judgment_lens"
    second.evidence_mode = "repeated_usage"
    second.claim_basis = "observed_pattern"
    shared = user_card_central_publication_decision(
        card,
        [first, second],
    )
    assert shared["eligible"] is True
    assert shared["reason"] == "judgment_tradeoff_reusable"


@pytest.mark.parametrize(("card_type", "basis"), [
    ("user_lexicon_entry", "personal_meaning"),
    ("user_judgment_lens", "explicit_principle"),
    ("user_method_playbook", "complete_workflow"),
    ("user_collaboration_protocol", "explicit_principle"),
])
def test_single_case_requires_type_specific_transfer_evidence(tmp_path, card_type, basis):
    store = UserDistillationStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    card = replay_test_card(local_resource_id="card", claim_id="first", body_marker="试用")
    card.resource_type = card_type
    card.transferable_application_contexts = ["改配置", "复查同一配置", "交付当前配置"]
    claim = replay_test_claim(store, claim_id="first", summary="单次任务要求")
    claim.card_type = card_type
    assert not user_card_central_publication_decision(card, [claim])["eligible"]
    claim.reuse_basis = basis
    assert user_card_central_publication_decision(card, [claim])["eligible"]
    claim.claim_basis = "owner_confirmation"
    assert not user_card_central_publication_decision(card, [claim])["eligible"]
    assert evidence_mode_for_claim_basis(claim.claim_basis, card_type) == "repeated_usage"
    claim.claim_basis = "owner_authored_material"
    assert not user_card_central_publication_decision(card, [claim])["eligible"]


def test_repetition_requires_independent_live_evidence(tmp_path):
    store = UserDistillationStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    card = replay_test_card(local_resource_id="card", claim_id="first", body_marker="试用")
    card.transferable_application_contexts = ["协作时澄清用语"]
    first = replay_test_claim(store, claim_id="first", summary="第一次观察")
    second = replay_test_claim(store, claim_id="second", summary="另一个片段")
    second.cluster_id = first.cluster_id
    assert not user_card_central_publication_decision(card, [first, second])["eligible"]
    second.cluster_id = "independent"
    assert user_card_central_publication_decision(card, [first, second])["eligible"]
    second.reuse_basis = "insufficient"
    assert not user_card_central_publication_decision(card, [first, second])["eligible"]
    second.reuse_basis = "single_case"
    second.ledger_state = "contradicted"
    assert not user_card_central_publication_decision(card, [first, second])["eligible"]


def submit_delete_evidence_command(
    store: UserDistillationStore,
    *,
    command_id: str,
    claim_id: str,
    ledger_revision: int,
    card_control: dict[str, object],
) -> str:
    body = {
        "command_id": command_id,
        "operation": "delete_evidence",
        "owner_user_id": "gz1001",
        "endpoint_id": "device-a",
        "target_resource_ref": {},
        "requested_resource_type": "",
        "expected_revision": 0,
        "expected_content_hash": "",
        "expected_head_generation": 0,
        "expected_lifecycle_epoch": 0,
        "scope_ref": "",
        "expected_acl_version": 0,
        "expected_scope_lifecycle_epoch": 0,
        "structured_patch_or_owner_text": "",
        "evidence_claim_ids": [claim_id],
        "expected_ledger_revisions": [ledger_revision],
        "affected_card_controls": [
            {
                "local_resource_id": str(card_control["local_resource_id"]),
                "exact_local_revision": int(card_control["local_revision"]),
                "exact_local_content_hash": str(
                    card_control["local_content_hash"]
                ),
                "expected_local_control_revision": int(
                    card_control["control_revision"]
                ),
                "expected_local_head_generation": int(
                    card_control["head_generation"]
                ),
                "expected_local_lifecycle_epoch": int(
                    card_control["lifecycle_epoch"]
                ),
            }
        ],
        "component_control": {},
        "card_evidence_mode": "detach_only",
        "created_at": "2026-07-14T10:00:00+08:00",
    }
    command_hash = sha256_text(canonical_json(body))
    store.submit_owner_command(
        OwnerKnowledgeCommand(command_payload_hash=command_hash, **body)
    )
    return command_hash


def sqlite_family_bytes(db_path: Path) -> bytes:
    return b"".join(
        path.read_bytes()
        for path in sorted(db_path.parent.glob(f"{db_path.name}*"))
        if path.is_file()
    )


def workspace(tmp_path: Path) -> WorkspaceRecord:
    root = tmp_path / "workspace"
    root.mkdir(exist_ok=True)
    return WorkspaceRecord(workspace_id="project-a", root_path=str(root), display_name="Project A")


def scope_application(directory: GovernedScopeDirectory, tmp_path: Path) -> ScopeApplication:
    current_workspace = workspace(tmp_path)
    GovernedScopeProjector(directory).project_project_record(
        ProjectRecord(
            project_id="project-a",
            display_name="Project A",
            workspace_ids=[current_workspace.workspace_id],
            created_by=principal().user_id,
            maintainers=[ProjectMaintainer(user_id=principal().user_id)],
            access_principals=[f"team:{principal().team_id}"],
        )
    )
    record = directory.resolve_workspace_project_scope(
        principal(), current_workspace.workspace_id
    )
    return ScopeApplication(
        scope_ref=record.scope_ref,
        scope_role="primary",
        transfer_basis="current_work_application",
        expected_acl_version=record.acl_version,
        observed_scope_lifecycle_epoch=record.lifecycle_epoch,
    )


def test_governed_scope_directory_is_principal_first_and_cas_versioned(tmp_path: Path) -> None:
    directory = GovernedScopeDirectory(ContextPaths(tmp_path / "local", tmp_path / "team"))
    current_workspace = workspace(tmp_path)
    GovernedScopeProjector(directory).project_project_record(
        ProjectRecord(
            project_id="project-a",
            display_name="Project A",
            workspace_ids=[current_workspace.workspace_id],
            created_by=principal().user_id,
            maintainers=[ProjectMaintainer(user_id=principal().user_id)],
            access_principals=[f"team:{principal().team_id}"],
        )
    )
    record = directory.resolve_workspace_project_scope(
        principal(), current_workspace.workspace_id
    )
    authorized = directory.authorize_governed_scope(
        principal(), record.scope_ref, "propose", record.acl_version, record.lifecycle_epoch
    )
    assert authorized.scope_type == "project"
    with pytest.raises(GovernanceConflictError, match="acl_stale"):
        directory.authorize_governed_scope(
            principal(), record.scope_ref, "propose", record.acl_version + 1, record.lifecycle_epoch
        )
    page = directory.list_authorized_governed_scopes(principal(), "read")
    assert page["items"][0]["scope_ref"] == record.scope_ref
    assert directory.resolve_scope_change_feed()["high_watermark"] == 1


def test_endpoint_credential_registry_prevents_identity_rebinding(tmp_path: Path) -> None:
    registry = EndpointCredentialRegistry(ContextPaths(tmp_path / "local", tmp_path / "team"))
    registered = registry.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="strong-owner-endpoint-token",
    )
    assert registered.user_id == "gz1001"
    assert registry.authenticate("device-a", "strong-owner-endpoint-token").endpoint_id == "device-a"
    with pytest.raises(EndpointCredentialError):
        registry.authenticate("device-a", "wrong-token")
    with pytest.raises(EndpointCredentialError, match="registration_conflict"):
        registry.register(
            endpoint_id="device-a",
            user_id="gz1002",
            team_id="team-a",
            endpoint_secret="different-owner-token",
        )


def test_user_admission_rejects_profile_private_and_one_off_content(tmp_path: Path) -> None:
    directory = GovernedScopeDirectory(ContextPaths(tmp_path / "local", tmp_path / "team"))
    scope = scope_application(directory, tmp_path)
    for text, reason in [
        ("分析一下他的性格和人格，再给团队做能力排名", "profile_or_performance_inference_risk"),
        ("记录他的家庭关系和生活习惯", "private_life_content"),
        ("我周末喜欢散步和做饭", "private_life_content"),
        ("这次分享稿的一次性案例顺序", "one_off_delivery_content"),
        ("这个临时项目交付一次就结束", "one_off_delivery_content"),
    ]:
        assert deterministic_rejection_reason(text) == reason
        decision = deterministic_explicit_admission(
            owner_user_id="gz1001",
            text=text,
            projection_digest=sha256_text(text),
            scopes=[scope],
            explicit_owner_statement=True,
        )
        assert decision.status == "rejected"

    assert infer_work_domain("我喜欢周末散步和做饭") == ""


def test_user_admission_allows_explicit_profile_and_performance_safety_boundaries() -> None:
    for text in [
        "共享上下文不默认用于绩效监控。",
        "不要建立人格画像，也不得进行能力排名。",
        "User knowledge must not be used for a performance score.",
    ]:
        assert deterministic_rejection_reason(text) == ""

    assert deterministic_rejection_reason(
        "不要建立人格画像，但仍然给团队做能力排名。"
    ) == "profile_or_performance_inference_risk"
    assert deterministic_rejection_reason(
        "不可否认他的人格很适合带团队。"
    ) == "profile_or_performance_inference_risk"


def test_admitted_candidate_requires_all_person_knowledge_gates(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    scope = scope_application(GovernedScopeDirectory(paths), tmp_path)
    raw = {
        "windows": [
            {
                "projection_ref_id": "projection-a",
                "anchors": [
                    {
                        "anchor_id": "anchor-a",
                        "safe_slice_ref": "slice-a",
                        "admission_status": "admitted_work_candidate",
                        "short_reason": "looks useful",
                        "rejection_reason": "none",
                        "work_domain": "technology",
                        "future_use_questions": ["他怎样设计 Unity 架构来降低 Bug？"],
                        "likely_card_types": ["user_method_playbook"],
                        "complete_card_types": ["user_method_playbook"],
                        "candidate_anchor": "unity low bug architecture",
                        "semantic_match_terms": ["Unity", "低缺陷架构"],
                        "route_classification": "person_knowledge",
                        "scope_application_candidates": [
                            {
                                "scope_ref": scope.scope_ref,
                                "scope_role": scope.scope_role,
                                "transfer_basis": scope.transfer_basis,
                            }
                        ],
                        "missing_admission_evidence": [],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": True,
                            "person_difference": True,
                            "cross_context_value": True,
                            "action_delta": True,
                            "route_non_duplication": True,
                            "useful_structure": True,
                            "transfer_safety": False,
                        },
                    }
                ],
            }
        ]
    }
    decision = validate_admission_batch(
        raw,
        projections=[
            {
                "projection_ref_id": "projection-a",
                "safe_slices": [
                    {"anchor_id": "anchor-a", "slice_ref": "slice-a", "text": "Unity 架构方法"}
                ],
            }
        ],
        scope_candidates={"projection-a": [scope]},
    )[0]
    assert decision.status == "unbound_work_candidate"
    assert "transfer_safety" in decision.missing_evidence
    assert decision.scope_applications == [scope]

    raw["windows"][0]["anchors"][0]["scope_application_candidates"] = [
        {
            "scope_ref": scope.scope_ref,
            "scope_role": "applicable",
            "transfer_basis": "current_work_application",
        }
    ]
    mismatched_echo = validate_admission_batch(
        raw,
        projections=[
            {
                "projection_ref_id": "projection-a",
                "safe_slices": [
                    {
                        "anchor_id": "anchor-a",
                        "slice_ref": "slice-a",
                        "text": "Unity 架构方法",
                    }
                ],
            }
        ],
        scope_candidates={"projection-a": [scope]},
    )[0]
    assert mismatched_echo.scope_applications == [scope]

    raw["windows"][0]["anchors"][0]["scope_application_candidates"] = []
    omitted_echo = validate_admission_batch(
        raw,
        projections=[
            {
                "projection_ref_id": "projection-a",
                "safe_slices": [
                    {
                        "anchor_id": "anchor-a",
                        "slice_ref": "slice-a",
                        "text": "Unity 架构方法",
                    }
                ],
            }
        ],
        scope_candidates={"projection-a": [scope]},
    )[0]
    assert omitted_echo.scope_applications == [scope]


def test_existing_candidate_identity_keeps_its_authoritative_work_domain(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    scope = scope_application(GovernedScopeDirectory(paths), tmp_path)
    raw = {
        "windows": [
            {
                "projection_ref_id": "projection-a",
                "anchors": [
                    {
                        "anchor_id": "anchor-a",
                        "safe_slice_ref": "slice-a",
                        "admission_status": "admitted_work_candidate",
                        "short_reason": "新 episode 延续既有方法",
                        "rejection_reason": "none",
                        "work_domain": "art",
                        "future_use_questions": ["他实现功能前怎样形成方案？"],
                        "likely_card_types": ["user_method_playbook"],
                        "complete_card_types": ["user_method_playbook"],
                        "candidate_anchor": "实现前调研与比较",
                        "existing_candidate_ref": "kcand-existing",
                        "semantic_match_terms": ["调研", "比较", "实现前"],
                        "route_classification": "person_knowledge",
                        "scope_application_candidates": [
                            {
                                "scope_ref": scope.scope_ref,
                                "scope_role": scope.scope_role,
                                "transfer_basis": scope.transfer_basis,
                            }
                        ],
                        "missing_admission_evidence": [],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": True,
                            "person_difference": True,
                            "cross_context_value": True,
                            "action_delta": True,
                            "route_non_duplication": True,
                            "useful_structure": True,
                            "transfer_safety": True,
                        },
                    }
                ],
            }
        ]
    }

    decision = validate_admission_batch(
        raw,
        projections=[
            {
                "projection_ref_id": "projection-a",
                "safe_slices": [
                    {
                        "anchor_id": "anchor-a",
                        "slice_ref": "slice-a",
                        "text": "我仍然会先调研并比较方案，再开始实现。",
                    }
                ],
            }
        ],
        scope_candidates={"projection-a": [scope]},
        existing_candidates={
            "kcand-existing": {
                "candidate_ref": "kcand-existing",
                "candidate_label": "实现前调研与比较",
                "work_domain": "technology",
            }
        },
    )[0]

    assert decision.knowledge_candidate_ref == "kcand-existing"
    assert decision.work_domain == "technology"


def test_admission_missing_gap_is_a_closed_enum(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    scope = scope_application(GovernedScopeDirectory(paths), tmp_path)
    raw = {
        "windows": [
            {
                "projection_ref_id": "projection-a",
                "anchors": [
                    {
                        "anchor_id": "anchor-a",
                        "safe_slice_ref": "slice-a",
                        "admission_status": "unbound_work_candidate",
                        "work_domain": "technology",
                        "candidate_anchor": "unity quality workflow",
                        "semantic_match_terms": ["Unity", "质量工作流"],
                        "route_classification": "person_knowledge",
                        "likely_card_types": ["user_method_playbook"],
                        "complete_card_types": ["user_method_playbook"],
                        "scope_application_candidates": [
                            {
                                "scope_ref": scope.scope_ref,
                                "scope_role": scope.scope_role,
                                "transfer_basis": scope.transfer_basis,
                            }
                        ],
                        "missing_admission_evidence": [
                            "model_invented_gap"
                        ],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": True,
                            "person_difference": False,
                            "cross_context_value": True,
                            "action_delta": True,
                            "route_non_duplication": True,
                            "useful_structure": True,
                            "transfer_safety": True,
                        },
                    }
                ],
            }
        ]
    }

    with pytest.raises(
        ValueError,
        match="admission_missing_evidence_invalid",
    ):
        validate_admission_batch(
            raw,
            projections=[
                {
                    "projection_ref_id": "projection-a",
                    "safe_slices": [
                        {
                            "anchor_id": "anchor-a",
                            "slice_ref": "slice-a",
                            "text": "Unity 架构方法",
                        }
                    ],
                }
            ],
            scope_candidates={"projection-a": [scope]},
        )


def test_owner_confirmation_requires_bounded_assistant_context(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    scope = scope_application(GovernedScopeDirectory(paths), tmp_path)
    projection = {
        "projection_ref_id": "projection-a",
        "safe_slices": [
            {
                "anchor_id": "anchor-a",
                "slice_ref": "slice-a",
                "text": "OWNER_EVIDENCE: 对，我就是先比较方案再实现。",
            }
        ],
        "projected_messages": [],
    }
    raw = {
        "windows": [
            {
                "projection_ref_id": "projection-a",
                "anchors": [
                    {
                        "anchor_id": "anchor-a",
                        "safe_slice_ref": "slice-a",
                        "admission_status": "admitted_work_candidate",
                        "work_domain": "technology",
                        "candidate_anchor": "先比较方案再实现",
                        "semantic_match_terms": ["比较方案", "实现前决策"],
                        "claim_basis": "owner_confirmation",
                        "route_classification": "person_knowledge",
                        "future_use_questions": ["他实现前如何选方案？"],
                        "likely_card_types": ["user_method_playbook"],
                        "complete_card_types": ["user_method_playbook"],
                        "scope_application_candidates": [
                            {
                                "scope_ref": scope.scope_ref,
                                "scope_role": scope.scope_role,
                                "transfer_basis": scope.transfer_basis,
                            }
                        ],
                        "missing_admission_evidence": [],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": True,
                            "person_difference": True,
                            "cross_context_value": True,
                            "action_delta": True,
                            "route_non_duplication": True,
                            "useful_structure": True,
                            "transfer_safety": True,
                        },
                    }
                ],
            }
        ]
    }

    with pytest.raises(
        ValueError,
        match="owner_confirmation_context_required",
    ):
        validate_admission_batch(
            raw,
            projections=[projection],
            scope_candidates={"projection-a": [scope]},
        )

    projection["projected_messages"] = [
        {
            "role": "assistant",
            "evidence_role": "context_only",
            "text": "你的意思是先横向比较再开始实现吗？",
        }
    ]
    projection["safe_slices"][0]["text"] = (
        "CONTEXT_ONLY_ASSISTANT: 你的意思是先横向比较再开始实现吗？\n"
        "OWNER_EVIDENCE: 对，我就是先比较方案再实现。"
    )
    decision = validate_admission_batch(
        raw,
        projections=[projection],
        scope_candidates={"projection-a": [scope]},
    )[0]
    assert decision.claim_basis == "owner_confirmation"

    raw["windows"][0]["anchors"][0]["likely_card_types"].append("user_judgment_lens")
    partial = validate_admission_batch(
        raw,
        projections=[projection],
        scope_candidates={"projection-a": [scope]},
    )[0]
    assert partial.status == "admitted_work_candidate"
    assert partial.card_types == ["user_method_playbook"]

    raw["windows"][0]["anchors"][0]["complete_card_types"] = []
    incomplete = validate_admission_batch(
        raw,
        projections=[projection],
        scope_candidates={"projection-a": [scope]},
    )[0]
    assert incomplete.status == "unbound_work_candidate"
    assert "useful_structure" in incomplete.missing_evidence


def test_admission_window_keeps_original_projection_identity_across_shards(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    scope = scope_application(GovernedScopeDirectory(paths), tmp_path)
    projection = {
        "projection_ref_id": "window-projection-a-2",
        "source_projection_ref_id": "projection-a",
        "safe_slices": [
            {
                "anchor_id": "anchor-a-2",
                "slice_ref": "slice-a-2",
                "text": "我会先横向比较，再纵向检查历史方案。",
                "work_domain_hint": "",
            }
        ],
    }
    raw = {
        "windows": [
            {
                "projection_ref_id": "window-projection-a-2",
                "anchors": [
                    {
                        "anchor_id": "anchor-a-2",
                        "safe_slice_ref": "slice-a-2",
                        "admission_status": "admitted_work_candidate",
                        "work_domain": "technology",
                        "candidate_anchor": "横纵向方案比较",
                        "semantic_match_terms": ["横向比较", "纵向检查"],
                        "route_classification": "person_knowledge",
                        "future_use_questions": ["怎样比较技术方案？"],
                        "likely_card_types": ["user_method_playbook"],
                        "scope_application_candidates": [
                            {
                                "scope_ref": scope.scope_ref,
                                "scope_role": scope.scope_role,
                                "transfer_basis": scope.transfer_basis,
                            }
                        ],
                        "missing_admission_evidence": [],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": True,
                            "person_difference": True,
                            "cross_context_value": True,
                            "action_delta": True,
                            "route_non_duplication": True,
                            "useful_structure": True,
                            "transfer_safety": True,
                        },
                    }
                ],
            }
        ]
    }

    decisions = validate_admission_batch(
        raw,
        projections=[projection],
        scope_candidates={"window-projection-a-2": [scope]},
    )

    assert len(decisions) == 1
    assert decisions[0].source_projection_digest == "projection-a"
    assert decisions[0].anchor_id == "anchor-a-2"


def test_explicit_owner_method_can_be_admitted_and_deep_extract_multiple_card_types(tmp_path: Path) -> None:
    directory = GovernedScopeDirectory(ContextPaths(tmp_path / "local", tmp_path / "team"))
    scope = scope_application(directory, tmp_path)
    text = "我说的心流是减少切换；做 Unity 功能时先调研，再比较方案，并用质量门确认完成。"
    decision = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text=text,
        projection_digest=sha256_text(text),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    assert decision.status == "admitted_work_candidate"
    assert {"user_lexicon_entry", "user_method_playbook"}.issubset(decision.card_types)
    cards = validate_deep_cards_batch(
        {
            "cards": [
                {
                    "candidate_card_type": "user_lexicon_entry",
                    "candidate_anchor_id": decision.anchor_id,
                    "admission_ref_id": decision.admission_id,
                    "normalized_candidate": "心流",
                    "title": "心流",
                    "summary": "减少上下文切换并维持连续推进。",
                    "person_specific_delta": "这里指跨语境的连续理解和行动路径，不是普通的专注状态。",
                    "future_use_questions": ["他说文档没有心流时应该怎样修改？"],
                    "question_types": ["interpret_expression"],
                    "structured_content": {
                        "core_meaning": "减少上下文切换并维持连续推进。",
                        "context_senses": [
                            {
                                "context": "技术文档",
                                "meaning": "阅读结构连续、不跳跃。",
                                "selection_signals": ["正在评价文档结构"],
                                "action_translation": ["重排章节并补足承接"],
                            }
                        ],
                        "signals": ["任务目标连续", "工具切换少"],
                        "misunderstandings": ["误解为长时间不休息"],
                        "boundaries": ["不是长时间不休息"],
                        "action_implications": ["减少无意义切换并保持上下文承接"],
                        "clarifying_questions": ["这里是在说文档结构还是工作过程？"],
                    },
                    "confidence": 0.9,
                },
                {
                    "candidate_card_type": "user_method_playbook",
                    "candidate_anchor_id": decision.anchor_id,
                    "admission_ref_id": decision.admission_id,
                    "normalized_candidate": "unity-feature-research",
                    "title": "Unity 功能调研与质量门",
                    "summary": "先横纵向调研，再以质量门收束实现。",
                    "person_specific_delta": "该方法把横纵向调研、实现与可验证质量门固定成连续闭环。",
                    "future_use_questions": ["他做 Unity 功能时怎样判断已经完成？"],
                    "question_types": ["apply_method"],
                    "structured_content": {
                        "situation": "设计新的 Unity 功能时。",
                        "applicability": ["需要新增或重构 Unity 功能"],
                        "non_applicability": ["已有明确修复方式的局部小问题"],
                        "steps": ["明确问题", "横向比较", "纵向检查历史", "实现"],
                        "decision_points": ["证据不足时继续调研"],
                        "quality_gates": ["核心路径测试通过"],
                        "failure_modes": ["只看单一方案"],
                        "stopping_conditions": ["关键风险已验证且核心路径通过"],
                        "ownership_basis": "owner 多次以横纵向比较和质量门推进功能。",
                    },
                    "confidence": 0.9,
                },
            ]
        },
        owner_user_id="gz1001",
        admissions=[decision],
        evidence_refs={
            (decision.anchor_id, "user_lexicon_entry"): ["claim-1"],
            (decision.anchor_id, "user_method_playbook"): ["claim-1"],
        },
        source_workspace_ids=["project-a"],
        allowed_artifact_candidate_refs=set(),
    )
    assert [card.resource_type for card in cards] == ["user_lexicon_entry", "user_method_playbook"]
    assert "## 质量门" in cards[1].content_body
    assert cards[0].candidate_identity == deterministic_candidate_identity(
        owner_user_id="gz1001",
        resource_type="user_lexicon_entry",
        work_domain=decision.work_domain,
        semantic_anchor="心流",
    )
    assert cards[1].candidate_identity == deterministic_candidate_identity(
        owner_user_id="gz1001",
        resource_type="user_method_playbook",
        work_domain=decision.work_domain,
        semantic_anchor="unity-feature-research",
    )


def test_deep_semantic_safety_rejects_only_the_bad_card(
    tmp_path: Path,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    scope = scope_application(directory, tmp_path)
    decision = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text="我说的心流是减少切换；做功能时先调研再验证。",
        projection_digest=sha256_text("partial-deep-safety"),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    decision.card_types = [
        "user_lexicon_entry",
        "user_method_playbook",
    ]
    rejected: list[dict[str, str]] = []
    cards = validate_deep_cards_batch(
        {
            "cards": [
                {
                    "candidate_card_type": "user_lexicon_entry",
                    "candidate_anchor_id": decision.anchor_id,
                    "admission_ref_id": decision.admission_id,
                    "normalized_candidate": "心流",
                    "title": "心流",
                    "summary": "减少上下文切换并维持连续推进。",
                    "person_specific_delta": "这里强调连续理解和行动路径，不是普通的专注状态。",
                    "future_use_questions": ["他说这里没有心流时应该怎样回应？"],
                    "structured_content": {
                        "core_meaning": "减少上下文切换并维持连续推进。",
                        "context_senses": [
                            {
                                "context": "技术文档",
                                "meaning": "结构连续且容易顺序理解。",
                                "action_translation": ["补足章节承接"],
                            }
                        ],
                        "signals": ["任务目标连续"],
                        "misunderstandings": ["误解为长时间不休息"],
                        "boundaries": ["不等于长时间不休息"],
                        "action_implications": ["减少跳跃并补足上下文"],
                        "clarifying_questions": ["这里指文档还是交互过程？"],
                    },
                },
                {
                    "candidate_card_type": "user_method_playbook",
                    "candidate_anchor_id": decision.anchor_id,
                    "admission_ref_id": decision.admission_id,
                    "normalized_candidate": "临时分享流程",
                    "title": "临时分享流程",
                    "summary": "这次分享稿交付一次就结束。",
                    "person_specific_delta": "这是 owner 针对本次分享稿给出的临时处理方式。",
                    "future_use_questions": ["他下一次做技术分享时会怎样安排？"],
                    "structured_content": {
                        "situation": "这一次汇报",
                        "applicability": ["仅当前汇报"],
                        "non_applicability": ["其它分享或长期工作"],
                        "steps": ["整理内容", "完成当次交付"],
                        "decision_points": ["只服务本次汇报"],
                        "quality_gates": ["完成交付"],
                        "failure_modes": ["把临时安排误当长期方法"],
                        "stopping_conditions": ["当次汇报已交付"],
                        "ownership_basis": "owner 仅在本次汇报中提出该安排。",
                    },
                },
            ]
        },
        owner_user_id="gz1001",
        admissions=[decision],
        evidence_refs={
            (decision.anchor_id, "user_lexicon_entry"): ["claim-1"],
            (decision.anchor_id, "user_method_playbook"): ["claim-1"],
        },
        source_workspace_ids=["project-a"],
        allowed_artifact_candidate_refs=set(),
        semantic_rejections=rejected,
        allow_empty_after_safety=True,
    )

    assert [card.resource_type for card in cards] == [
        "user_lexicon_entry"
    ]
    assert rejected == [
        {
            "anchor_id": decision.anchor_id,
            "resource_type": "user_method_playbook",
            "reason": "one_off_delivery_content",
        }
    ]


def test_deep_usefulness_gate_filters_empty_method_without_losing_valid_card(
    tmp_path: Path,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    scope = scope_application(directory, tmp_path)
    decision = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text="我说的心流是减少切换；做功能时先调研再验证。",
        projection_digest=sha256_text("partial-deep-usefulness"),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    decision.card_types = [
        "user_lexicon_entry",
        "user_method_playbook",
    ]
    rejected: list[dict[str, str]] = []

    cards = validate_deep_cards_batch(
        {
            "cards": [
                {
                    "candidate_card_type": "user_lexicon_entry",
                    "candidate_anchor_id": decision.anchor_id,
                    "admission_ref_id": decision.admission_id,
                    "normalized_candidate": "心流",
                    "title": "心流",
                    "summary": "减少切换并连续推进。",
                    "person_specific_delta": "这里强调跨语境连续理解，不等于通用的专注状态。",
                    "future_use_questions": ["他说页面没有心流时应该如何调整？"],
                    "structured_content": {
                        "core_meaning": "减少切换并连续推进。",
                        "context_senses": [
                            {
                                "context": "产品页面",
                                "meaning": "用户能自然理解下一步操作。",
                                "action_translation": ["强化路径和操作引导"],
                            }
                        ],
                        "signals": ["目标连续", "切换较少"],
                        "misunderstandings": ["误解为视觉风格偏好"],
                        "boundaries": ["不等于拒绝必要调整"],
                        "action_implications": ["减少理解断点并明确下一步"],
                        "clarifying_questions": ["这里是在评价页面路径吗？"],
                    },
                },
                {
                    "candidate_card_type": "user_method_playbook",
                    "candidate_anchor_id": decision.anchor_id,
                    "admission_ref_id": decision.admission_id,
                    "normalized_candidate": "认真做功能",
                    "title": "认真做功能",
                    "summary": "重视质量并持续优化。",
                    "person_specific_delta": "owner 会在功能开发中持续检查完成质量，而非一次性交付。",
                    "future_use_questions": ["他会用什么标准判断这个功能完成？"],
                    "structured_content": {
                        "situation": "开发功能时",
                        "applicability": ["需要完整开发功能"],
                        "non_applicability": ["一次性临时验证"],
                        "steps": ["认真处理", "持续优化"],
                        "decision_points": ["感觉不够好时继续"],
                        "quality_gates": [],
                        "failure_modes": ["没有可验证完成标准"],
                        "stopping_conditions": ["预定验证均已完成"],
                        "ownership_basis": "owner 多次要求完成后复核完整性。",
                    },
                },
            ]
        },
        owner_user_id="gz1001",
        admissions=[decision],
        evidence_refs={
            (decision.anchor_id, "user_lexicon_entry"): ["claim-1"],
            (decision.anchor_id, "user_method_playbook"): ["claim-1"],
        },
        source_workspace_ids=["project-a"],
        allowed_artifact_candidate_refs=set(),
        semantic_rejections=rejected,
        allow_empty_after_safety=True,
    )

    assert [card.resource_type for card in cards] == [
        "user_lexicon_entry"
    ]
    assert rejected == [
        {
            "anchor_id": decision.anchor_id,
            "resource_type": "user_method_playbook",
            "reason": "method_quality_gate_missing",
        }
    ]


def test_distinct_deep_semantic_claims_do_not_share_formal_identity(
    tmp_path: Path,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    scope = scope_application(directory, tmp_path)
    base = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text="技术方法先调研再用质量门验证。",
        projection_digest=sha256_text("candidate-identity-base"),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    base.card_types = ["user_method_playbook"]
    first = validate_deep_cards_batch(
        {
            "cards": [
                {
                    "candidate_card_type": "user_method_playbook",
                    "candidate_anchor_id": base.anchor_id,
                    "admission_ref_id": base.admission_id,
                    "normalized_candidate": "first model wording",
                    "title": "技术方法",
                    "summary": "先调研再验证。",
                    "person_specific_delta": "owner 会先建立证据，再用可验证的完成门收束实现。",
                    "future_use_questions": ["他做技术设计时怎样判断可以开始实现？"],
                    "structured_content": {
                        "situation": "技术设计",
                        "applicability": ["存在多种技术方案"],
                        "non_applicability": ["已有唯一明确修复方式"],
                        "steps": ["调研", "实现"],
                        "decision_points": ["证据不足时继续调研"],
                        "quality_gates": ["验证通过"],
                        "failure_modes": ["证据不足就进入实现"],
                        "stopping_conditions": ["关键假设与核心路径验证通过"],
                        "ownership_basis": "owner 反复要求先调研并在实现后复核。",
                    },
                }
            ]
        },
        owner_user_id="gz1001",
        admissions=[base],
        evidence_refs={(base.anchor_id, "user_method_playbook"): ["claim-a"]},
        source_workspace_ids=["project-a"],
        allowed_artifact_candidate_refs=set(),
    )[0]
    second = validate_deep_cards_batch(
        {
            "cards": [
                {
                    "candidate_card_type": "user_method_playbook",
                    "candidate_anchor_id": base.anchor_id,
                    "admission_ref_id": base.admission_id,
                    "normalized_candidate": "second model wording",
                    "title": "技术方法重述",
                    "summary": "先调查，再用完成门收束。",
                    "person_specific_delta": "owner 会先建立证据，再用可验证的完成门收束实现。",
                    "future_use_questions": ["他做技术设计时怎样判断可以开始实现？"],
                    "structured_content": {
                        "situation": "技术设计",
                        "applicability": ["存在多种技术方案"],
                        "non_applicability": ["已有唯一明确修复方式"],
                        "steps": ["调查", "实现"],
                        "decision_points": ["证据不足时继续调查"],
                        "quality_gates": ["完成门通过"],
                        "failure_modes": ["证据不足就进入实现"],
                        "stopping_conditions": ["关键假设与核心路径验证通过"],
                        "ownership_basis": "owner 反复要求先调研并在实现后复核。",
                    },
                }
            ]
        },
        owner_user_id="gz1001",
        admissions=[base],
        evidence_refs={(base.anchor_id, "user_method_playbook"): ["claim-b"]},
        source_workspace_ids=["project-b"],
        allowed_artifact_candidate_refs=set(),
    )[0]

    assert first.candidate_anchor != second.candidate_anchor
    assert first.candidate_identity != second.candidate_identity
    assert first.local_resource_id != second.local_resource_id

    other_domain_identity = deterministic_candidate_identity(
        owner_user_id="gz1001",
        resource_type="user_method_playbook",
        work_domain="art",
        semantic_anchor=first.candidate_anchor,
    )
    assert other_domain_identity != first.candidate_identity


def test_one_wide_admission_can_emit_two_same_type_formal_cards(
    tmp_path: Path,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    scope = scope_application(directory, tmp_path)
    decision = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text=(
            "可以推断的工作由 AI 完成；但主动介入必须以收益、打扰和可撤销性判断。"
        ),
        projection_digest=sha256_text("two-judgment-cards"),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    decision.card_types = ["user_judgment_lens"]
    decision.work_domain = "production_collaboration"

    def card(
        normalized_candidate: str,
        title: str,
        decision_question: str,
        tradeoff: str,
    ) -> dict[str, Any]:
        return {
            "candidate_card_type": "user_judgment_lens",
            "candidate_anchor_id": decision.anchor_id,
            "admission_ref_id": decision.admission_id,
            "normalized_candidate": normalized_candidate,
            "title": title,
            "summary": tradeoff,
            "person_specific_delta": tradeoff,
            "future_use_questions": [decision_question],
            "structured_content": {
                "decision_question": decision_question,
                "signals": ["信息可从现有材料可靠推断", "错误可以低成本撤销"],
                "tradeoffs": [tradeoff],
                "exceptions": ["关键权限或不可逆选择仍需询问"],
                "action_implications": ["先完成可推断部分，只询问关键缺口"],
                "boundaries": ["不替 owner 决定高风险事项"],
            },
        }

    cards = validate_deep_cards_batch(
        {
            "cards": [
                card(
                    "AI 做可推断工作，只追问关键缺口",
                    "AI 做可推断工作，只追问关键缺口",
                    "什么时候应该直接做，什么时候必须追问 owner？",
                    "减少无价值确认，同时保留关键决策权。",
                ),
                card(
                    "用可控主动判断 AI 应何时介入",
                    "用可控主动判断 AI 应何时介入",
                    "AI 什么时候主动介入不会打断 owner？",
                    "主动收益必须高于打扰成本，并且行为可撤销。",
                ),
            ]
        },
        owner_user_id="gz1001",
        admissions=[decision],
        evidence_refs={
            (decision.anchor_id, "user_judgment_lens"): ["claim-a"]
        },
        source_workspace_ids=["project-a"],
        allowed_artifact_candidate_refs=set(),
    )

    assert len(cards) == 2
    assert len({item.candidate_identity for item in cards}) == 2
    assert len({item.local_resource_id for item in cards}) == 2


def test_deep_exact_existing_card_ref_reuses_identity_and_rejects_overwrite(
    tmp_path: Path,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    scope = scope_application(directory, tmp_path)
    decision = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text="做技术设计时先收集证据，再决定是否进入实现。",
        projection_digest=sha256_text("exact-existing-card-ref"),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    decision.card_types = ["user_method_playbook"]
    existing_identity = deterministic_candidate_identity(
        owner_user_id="gz1001",
        resource_type="user_method_playbook",
        work_domain=decision.work_domain,
        semantic_anchor="证据先行的技术设计方法",
    )
    existing = [
        {
            "card_ref_id": "card-ref-existing",
            "resource_type": "user_method_playbook",
            "work_domain": decision.work_domain,
            "candidate_anchor": "证据先行的技术设计方法",
            "candidate_identity": existing_identity,
        }
    ]
    raw_card = {
        "candidate_card_type": "user_method_playbook",
        "candidate_anchor_id": decision.anchor_id,
        "admission_ref_id": decision.admission_id,
        "existing_card_ref_id": "card-ref-existing",
        "normalized_candidate": "证据先行的技术设计方法",
        "title": "证据先行的技术设计方法",
        "summary": "先收集关键证据，再决定是否进入实现。",
        "person_specific_delta": "owner 把证据充分度作为进入实现前的明确门槛。",
        "future_use_questions": ["他做技术设计时怎样判断可以开始实现？"],
        "structured_content": {
            "situation": "存在多种技术路线时",
            "applicability": ["关键假设尚未验证"],
            "non_applicability": ["修复方式唯一且风险很低"],
            "steps": ["收集证据", "比较路线", "进入实现"],
            "decision_points": ["关键证据不足时继续调研"],
            "quality_gates": ["关键假设已有可验证证据"],
            "failure_modes": ["证据不足就直接实现"],
            "stopping_conditions": ["核心风险已验证"],
            "ownership_basis": "owner 明确以证据充分度约束实现时机。",
        },
    }
    card = validate_deep_cards_batch(
        {"cards": [raw_card]},
        owner_user_id="gz1001",
        admissions=[decision],
        evidence_refs={(decision.anchor_id, "user_method_playbook"): ["claim-a"]},
        source_workspace_ids=["project-a"],
        allowed_artifact_candidate_refs=set(),
        existing_card_candidates=existing,
    )[0]
    assert card.candidate_identity == existing_identity

    with pytest.raises(ValueError, match="deep_existing_card_anchor_mismatch"):
        validate_deep_cards_batch(
            {
                "cards": [
                    {
                        **raw_card,
                        "normalized_candidate": "可控主动介入方法",
                    }
                ]
            },
            owner_user_id="gz1001",
            admissions=[decision],
            evidence_refs={(decision.anchor_id, "user_method_playbook"): ["claim-b"]},
            source_workspace_ids=["project-b"],
            allowed_artifact_candidate_refs=set(),
            existing_card_candidates=existing,
        )


@pytest.mark.parametrize(
    ("artifact_ref", "allowed_refs", "accepted"),
    [
        ("artifact-candidate-a", {"artifact-candidate-a"}, True),
        ("", {"artifact-candidate-a"}, True),
        ("artifact-candidate-b", {"artifact-candidate-a"}, False),
    ],
)
def test_deep_component_artifact_ref_uses_exact_projection_allowlist(
    tmp_path: Path,
    artifact_ref: str,
    allowed_refs: set[str],
    accepted: bool,
) -> None:
    directory = GovernedScopeDirectory(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    scope = scope_application(directory, tmp_path)
    decision = deterministic_explicit_admission(
        owner_user_id="gz1001",
        text="技术学习方法先调研再验证。",
        projection_digest=sha256_text("artifact-allowlist"),
        scopes=[scope],
        explicit_owner_statement=True,
    )
    decision.card_types = ["user_method_playbook"]
    raw = {
        "cards": [
            {
                "candidate_card_type": "user_method_playbook",
                "candidate_anchor_id": decision.anchor_id,
                "admission_ref_id": decision.admission_id,
                "normalized_candidate": "technical-learning-method",
                "title": "技术学习方法",
                "summary": "先调研，再执行计划并验证。",
                "person_specific_delta": "owner 把调研、学习计划和结果验证组成固定的技术学习闭环。",
                "future_use_questions": ["他学习新技术时会怎样组织全过程？"],
                "structured_content": {
                    "situation": "学习一项新技术时。",
                    "applicability": ["需要系统学习一项新技术"],
                    "non_applicability": ["只需查询单一事实"],
                    "steps": ["调研", "计划", "验证"],
                    "decision_points": ["关键问题未验证时继续学习"],
                    "quality_gates": ["关键问题已验证"],
                    "failure_modes": ["只学习资料而不验证理解"],
                    "stopping_conditions": ["关键问题均能解释并通过实践验证"],
                    "ownership_basis": "owner 多次按调研、计划、验证顺序学习技术。",
                },
                "method_components": [
                    {
                        "component_ref_id": "component-learning-plan",
                        "step_key": "plan",
                        "component_slot_key": "learning-plan",
                        "component_role": "learning_plan_template",
                        "component_kind": "template",
                        "requiredness": "replaceable",
                        "purpose": "构建学习计划",
                        "input_contract": "调研结论",
                        "output_contract": "学习计划",
                        "quality_contract": "覆盖关键问题",
                        "substitution_contract": "使用等价计划模板",
                        "artifact_candidate_ref": artifact_ref,
                    }
                ],
            }
        ]
    }
    kwargs = {
        "owner_user_id": "gz1001",
        "admissions": [decision],
        "evidence_refs": {
            (decision.anchor_id, "user_method_playbook"): ["claim-a"]
        },
        "source_workspace_ids": ["project-a"],
        "allowed_artifact_candidate_refs": allowed_refs,
    }

    if not accepted:
        with pytest.raises(
            ValueError,
            match="deep_artifact_candidate_ref_outside_projection",
        ):
            validate_deep_cards_batch(raw, **kwargs)
        return
    cards = validate_deep_cards_batch(raw, **kwargs)
    assert cards[0].method_components[0][
        "artifact_candidate_ref"
    ] == artifact_ref


def test_evidence_ledger_uses_os_protected_hmac_and_deduplicates_source(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    scope = scope_application(directory, tmp_path)
    store = UserDistillationStore(paths)
    key_id, digest = store.source_hmac_digest(
        owner_user_id="gz1001",
        source_ref_id="opaque-source",
        source_generation=1,
        cursor_range="10:20",
        projection_digest="projection-digest",
    )
    assert digest.startswith("hmac-sha256:")
    secret_text = store.secret_path.read_text(encoding="utf-8")
    assert "key_b64" not in secret_text
    assert "projection-digest" not in secret_text
    claim = EvidenceClaim(
        claim_id="claim-1",
        owner_user_id="gz1001",
        candidate_anchor="unity quality",
        card_type="user_method_playbook",
        safe_summary="在多个任务中先调研并设置质量门。",
        evidence_mode="demonstrated_workflow",
        claim_basis="observed_pattern",
        cluster_id="cluster-a",
        episode_id="episode-a",
        episode_boundary_ref="boundary-a",
        episode_slice_ref="slice-a",
        source_ref_id="opaque-source",
        source_generation=1,
        source_range_class="turn-range",
        source_hmac_digest=digest,
        hmac_key_id=key_id,
        projection_version="safe-user-final.v1",
        occurred_at="2026-07-14T10:00:00+08:00",
        scope_applications=[scope],
        source_cursor_from=10,
        source_cursor_to=20,
    )
    assert store.append_evidence(claim)["status"] == "created"
    duplicate = EvidenceClaim(**{**asdict(claim), "claim_id": "claim-2"})
    assert store.append_evidence(duplicate) == {"claim_id": "claim-1", "status": "duplicate"}
    assert "在多个任务" in store.evidence_path("gz1001", "claim-1").read_text(encoding="utf-8")
    assert "raw_chat" not in store.evidence_path("gz1001", "claim-1").read_text(encoding="utf-8")

    # Simulate a crash after the SQLite commit but before the formal resource
    # replace.  Replaying the duplicate source must repair the authoritative
    # claim resource rather than returning early from the DB transaction.
    store.evidence_path("gz1001", "claim-1").unlink()
    replay = EvidenceClaim(**{**asdict(claim), "claim_id": "claim-3"})
    assert store.append_evidence(replay) == {
        "claim_id": "claim-1",
        "status": "duplicate",
    }
    repaired = store.evidence_path("gz1001", "claim-1")
    assert repaired.exists()
    assert "在多个任务" in repaired.read_text(encoding="utf-8")

    resolver = lambda **facts: (
        "pruned"
        if facts
        == {
            "source_ref_id": "opaque-source",
            "source_generation": 1,
            "source_cursor_from": 10,
            "source_cursor_to": 20,
        }
        else "readable"
    )
    original_write_json = store.json_store.write_json
    failed_once = False

    def fail_after_pruned_commit(path: Path, value: object) -> None:
        nonlocal failed_once
        if Path(path) == repaired and not failed_once:
            failed_once = True
            raise OSError("simulated_evidence_materialization_crash")
        original_write_json(path, value)

    monkeypatch.setattr(store.json_store, "write_json", fail_after_pruned_commit)
    with pytest.raises(OSError, match="simulated_evidence_materialization_crash"):
        store.reconcile_evidence_source_availability("gz1001", resolver)

    # SQLite is authoritative: the transition committed even though replacing
    # the formal Evidence JSON failed.  The idempotent replay must repair it.
    assert store.list_evidence("gz1001")[0].source_availability == "pruned"
    assert json.loads(repaired.read_text(encoding="utf-8"))[
        "source_availability"
    ] == "readable"
    monkeypatch.setattr(store.json_store, "write_json", original_write_json)
    retention = store.reconcile_evidence_source_availability(
        "gz1001", resolver
    )
    assert retention == {"checked": 1, "updated": 0}
    retained_claim = store.list_evidence("gz1001")[0]
    assert retained_claim.source_availability == "pruned"
    assert repaired.exists()
    assert json.loads(repaired.read_text(encoding="utf-8"))[
        "source_availability"
    ] == "pruned"


def test_hmac_rotation_rehashes_readable_evidence_and_preserves_pruned_digest(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    directory = GovernedScopeDirectory(paths)
    scope = scope_application(directory, tmp_path)
    store = UserDistillationStore(paths)
    old_key_id, readable_digest = store.source_hmac_digest(
        owner_user_id="gz1001",
        source_ref_id="source-readable",
        source_generation=1,
        cursor_range="1:2",
        projection_digest="projection-readable",
    )
    _, pruned_digest = store.source_hmac_digest(
        owner_user_id="gz1001",
        source_ref_id="source-pruned",
        source_generation=1,
        cursor_range="3:4",
        projection_digest="projection-pruned",
    )

    def claim(
        claim_id: str,
        anchor: str,
        source_ref: str,
        digest: str,
        cursor_from: int,
        cursor_to: int,
        projection_digest: str,
        availability: str,
    ) -> EvidenceClaim:
        return EvidenceClaim(
            claim_id=claim_id,
            owner_user_id="gz1001",
            candidate_anchor=anchor,
            card_type="user_method_playbook",
            safe_summary="工作方法的分类证据。",
            evidence_mode="demonstrated_workflow",
                claim_basis="observed_pattern",
                cluster_id=f"cluster-{claim_id}",
                episode_id=f"episode-{claim_id}",
                episode_boundary_ref=f"boundary-{claim_id}",
                episode_slice_ref=f"slice-{claim_id}",
            source_ref_id=source_ref,
            source_generation=1,
            source_range_class="message_cursor_range",
            source_hmac_digest=digest,
            hmac_key_id=old_key_id,
            projection_version="user-work-anchor.v3",
            occurred_at="2026-07-14T10:00:00+08:00",
            scope_applications=[scope],
            source_availability=availability,
            source_cursor_from=cursor_from,
            source_cursor_to=cursor_to,
            source_projection_digest=projection_digest,
        )

    store.append_evidence(
        claim(
            "claim-readable",
            "readable method",
            "source-readable",
            readable_digest,
            1,
            2,
            "projection-readable",
            "readable",
        )
    )
    store.append_evidence(
        claim(
            "claim-pruned",
            "pruned method",
            "source-pruned",
            pruned_digest,
            3,
            4,
            "projection-pruned",
            "pruned",
        )
    )

    readable_path = store.evidence_path("gz1001", "claim-readable")
    original_write_json = store.json_store.write_json
    failed_once = False

    def fail_after_rehash_commit(path: Path, value: object) -> None:
        nonlocal failed_once
        if Path(path) == readable_path and not failed_once:
            failed_once = True
            raise OSError("simulated_hmac_materialization_crash")
        original_write_json(path, value)

    monkeypatch.setattr(store.json_store, "write_json", fail_after_rehash_commit)
    with pytest.raises(OSError, match="simulated_hmac_materialization_crash"):
        store.rotate_hmac_key("rotation-a")

    committed = {item.claim_id: item for item in store.list_evidence("gz1001")}
    assert committed["claim-readable"].hmac_key_id != old_key_id
    assert old_key_id in readable_path.read_text(encoding="utf-8")

    monkeypatch.setattr(store.json_store, "write_json", original_write_json)
    rotation = store.rotate_hmac_key("rotation-a")
    assert rotation["active_key_id"] != old_key_id
    assert rotation["rehashed_readable_claims"] == 0
    claims = {item.claim_id: item for item in store.list_evidence("gz1001")}
    assert claims["claim-readable"].hmac_key_id == rotation["active_key_id"]
    assert claims["claim-readable"].source_hmac_digest != readable_digest
    assert claims["claim-pruned"].hmac_key_id == old_key_id
    assert claims["claim-pruned"].source_hmac_digest == pruned_digest
    replay = store.rotate_hmac_key("rotation-a")
    assert replay["active_key_id"] == rotation["active_key_id"]
    assert replay["rehashed_readable_claims"] == 0


def test_unbound_prune_guard_loss_at_commit_rolls_back_database_and_cache(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    payload = canonical_json({"expires_at": "2000-01-01T00:00:00+00:00"})
    with sqlite3.connect(store.db_path) as connection:
        connection.execute(
            """
            INSERT INTO candidates(
                candidate_id, owner_user_id, candidate_anchor, card_type,
                state, payload_json, updated_at
            ) VALUES(?,?,?,?,?,?,?)
            """,
            (
                "candidate-expired",
                "gz1001",
                "old candidate",
                "user_method_playbook",
                "unbound_work_candidate",
                payload,
                "2000-01-01T00:00:00+00:00",
            ),
        )
    cache_path = store.cache_root / "candidates" / "candidate-expired.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(payload, encoding="utf-8")
    guard_calls = 0

    def lose_at_commit() -> None:
        nonlocal guard_calls
        guard_calls += 1
        if guard_calls == 5:
            raise LeaseLostError("user_prune_commit_fence_lost")

    with pytest.raises(LeaseLostError, match="user_prune_commit_fence_lost"):
        store.prune_expired_unbound(
            now_value="2026-07-14T00:00:00+00:00",
            execution_guard=lose_at_commit,
        )

    with sqlite3.connect(store.db_path) as connection:
        count = connection.execute(
            "SELECT COUNT(*) FROM candidates WHERE candidate_id='candidate-expired'"
        ).fetchone()[0]
    assert count == 1
    assert cache_path.exists()


def test_evidence_threshold_uses_work_episodes_and_accepts_complete_demonstrated_method(
    tmp_path: Path,
) -> None:
    directory = GovernedScopeDirectory(ContextPaths(tmp_path / "local", tmp_path / "team"))
    scope = scope_application(directory, tmp_path)

    def claim(
        claim_id: str,
        cluster: str,
        mode: str,
        *,
        episode: str | None = None,
        card_type: str = "user_lexicon_entry",
        complete: bool | None = None,
    ) -> EvidenceClaim:
        return EvidenceClaim(
            claim_id=claim_id,
            owner_user_id="gz1001",
            candidate_anchor="心流",
            card_type=card_type,
            safe_summary="心流表示连续推进。",
            evidence_mode=mode,
            claim_basis="observed_pattern",
            cluster_id=cluster,
            episode_id=f"episode-{episode or cluster}",
            episode_boundary_ref=f"boundary-{episode or cluster}",
            episode_slice_ref=f"slice-{episode or cluster}",
            source_ref_id=f"source-{cluster}",
            source_generation=1,
            source_range_class="turn",
            source_hmac_digest=f"hmac-sha256:{claim_id}",
            hmac_key_id="key",
            projection_version="v1",
            occurred_at="2026-07-14T10:00:00+08:00",
            scope_applications=[scope],
            structure_complete=(
                mode == "explicit_owner_statement"
                if complete is None
                else complete
            ),
        )

    assert not evidence_threshold("user_lexicon_entry", [claim("1", "a", "repeated_usage")])
    assert evidence_threshold(
        "user_lexicon_entry",
        [
            claim("1", "same-chat", "repeated_usage", episode="slice-a"),
            claim("2", "same-chat", "repeated_usage", episode="slice-b"),
        ],
    )
    assert not evidence_threshold(
        "user_lexicon_entry",
        [
            claim("1", "surface-a", "repeated_usage", episode="same-work"),
            claim("2", "surface-b", "repeated_usage", episode="same-work"),
        ],
    )
    assert evidence_threshold("user_lexicon_entry", [claim("3", "a", "explicit_owner_statement")])
    incomplete = claim("4", "a", "explicit_owner_statement")
    incomplete.structure_complete = False
    assert not evidence_threshold("user_lexicon_entry", [incomplete])
    assert evidence_threshold(
        "user_method_playbook",
        [
            claim(
                "5",
                "method-chat",
                "demonstrated_workflow",
                card_type="user_method_playbook",
                complete=True,
            )
        ],
    )
    assert not evidence_threshold(
        "user_method_playbook",
        [
            claim(
                "6",
                "method-chat",
                "repeated_usage",
                card_type="user_method_playbook",
                complete=False,
            )
        ],
    )
    assert not evidence_threshold(
        "user_collaboration_protocol",
        [
            claim(
                "7",
                "protocol-chat",
                "repeated_usage",
                episode="pause-once",
                card_type="user_collaboration_protocol",
                complete=False,
            )
        ],
    )
    assert evidence_threshold(
        "user_collaboration_protocol",
        [
            claim(
                "7",
                "protocol-chat",
                "repeated_usage",
                episode="pause-once",
                card_type="user_collaboration_protocol",
                complete=False,
            ),
            claim(
                "8",
                "protocol-chat",
                "repeated_usage",
                episode="align-later",
                card_type="user_collaboration_protocol",
                complete=False,
            ),
        ],
    )


def test_owner_authored_material_reaches_only_local_llm_projection_not_proposal(
    tmp_path: Path,
) -> None:
    sentinel = "OWNER_AUTHORED_PRIVATE_DOCUMENT_SENTINEL"
    projection = {
        "projection_digest": sha256_text("owner-authored-projection"),
        "text": "我会先调研，再验证关键假设。",
        "occurred_at": "2026-07-14T10:00:00+08:00",
        "artifact_candidate_refs": [
            {
                "artifact_candidate_ref": "artifact-candidate-method-doc",
                "safe_excerpt": f"# 方法文档\n{sentinel}",
                "authorship_basis": (
                    "agent_tool_created_or_modified_under_owner_session"
                ),
            }
        ],
    }
    local_llm_projection = safe_projection_payload(projection)
    assert any(
        sentinel in str(item["text"])
        for item in local_llm_projection["safe_slices"]
    )

    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    claim = replay_test_claim(
        store,
        claim_id="claim-owner-authored-proposal",
        summary="owner 展示了可复用方法。",
    )
    card = replay_test_card(
        local_resource_id="lcard-owner-authored-proposal",
        claim_id=claim.claim_id,
        body_marker="只保留治理后的安全人物知识。",
    )
    proposal = build_proposal(
        card,
        local_revision=1,
        processing_unit_id="processing-owner-authored-proposal",
        endpoint_id="device-a",
        evidence=[claim],
    )
    serialized = canonical_json(proposal)

    assert sentinel not in serialized
    assert "safe_excerpt" not in serialized
    assert "artifact_candidate_refs" not in serialized


def test_budget_reservation_is_atomic_under_concurrency(tmp_path: Path) -> None:
    store = UserDistillationStore(ContextPaths(tmp_path / "local", tmp_path / "team"))

    def reserve(index: int) -> str:
        try:
            store.reserve_budget(
                "gz1001",
                "triage",
                f"reservation-{index}",
                "concurrent-cycle",
                100,
                50,
                max_calls_per_day=3,
                max_input_tokens_per_day=300,
                max_output_tokens_per_day=150,
                max_calls_per_cycle=3,
                max_input_tokens_per_cycle=300,
                max_output_tokens_per_cycle=150,
                budget_enabled=True,
            )
            return "reserved"
        except UserDistillationBudgetExceeded:
            return "deferred"

    with ThreadPoolExecutor(max_workers=8) as executor:
        results = list(executor.map(reserve, range(10)))
    assert results.count("reserved") == 3
    assert results.count("deferred") == 7


def test_owner_command_status_and_terminal_receipt_are_distinct_and_idempotent(tmp_path: Path) -> None:
    store = UserDistillationStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    body = {
        "command_id": "command-1",
        "operation": "confirm",
        "owner_user_id": "gz1001",
        "endpoint_id": "device-a",
        "target_resource_ref": {
            "identity_kind": "local_generated_asset",
            "local_resource_id": "lcard-1",
        },
        "requested_resource_type": "",
        "expected_revision": 1,
        "expected_content_hash": sha256_text("content"),
        "expected_head_generation": 1,
        "expected_lifecycle_epoch": 1,
        "scope_ref": "",
        "expected_acl_version": 0,
        "expected_scope_lifecycle_epoch": 0,
        "structured_patch_or_owner_text": "",
        "evidence_claim_ids": [],
        "expected_ledger_revisions": [],
        "affected_card_controls": [],
        "component_control": {},
        "card_evidence_mode": "detach_only",
        "created_at": "2026-07-14T10:00:00+08:00",
    }
    command_hash = sha256_text(canonical_json(body))
    command = OwnerKnowledgeCommand(command_payload_hash=command_hash, **body)
    assert store.submit_owner_command(command)["phase"] == "submitted"
    assert store.submit_owner_command(command)["idempotent"] is True
    status = store.set_command_status("command-1", 1, "queued")
    assert status["phase"] == "queued"
    assert not (store.receipt_root / "command-1.json").exists()
    receipt = store.complete_owner_command("command-1", {"outcome": "completed", "action": "confirm"})
    assert receipt["outcome"] == "completed"
    assert not (store.command_status_root / "command-1.json").exists()
    assert store.complete_owner_command("command-1", {"outcome": "completed", "action": "confirm", "completed_at": receipt["completed_at"]}) == receipt


def test_crash_replay_payloads_are_compacted_at_terminal_and_retention(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(ContextPaths(tmp_path / "local", tmp_path / "team"))
    sentinel = "PRIVATE_DEEP_CARD_BODY_MUST_EXPIRE"
    store.begin_processing_unit(
        "processing-retention",
        owner_user_id="gz1001",
        projection_digest="sha256:projection",
    )
    store.advance_processing_unit(
        "processing-retention",
        "deep_recorded",
        {"deep_cards": [{"content_body": sentinel}]},
    )
    effect = store.record_llm_effect(
        operation_key="gz1001:admission:retention",
        owner_user_id="gz1001",
        operation="admission_batch",
        reservation_id="reservation-retention",
        input_tokens=10,
        output_tokens=10,
        result={"decisions": [{"private_model_echo": sentinel}]},
        processing_unit_ids=["processing-retention"],
    )
    old = (datetime.now(timezone.utc) - timedelta(days=15)).isoformat(
        timespec="seconds"
    )
    with sqlite3.connect(store.db_path) as connection:
        connection.execute(
            "UPDATE processing_journal SET updated_at=? WHERE processing_unit_id=?",
            (old, "processing-retention"),
        )
        connection.execute(
            "UPDATE llm_effects SET created_at=? WHERE operation_key=?",
            (old, "gz1001:admission:retention"),
        )

    pruned = store.prune_replay_payloads(now=datetime.now(timezone.utc))

    assert pruned["cancelled_processing_units"] == 1
    assert pruned["compacted_llm_effects"] == 1
    journal = store.get_processing_unit("processing-retention")
    assert journal is not None
    assert journal["stage"] == "cancelled"
    assert "deep_cards" not in journal["payload"]
    compacted = store.get_llm_effect("gz1001:admission:retention")
    assert compacted is not None
    assert compacted["result_hash"] == effect["result_hash"]
    assert compacted["payload_state"] == "compacted"
    assert compacted["result"] == {}
    assert sentinel.encode() not in store.db_path.read_bytes()


def test_delete_evidence_cancels_exact_replay_relations_and_securely_erases_sqlite(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    processing_unit_id = "processing-delete-evidence"
    claim_id = "claim-delete-evidence"
    local_resource_id = "lcard-delete-evidence"
    sentinel = "PRIVATE_DELETE_EVIDENCE_REPLAY_SENTINEL"
    store.begin_processing_unit(
        processing_unit_id,
        owner_user_id="gz1001",
        projection_digest="projection-delete-evidence",
    )
    claim = replay_test_claim(store, claim_id=claim_id, summary=sentinel)
    store.append_evidence(claim, processing_unit_id=processing_unit_id)
    store.upsert_candidate(
        {
            "candidate_id": "candidate-delete-evidence",
            "owner_user_id": "gz1001",
            "candidate_anchor": claim.candidate_anchor,
            "card_type": claim.card_type,
            "state": "formalizing",
            "evidence_refs": [claim_id],
            "semantic_replay_copy": sentinel,
        },
        processing_unit_id=processing_unit_id,
    )
    card = replay_test_card(
        local_resource_id=local_resource_id,
        claim_id=claim_id,
        body_marker=sentinel,
    )
    store.advance_processing_unit(
        processing_unit_id,
        "deep_recorded",
        {"deep_cards": [{"content_body": sentinel}]},
        relation_refs={"local_resource": [local_resource_id]},
    )
    effect = store.record_llm_effect(
        operation_key="delete-evidence-admission-effect",
        owner_user_id="gz1001",
        operation="admission_batch",
        reservation_id="delete-evidence-reservation",
        input_tokens=10,
        output_tokens=10,
        result={"decisions": [{"private_model_echo": sentinel}]},
        processing_unit_ids=[processing_unit_id],
    )
    card_control = store.record_card_control(
        card,
        1,
        card.content_hash,
    )
    evidence_control = store.get_evidence_control("gz1001", claim_id)
    assert evidence_control is not None
    command_hash = submit_delete_evidence_command(
        store,
        command_id="command-delete-evidence-replay",
        claim_id=claim_id,
        ledger_revision=int(evidence_control["ledger_revision"]),
        card_control=card_control,
    )

    result = store.delete_evidence_claims(
        command_id="command-delete-evidence-replay",
        command_payload_hash=command_hash,
        owner_user_id="gz1001",
        claim_ids=[claim_id],
        expected_ledger_revisions=[int(evidence_control["ledger_revision"])],
        expected_card_controls=[
            {
                "local_resource_id": local_resource_id,
                "exact_local_revision": int(card_control["local_revision"]),
                "exact_local_content_hash": str(card_control["local_content_hash"]),
                "expected_local_control_revision": int(
                    card_control["control_revision"]
                ),
                "expected_local_head_generation": int(
                    card_control["head_generation"]
                ),
                "expected_local_lifecycle_epoch": int(
                    card_control["lifecycle_epoch"]
                ),
            }
        ],
    )

    assert result["removed_candidate_ids"] == ["candidate-delete-evidence"]
    assert store.get_candidate("candidate-delete-evidence") is None
    journal = store.get_processing_unit(processing_unit_id)
    assert journal is not None
    assert journal["stage"] == "cancelled"
    assert journal["payload"]["reason"] == "owner_evidence_deleted"
    compacted = store.get_llm_effect("delete-evidence-admission-effect")
    assert compacted is not None
    assert compacted["result_hash"] == effect["result_hash"]
    assert compacted["payload_state"] == "compacted"
    assert compacted["result"] == {}
    with pytest.raises(
        UserDistillationConflict,
        match="user_processing_unit_not_active",
    ):
        store.record_llm_effect(
            operation_key="late-delete-evidence-effect",
            owner_user_id="gz1001",
            operation="admission_batch",
            reservation_id="late-delete-evidence-reservation",
            input_tokens=10,
            output_tokens=10,
            result={"decisions": [{"private_model_echo": sentinel}]},
            processing_unit_ids=[processing_unit_id],
        )
    assert store.get_llm_effect("late-delete-evidence-effect") is None
    assert {
        (item["relation_kind"], item["relation_id"])
        for item in store.list_processing_relations(processing_unit_id)
    } >= {
        ("evidence_claim", claim_id),
        ("local_resource", local_resource_id),
        ("candidate", "candidate-delete-evidence"),
    }
    evidence_payload = json.loads(
        store.evidence_path("gz1001", claim_id).read_text(encoding="utf-8")
    )
    assert evidence_payload["semantic_content_deleted"] is True
    assert sentinel.encode() not in sqlite_family_bytes(store.db_path)


def test_card_delete_and_owner_redaction_cancel_only_exact_related_replay(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    claim = replay_test_claim(
        store,
        claim_id="claim-card-delete",
        summary="卡片删除的非敏感证据。",
    )
    store.append_evidence(claim)
    card = replay_test_card(
        local_resource_id="lcard-delete-replay",
        claim_id=claim.claim_id,
        body_marker="卡片正文。",
    )
    card_control = store.record_card_control(card, 1, card.content_hash)

    delete_sentinel = "PRIVATE_CARD_DELETE_REPLAY_SENTINEL"
    store.begin_processing_unit(
        "processing-card-delete",
        owner_user_id="gz1001",
        projection_digest="projection-card-delete",
    )
    store.advance_processing_unit(
        "processing-card-delete",
        "deep_recorded",
        {"deep_cards": [{"content_body": delete_sentinel}]},
        relation_refs={"local_resource": [card.local_resource_id]},
    )
    store.record_llm_effect(
        operation_key="card-delete-effect",
        owner_user_id="gz1001",
        operation="admission_batch",
        reservation_id="card-delete-reservation",
        input_tokens=10,
        output_tokens=10,
        result={"decisions": [{"private_model_echo": delete_sentinel}]},
        processing_unit_ids=["processing-card-delete"],
    )
    store.tombstone_card_control(
        command_id="command-card-delete",
        command_payload_hash=sha256_text("command-card-delete"),
        owner_user_id="gz1001",
        local_resource_id=card.local_resource_id,
        exact_revision=1,
        exact_content_hash=card.content_hash,
        expected_head_generation=int(card_control["head_generation"]),
        expected_lifecycle_epoch=int(card_control["lifecycle_epoch"]),
        applied_head_generation=int(card_control["head_generation"]) + 1,
        applied_lifecycle_epoch=int(card_control["lifecycle_epoch"]) + 1,
        card_evidence_mode="detach_only",
    )
    assert store.get_processing_unit("processing-card-delete")["stage"] == "cancelled"
    assert store.get_llm_effect("card-delete-effect")["payload_state"] == "compacted"

    redaction_sentinel = "PRIVATE_OWNER_COMMAND_REDACTION_SENTINEL"
    store.begin_processing_unit(
        "processing-owner-redaction",
        owner_user_id="gz1001",
        projection_digest="projection-owner-redaction",
    )
    store.advance_processing_unit(
        "processing-owner-redaction",
        "deep_recorded",
        {"deep_cards": [{"content_body": redaction_sentinel}]},
        relation_refs={"local_resource": [card.local_resource_id]},
    )
    store.record_llm_effect(
        operation_key="owner-redaction-effect",
        owner_user_id="gz1001",
        operation="admission_batch",
        reservation_id="owner-redaction-reservation",
        input_tokens=10,
        output_tokens=10,
        result={"decisions": [{"private_model_echo": redaction_sentinel}]},
        processing_unit_ids=["processing-owner-redaction"],
    )
    command_body = {
        "command_id": "command-owner-redaction",
        "operation": "correct",
        "owner_user_id": "gz1001",
        "endpoint_id": "device-a",
        "target_resource_ref": {
            "identity_kind": "local_generated_asset",
            "local_resource_id": card.local_resource_id,
        },
        "requested_resource_type": "",
        "expected_revision": 1,
        "expected_content_hash": card.content_hash,
        "expected_head_generation": 1,
        "expected_lifecycle_epoch": 1,
        "scope_ref": "",
        "expected_acl_version": 0,
        "expected_scope_lifecycle_epoch": 0,
        "structured_patch_or_owner_text": redaction_sentinel,
        "evidence_claim_ids": [],
        "expected_ledger_revisions": [],
        "affected_card_controls": [],
        "component_control": {},
        "card_evidence_mode": "detach_only",
        "created_at": "2026-07-14T10:00:00+08:00",
    }
    command_hash = sha256_text(canonical_json(command_body))
    store.submit_owner_command(
        OwnerKnowledgeCommand(
            command_payload_hash=command_hash,
            **command_body,
        )
    )

    redacted = store.redact_owner_commands_for_local_resource(
        "gz1001",
        card.local_resource_id,
        excluding_command_id="",
    )

    assert redacted["redacted_command_ids"] == ["command-owner-redaction"]
    assert (
        store.get_processing_unit("processing-owner-redaction")["stage"]
        == "cancelled"
    )
    assert (
        store.get_llm_effect("owner-redaction-effect")["payload_state"]
        == "compacted"
    )
    stored_command = store.get_owner_command("command-owner-redaction")
    assert stored_command is not None
    assert stored_command["payload"]["structured_patch_or_owner_text"] == ""
    assert delete_sentinel.encode() not in sqlite_family_bytes(store.db_path)
    assert redaction_sentinel.encode() not in sqlite_family_bytes(store.db_path)


def test_purge_waits_for_processing_card_commit_then_prevents_revival(
    tmp_path: Path,
) -> None:
    store = UserDistillationStore(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    )
    processing_unit_id = "processing-purge-race"
    claim_id = "claim-purge-race"
    local_resource_id = "lcard-purge-race"
    sentinel = "PRIVATE_PURGE_RACE_REPLAY_SENTINEL"
    store.begin_processing_unit(
        processing_unit_id,
        owner_user_id="gz1001",
        projection_digest="projection-purge-race",
    )
    store.append_evidence(
        replay_test_claim(store, claim_id=claim_id, summary="竞态证据。"),
        processing_unit_id=processing_unit_id,
    )
    card = replay_test_card(
        local_resource_id=local_resource_id,
        claim_id=claim_id,
        body_marker="竞态卡片正文。",
    )
    store.advance_processing_unit(
        processing_unit_id,
        "deep_recorded",
        {"deep_cards": [{"content_body": sentinel}]},
        relation_refs={"local_resource": [local_resource_id]},
    )
    store.record_llm_effect(
        operation_key="purge-race-effect",
        owner_user_id="gz1001",
        operation="admission_batch",
        reservation_id="purge-race-reservation",
        input_tokens=10,
        output_tokens=10,
        result={"decisions": [{"private_model_echo": sentinel}]},
        processing_unit_ids=[processing_unit_id],
    )
    append_started = Event()
    release_append = Event()

    def append_effect() -> dict[str, object]:
        append_started.set()
        assert release_append.wait(timeout=10)
        return {
            "local_resource_id": local_resource_id,
            "local_revision": 1,
            "local_content_hash": card.content_hash,
        }

    with ThreadPoolExecutor(max_workers=2) as executor:
        commit_future = executor.submit(
            store.commit_processing_card_effect,
            processing_unit_id=processing_unit_id,
            card=card,
            append_effect=append_effect,
        )
        assert append_started.wait(timeout=10)
        purge_future = executor.submit(
            store.purge_evidence_from_directive,
            command_id="central-purge-race",
            directive_digest=sha256_text("central-purge-race"),
            owner_user_id="gz1001",
            claim_ids=[claim_id],
        )
        assert not purge_future.done()
        release_append.set()
        committed = commit_future.result(timeout=10)
        purged = purge_future.result(timeout=10)

    assert committed["card_control"]["local_resource_id"] == local_resource_id
    assert purged["affected_local_resource_ids"] == [local_resource_id]
    assert store.get_processing_unit(processing_unit_id)["stage"] == "cancelled"
    assert store.get_llm_effect("purge-race-effect")["payload_state"] == "compacted"
    assert store.get_card_control(local_resource_id)["maintenance_state"] == "needs_refresh"
    with pytest.raises(
        UserDistillationConflict,
        match="user_processing_unit_not_active",
    ):
        store.commit_processing_card_effect(
            processing_unit_id=processing_unit_id,
            card=card,
            append_effect=lambda: pytest.fail(
                "cancelled processing must not append another card revision"
            ),
        )
    assert sentinel.encode() not in sqlite_family_bytes(store.db_path)


def test_canonical_method_component_target_requires_exact_user_view() -> None:
    result = canonical_safe_method_component_refs(
        [
            {
                "component_ref_id": "slot-plan",
                "artifact_ref": {
                    "identity_kind": "canonical_artifact",
                    "canonical_resource_id": "artifact-plan",
                    "canonical_view_id": "cview-user-plan",
                    "canonical_view_revision": 4,
                    "route_scope": "user_distillation",
                    "governed_scope_ref": "owner-private:gz1001",
                },
                "step_key": "plan",
                "component_role": "learning_plan_template",
                "component_kind": "markdown",
                "expected_canonical_artifact_record_revision": 3,
                "expected_full_content_digest": "sha256:" + "a" * 64,
                "content_strategy": "owner_read_through",
            }
        ]
    )

    assert result[0]["component_target"] == {
        "kind": "canonical_artifact_view",
        "canonical_artifact_resource_id": "artifact-plan",
        "canonical_artifact_view_id": "cview-user-plan",
        "canonical_view_revision": 4,
        "route_scope": "user_distillation",
        "governed_scope_ref": "owner-private:gz1001",
    }
    assert "canonical_resource_id" not in result[0]["component_target"]
