from __future__ import annotations

from pathlib import Path
from typing import Any
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from datetime import datetime, timedelta, timezone
import json
import threading
import time
from collections import Counter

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
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.conversation_runtime import (
    validate_claimed_projection_envelope,
)
from shared_context.plugin.generated_assets import GeneratedProposalOutbox, LocalGeneratedAssetRepository
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.governance_sync import GovernanceSyncService
from shared_context.plugin.llm_budget import (
    LLMDeadlineExceeded,
    LLMQuotaExceeded,
    LLMStartWindowInsufficient,
    LocalLLMBudgetLedger,
    llm_budget_scope,
)
from shared_context.plugin.lease_heartbeat import LeaseLostError
from shared_context.plugin.state import LocalState
from shared_context.plugin.user_distillation.adapters import UserGeneratedAssetAdapter
from shared_context.plugin.plugin_llm import PluginLLMError
from shared_context.plugin.user_distillation.engine import (
    ADMISSION_MAX_ANCHORS_PER_CALL,
    ADMISSION_MAX_INPUT_TOKENS_PER_CALL,
    DEEP_MAX_INPUT_TOKENS_PER_CALL,
    UserDistillationContinuationRequired,
    UserDistillationRouteEngine,
    admission_prompt_candidates,
    classify_user_route_failure,
    deep_output_token_limit,
    engineering_safe_work_slices,
    safe_projection_payload,
    user_card_convergence_semantic_keys,
    user_request_input_limit,
    user_route_failure_detail_code,
)
from shared_context.plugin.user_distillation.admission import (
    build_admission_alias_request,
)
from shared_context.plugin.user_distillation.llm import (
    USER_HISTORY_TRIAGE_SYSTEM_PROMPT,
    UserDistillationLLM,
    admission_schema,
    deep_schema,
    user_distillation_input_token_upper_bound,
    user_distillation_llm_timeout_seconds,
)
from shared_context.plugin.user_distillation.models import ScopeApplication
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
        self.deferrals: list[dict[str, Any]] = []
        self.continuations: list[dict[str, Any]] = []
        self.triage_items: list[dict[str, Any]] = []
        self.triage_commits: list[dict[str, Any]] = []
        self.triage_continuations: list[dict[str, Any]] = []
        self.releases: list[dict[str, Any]] = []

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

    def due_history_triage_work(self, **_value: Any) -> dict[str, Any]:
        count = len(self.triage_items)
        return {
            "status": "due" if count else "idle",
            "due_count": count,
            "pending_count": count,
        }

    def claim_history_triage_batch(
        self,
        **_value: Any,
    ) -> list[dict[str, Any]]:
        values = list(self.triage_items)
        self.triage_items = []
        return values

    def commit_history_triage(self, **_value: Any) -> dict[str, Any]:
        self.triage_commits.append(_value)
        return {
            "status": "relevant",
            "binding_id": _value.get("binding_id", ""),
        }

    def defer_history_triage(self, **_value: Any) -> None:
        return None

    def continue_history_triage(self, **value: Any) -> None:
        self.triage_continuations.append(value)

    def pending_count(self, *_args: Any, **_kwargs: Any) -> int:
        return 0

    def due_projection_work(self, **_value: Any) -> dict[str, Any]:
        return {"status": "idle", "due_count": 0, "pending_count": 0}

    def validate_claimed_projection(
        self,
        projection: dict[str, Any],
        **context: Any,
    ) -> Any:
        context.pop("route_scope")
        return validate_claimed_projection_envelope(projection, **context)

    def commit_processing_unit(self, **value: Any) -> None:
        self.commits.append(value)

    def release_projection_batch(self, **value: Any) -> dict[str, Any]:
        self.releases.append(value)
        return {
            "status": "released",
            "released_count": len(value.get("projections", [])),
        }

    def defer_processing_unit(self, **value: Any) -> None:
        self.deferrals.append(value)

    def continue_processing_unit(self, **value: Any) -> None:
        self.continuations.append(value)

    def suspend_adoption(self, **value: Any) -> dict[str, Any]:
        self.suspensions.append(value)
        return {"status": "suspended", "reason": value["reason"]}

    def source_availability(self, **_value: Any) -> str:
        return "readable"

    def pending_logical_cluster_repairs(
        self,
        **_value: Any,
    ) -> list[dict[str, Any]]:
        return []

    def complete_logical_cluster_repair(self, **_value: Any) -> None:
        return None


class MultiAnchorLLM:
    def __init__(self) -> None:
        self.admission_calls = 0
        self.deep_calls = 0
        self.admission_invocations: list[tuple[str, int]] = []
        self.admission_anchor_counts: list[int] = []
        self.deep_invocations: list[tuple[str, int]] = []
        self.history_triage_calls = 0

    def triage_history_windows(
        self,
        windows: list[dict[str, Any]],
    ) -> list[dict[str, str]]:
        self.history_triage_calls += 1
        return [
            {
                "binding_id": str(item["binding_id"]),
                "preview_digest": str(item["preview_digest"]),
                "decision": "relevant",
                "reason": "owner states a reusable work method",
            }
            for item in windows
        ]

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
        self.admission_anchor_counts.append(
            sum(
                len(projection["safe_slices"])
                for projection in payload["projections"]
            )
        )
        windows = []
        for projection in payload["projections"]:
            anchors = []
            for index, safe_slice in enumerate(projection["safe_slices"]):
                is_unity = "Unity" in safe_slice["text"]
                is_flow = "心流" in safe_slice["text"]
                is_method = is_unity or any(
                    marker in safe_slice["text"]
                    for marker in ("横向比较", "纵向检查", "小实验", "质量门")
                )
                is_lexicon = is_flow or "我说的" in safe_slice["text"]
                card_types = []
                future_use_questions = []
                if is_method:
                    card_types.append("user_method_playbook")
                    future_use_questions.append("他怎样调研、比较并控制实现质量？")
                if is_lexicon:
                    card_types.append("user_lexicon_entry")
                    future_use_questions.append("他使用这个个人术语时具体是什么意思？")
                if not card_types:
                    is_method = True
                    card_types.append("user_method_playbook")
                    future_use_questions.append("他怎样执行并验证这项工作？")
                anchors.append(
                    {
                        "anchor_id": safe_slice["anchor_id"],
                        "safe_slice_ref": safe_slice["slice_ref"],
                        "admission_status": "admitted_work_candidate",
                        "rejection_reason": "none",
                        "work_domain": "technology" if is_unity else "production_collaboration",
                        "candidate_anchor": (
                            "reusable method and owner terminology"
                            if is_method and is_lexicon
                            else "reusable comparison workflow"
                            if is_method
                            else "owner terminology"
                        ),
                        "semantic_match_terms": [
                            "心流" if is_lexicon else "调研比较质量门"
                        ],
                        "claim_basis": "explicit_owner_statement",
                        "reuse_basis": "complete_workflow" if is_method else "personal_meaning",
                        "route_classification": "person_knowledge",
                        "future_use_questions": future_use_questions,
                        "likely_card_types": card_types,
                        "complete_card_types": card_types,
                        "scope_application_candidates": [
                            {
                                "scope_ref": payload["scope_candidates"][projection["projection_ref_id"]][0][
                                    "scope_ref"
                                ],
                                "scope_role": payload["scope_candidates"][projection["projection_ref_id"]][0]["scope_role"],
                                "transfer_basis": payload["scope_candidates"][projection["projection_ref_id"]][0]["transfer_basis"],
                            }
                        ],
                        "missing_admission_evidence": [],
                        "disposition": "deep_extract",
                        "short_reason": "owner-specific reusable work knowledge",
                        "risk_flags": [],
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
                        "admission_alias": admission["admission_alias"],
                        "normalized_candidate": "心流",
                        "title": "心流",
                        "summary": "减少工作中的上下文切换并保持连续推进。",
                        "person_specific_delta": "这里强调跨语境的连续理解和行动路径，而不是普通的专注状态。",
                        "domain_tags": ["连续体验"],
                        "transferable_application_contexts": ["技术文档", "产品页面"],
                        "origin_examples": ["测试项目"],
                        "problem_types": ["理解个人表达"],
                        "question_types": ["interpret_expression"],
                        "future_use_questions": ["他说这里没有心流时具体应该怎样修改？"],
                        "structured_content": {
                            "core_meaning": "减少理解和行动路径中的断点并保持连续推进。",
                            "context_senses": [
                                {
                                    "context": "技术文档",
                                    "meaning": "阅读结构连续且不跳跃。",
                                    "selection_signals": ["讨论章节结构"],
                                    "action_translation": ["重排章节并补足概念前置"],
                                }
                            ],
                            "signals": ["目标连续", "切换较少"],
                            "examples": ["读者不需要反复回看"],
                            "misunderstandings": ["不只是长时间专注"],
                            "boundaries": ["不是长时间不休息"],
                            "action_implications": ["先定位理解路径中的断点"],
                            "clarifying_questions": ["这里指阅读路径还是操作路径？"],
                        },
                        "method_components": [],
                        "relation_refs": [],
                        "claim_basis": admission["claim_basis"],
                        "confidence": 0.9,
                    }
                )
            if "user_method_playbook" in admission["card_types"]:
                cards.append(
                    {
                        "candidate_card_type": "user_method_playbook",
                        "admission_alias": admission["admission_alias"],
                        "normalized_candidate": "unity-quality-workflow",
                        "title": "Unity 功能调研与质量门",
                        "summary": "先调研比较，再以质量门收束实现。",
                        "person_specific_delta": "该方法把调研比较、实现和可验证质量门固定成连续闭环。",
                        "domain_tags": ["技术调研"],
                        "transferable_application_contexts": ["技术功能开发"],
                        "origin_examples": ["Unity"],
                        "problem_types": ["新功能调研实现"],
                        "question_types": ["apply_method"],
                        "future_use_questions": ["他做新技术功能时怎样调研并判断已经做够？"],
                        "structured_content": {
                            "situation": "设计 Unity 功能时。",
                            "applicability": ["存在多个可比较方案"],
                            "non_applicability": ["已经有唯一强制实现"],
                            "steps": ["调研", "横向比较", "实现"],
                            "decision_points": ["比较结果不足时继续调研"],
                            "quality_gates": ["核心路径测试通过"],
                            "failure_modes": ["只看单一方案"],
                            "stopping_conditions": ["质量门通过且没有关键未知"],
                            "ownership_basis": "owner 在完整工作链中实际展示了该顺序和验收方式。",
                        },
                        "method_components": [],
                        "relation_refs": [],
                        "claim_basis": admission["claim_basis"],
                        "confidence": 0.9,
                    }
                )
        return {"cards": cards}


class ConcurrentAdmissionLLM(MultiAnchorLLM):
    def __init__(self) -> None:
        super().__init__()
        self._barrier = threading.Barrier(3)
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0

    def admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        with self._lock:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            self._barrier.wait(timeout=5)
            return super().admission_batch(
                payload,
                max_completion_tokens=max_completion_tokens,
            )
        finally:
            with self._lock:
                self._active -= 1


class ConcurrentDeepLLM(MultiAnchorLLM):
    def __init__(self) -> None:
        super().__init__()
        self._barrier = threading.Barrier(3)
        self._lock = threading.Lock()
        self._active = 0
        self.max_active = 0

    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        with self._lock:
            self._active += 1
            self.max_active = max(self.max_active, self._active)
        try:
            self._barrier.wait(timeout=5)
            return super().deep_extract(
                payload,
                max_completion_tokens=max_completion_tokens,
            )
        finally:
            with self._lock:
                self._active -= 1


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
        existing_by_type = {
            str(item.get("resource_type", "")): item
            for item in payload.get("existing_card_candidates", [])
        }
        for card in result["cards"]:
            existing = existing_by_type.get(
                str(card.get("candidate_card_type", ""))
            )
            if existing:
                card["existing_card_ref_id"] = existing["card_ref_id"]
                card["normalized_candidate"] = existing[
                    "candidate_anchor"
                ]
        return result


class InvalidOptionalRelationLLM(MultiAnchorLLM):
    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        result = super().deep_extract(
            payload,
            max_completion_tokens=max_completion_tokens,
        )
        for card in result["cards"]:
            card["relation_refs"] = [
                {
                    "relation_type": "method_uses_term",
                    "target_ref": "invented-card-ref",
                }
            ]
        return result


class PartialAdmissionOmissionLLM(MultiAnchorLLM):
    def deep_extract(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        result = super().deep_extract(
            payload,
            max_completion_tokens=max_completion_tokens,
        )
        if self.deep_calls == 1 and len(payload["admissions"]) > 1:
            omitted_alias = str(
                payload["admissions"][-1]["admission_alias"]
            )
            result["cards"] = [
                card
                for card in result["cards"]
                if str(card.get("admission_alias", "")) != omitted_alias
            ]
        return result


class ExistingCandidateAggregationLLM(MultiAnchorLLM):
    def __init__(self) -> None:
        super().__init__()
        self.existing_candidate_inputs: list[list[dict[str, Any]]] = []
        self.prior_observations: list[dict[str, Any]] = []

    def deep_extract(self, payload, *, max_completion_tokens):
        self.prior_observations = payload["materials"][0]["prior_observations"]
        return super().deep_extract(payload, max_completion_tokens=max_completion_tokens)

    def admission_batch(
        self,
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        self.admission_calls += 1
        existing = list(payload.get("existing_knowledge_candidates", []))
        self.existing_candidate_inputs.append(existing)
        candidate_ref = (
            str(existing[0]["candidate_ref"])
            if existing
            else ""
        )
        windows: list[dict[str, Any]] = []
        for window in payload["projections"]:
            anchors: list[dict[str, Any]] = []
            for safe_slice in window["safe_slices"]:
                anchors.append(
                    {
                        "anchor_id": safe_slice["anchor_id"],
                        "safe_slice_ref": safe_slice["slice_ref"],
                        "admission_status": "unbound_work_candidate",
                        "rejection_reason": "none",
                        "work_domain": "technology",
                        "candidate_anchor": (
                            "evidence first comparison workflow"
                            if not existing
                            else "research and compare before coding"
                        ),
                        "existing_candidate_ref": candidate_ref,
                        "semantic_match_terms": ["调研", "比较", "编码前形成方案"],
                        "future_use_questions": [
                            "他实现技术功能前怎样形成方案？"
                        ],
                        "likely_card_types": ["user_method_playbook"],
                        "complete_card_types": [],
                        "scope_application_candidates": [
                            {
                                "scope_ref": payload["scope_candidates"][
                                    window["projection_ref_id"]
                                ][0]["scope_ref"],
                                "scope_role": payload["scope_candidates"][window["projection_ref_id"]][0]["scope_role"],
                                "transfer_basis": payload["scope_candidates"][window["projection_ref_id"]][0]["transfer_basis"],
                            }
                        ],
                        "missing_admission_evidence": [
                            "person_difference",
                            "cross_context_value",
                        ],
                        "claim_basis": "demonstrated_workflow",
                        "route_classification": "person_knowledge",
                        "disposition": "accumulate_evidence",
                        "short_reason": "needs repeated observation",
                        "risk_flags": [],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": True,
                            "person_difference": False,
                            "cross_context_value": False,
                            "action_delta": True,
                            "route_non_duplication": True,
                            "useful_structure": True,
                            "transfer_safety": True,
                        },
                    }
                )
            windows.append(
                {
                    "projection_ref_id": window["projection_ref_id"],
                    "anchors": anchors,
                    "window_risk_flags": [],
                }
            )
        return {"windows": windows}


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


def make_engine(
    tmp_path: Path,
    *,
    crash: bool = False,
    project_scope: bool = True,
):
    state = LocalState(tmp_path / "local", tmp_path / "team")
    identity = state.register_identity("gz1270")
    workspace_root = tmp_path / "workspace"
    workspace_root.mkdir()
    workspace = state.enable_workspace(workspace_root)
    scope_directory = GovernedScopeDirectory(state.paths)
    if project_scope:
        GovernedScopeProjector(scope_directory).project_project_record(
            ProjectRecord(
                project_id="project-user-distillation",
                display_name="User Distillation Test Project",
                workspace_ids=[workspace.workspace_id],
                created_by=identity.user_id,
                maintainers=[ProjectMaintainer(user_id=identity.user_id)],
                access_principals=[f"team:{identity.team_id}"],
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


def projection(identity: Any, workspace: Any) -> dict[str, Any]:
    text = (
        "在协作中我说“心流”是减少切换。"
        "做 Unity 功能时我先调研，再比较方案，并设质量门。"
        "我周末会处理家庭关系。"
    )
    return {
        "processing_unit_id": "processing-unit-a",
        "lease_token": "lease-a",
        "lease_expires_at_epoch": 4_102_444_800,
        "source_ref_id": "opaque-source-a",
        "source_generation": 1,
        "source_range_class": "message_cursor_range",
        "cursor_range": "1:3",
        "cluster_id": "logical-conversation-cluster_00000000000000000000",
        "cluster_alias_refs": [],
        "projection_digest": sha256_text("projection-a"),
        "content_digest": sha256_text(text),
        "projection_version": "user-work-anchor.v3",
        "text": text,
        "actor_user_id": identity.user_id,
        "speaker_role": "user",
        "attribution_status": "authenticated_owner",
        "authenticated_endpoint_id": identity.local_device_id,
        "quoted_or_forwarded": False,
        "occurred_at": "2026-07-16T00:00:00+00:00",
        "coverage": {
            "workspace_id": workspace.workspace_id,
            "adoption_epoch": 1,
            "source_ref_is_opaque": True,
            "opaque_source_only": True,
        },
        "message_count": 1,
        "explicit_owner_statement": True,
        "owner_authored": False,
        "artifact_candidate_refs": [],
        "governance_slice_id": "window-governance-slice-a",
        "origin_window_id_hash": "detached-window-a",
        "activity_generation": 0,
        "cursor_upper_bound": 3,
        "work_episode_ref": "work-episode-a",
    }


def numbered_projection(identity: Any, workspace: Any, index: int) -> dict[str, Any]:
    value = projection(identity, workspace)
    value.update(
        {
            "processing_unit_id": f"processing-unit-{index}",
            "lease_token": f"lease-{index}",
            "source_ref_id": f"opaque-source-{index}",
            "cluster_id": (
                f"logical-conversation-cluster_{index:020d}"
            ),
            "projection_digest": sha256_text(f"projection-{index}"),
            "governance_slice_id": (
                f"window-governance-slice-{index}"
            ),
            "origin_window_id_hash": f"detached-window-{index}",
            "work_episode_ref": f"work-episode-{index}",
        }
    )
    return value


def test_user_route_rejects_removed_owner_final_projection(tmp_path: Path) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = projection(identity, workspace)
    value["projection_version"] = "owner-final.v1"

    with pytest.raises(
        ValueError,
        match="claimed_projection_version_mismatch",
    ):
        engine._validate_projection(
            value,
            AuthenticatedPrincipal.from_identity(identity),
            workspace,
        )


@pytest.mark.parametrize(
    "invalid_field",
    [
        "workspace_id",
        "authenticated_endpoint_id",
        "cursor_range",
        "source_generation",
        "projection_version",
    ],
)
def test_user_projection_envelope_fails_before_any_processing_side_effect(
    tmp_path: Path,
    invalid_field: str,
) -> None:
    engine, repository, runtime, llm, identity, workspace = make_engine(tmp_path)
    value = projection(identity, workspace)
    if invalid_field == "workspace_id":
        value["coverage"] = {
            **value["coverage"],
            "workspace_id": "workspace-other",
        }
    elif invalid_field == "authenticated_endpoint_id":
        value[invalid_field] = "device-other"
    elif invalid_field == "cursor_range":
        value[invalid_field] = "missing-range"
    elif invalid_field == "source_generation":
        value[invalid_field] = 0
    else:
        value[invalid_field] = "user-work-anchor.invalid"

    with pytest.raises(ValueError, match="claimed_projection_"):
        engine.process_projection(
            value,
            principal=AuthenticatedPrincipal.from_identity(identity),
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id=f"invalid-envelope-{invalid_field}",
        )

    assert engine.store.get_processing_unit(value["processing_unit_id"]) is None
    assert runtime.commits == []
    assert llm.admission_calls == 0
    assert llm.deep_calls == 0
    assert repository.list_assets("user_distillation") == []


def test_missing_governed_scope_defers_without_calling_llm(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(tmp_path)
    with pytest.raises(
        GovernanceAuthorizationError,
        match="governed_scope_candidates_unavailable",
    ):
        engine._single_admissions(
            projection(identity, workspace),
            [],
            identity.user_id,
            "processing-unbound-scope",
            "cycle-unbound-scope",
        )
    assert llm.admission_calls == 0
    assert llm.deep_calls == 0


def test_user_distillation_llm_uses_independent_background_timeout(
    monkeypatch,
) -> None:
    monkeypatch.delenv(
        "SHARED_CONTEXT_USER_DISTILLATION_LLM_TIMEOUT_SECONDS",
        raising=False,
    )
    assert user_distillation_llm_timeout_seconds(8) == 180.0
    assert user_distillation_llm_timeout_seconds(180) == 180.0

    monkeypatch.setenv(
        "SHARED_CONTEXT_USER_DISTILLATION_LLM_TIMEOUT_SECONDS",
        "45",
    )
    assert user_distillation_llm_timeout_seconds(8) == 45.0
    monkeypatch.setenv(
        "SHARED_CONTEXT_USER_DISTILLATION_LLM_TIMEOUT_SECONDS",
        "invalid",
    )
    assert user_distillation_llm_timeout_seconds(8) == 180.0


def test_admission_strict_schema_closes_issued_short_aliases(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 901)
    value["text"] = "我做 Unity 功能前会先调研比较，再设置质量门。"
    captured: list[dict[str, Any]] = []
    original = llm.admission_batch

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        captured.append(deepcopy(payload))
        return original(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.admission_batch = capture  # type: ignore[method-assign]

    prepared = engine._prepare_batch_admissions(
        [value],
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="alias-repair-cycle",
    )

    assert prepared[value["projection_digest"]][0].anchor_id.startswith(
        "anchor_"
    )
    primary_json = json.dumps(captured[0], ensure_ascii=False)
    assert value["projection_digest"] not in primary_json
    assert (
        prepared[value["projection_digest"]][0].safe_slice_ref
        not in primary_json
    )
    assert prepared[value["projection_digest"]][0].anchor_id not in primary_json
    schema = admission_schema()
    window = schema["properties"]["windows"]["items"]
    anchor = window["properties"]["anchors"]["items"]
    assert window["properties"]["projection_ref_id"] == {"type": "string"}
    assert anchor["properties"]["anchor_id"] == {"type": "string"}
    assert anchor["properties"]["safe_slice_ref"] == {"type": "string"}
    assert schema["additionalProperties"] is False


def test_deep_strict_schema_receives_and_pins_claim_basis(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 902)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="deep-strict-admission-cycle",
    )
    captured: list[dict[str, Any]] = []
    original = llm.deep_extract

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        captured.append(deepcopy(payload))
        return original(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.deep_extract = capture  # type: ignore[method-assign]
    engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="deep-strict-cycle",
        prepared_decisions=prepared[value["projection_digest"]],
    )

    admission = captured[0]["admissions"][0]
    assert admission["claim_basis"]
    assert admission["admission_alias"] == "d1"
    assert "anchor_id" not in admission
    assert "admission_ref_id" not in admission
    assert "safe_slice_ref" not in admission
    schema = deep_schema()
    card = schema["properties"]["cards"]["items"]
    assert admission["claim_basis"] in card["properties"][
        "claim_basis"
    ]["enum"]
    assert card["properties"]["admission_alias"] == {"type": "string"}
    assert "candidate_anchor_id" not in card["properties"]
    assert "admission_ref_id" not in card["properties"]


def test_codex_attachment_titles_and_image_wrappers_never_reach_triage() -> None:
    text = """# Files mentioned by the user:
## routes: D:/work/routes/
## route-user-distillation.md: D:/work/routes/route-user-distillation.md
## codex-clipboard-a.png: C:/Temp/codex-clipboard-a.png
![clipboard](C:/Temp/codex-clipboard-a.png)
<<ImageDisplayed>>
## My request for Codex:
我实现 Unity 功能前会先调研，再横向比较方案。"""

    slices = engineering_safe_work_slices(text)

    assert [item["text"] for item in slices] == [
        "OWNER_EVIDENCE: 我实现 Unity 功能前会先调研，再横向比较方案。"
    ]
    assert engineering_safe_work_slices(
        "# Files mentioned by the user:\n[Image #1]\n## My request for Codex:"
    ) == []


def test_batching_preserves_one_anchor_per_owner_turn_and_binds_only_preceding_context() -> None:
    projected_messages = [
        {
            "cursor": 1,
            "role": "user",
            "evidence_role": "owner_statement",
            "text": "Agent 选题要通用，但也必须能具体落地。",
        },
        {
            "cursor": 2,
            "role": "assistant",
            "evidence_role": "context_only",
            "text": "你是希望同事不要手工维护吗？",
        },
        {
            "cursor": 3,
            "role": "user",
            "evidence_role": "owner_statement",
            "text": "对，提取应该无感，使用时再主动选择。",
        },
        {
            "cursor": 4,
            "role": "user",
            "evidence_role": "owner_statement",
            "text": "不能默认用于工作进度或产出评估。",
        },
        {
            "cursor": 5,
            "role": "assistant",
            "evidence_role": "context_only",
            "text": "我会把它写成绩效边界。",
        },
    ]

    slices = engineering_safe_work_slices(
        "\n".join(
            item["text"]
            for item in projected_messages
            if item["evidence_role"] == "owner_statement"
        ),
        projected_messages=projected_messages,
    )

    assert len(slices) == 3
    assert slices[0]["text"] == (
        "OWNER_EVIDENCE: Agent 选题要通用，但也必须能具体落地。"
    )
    assert slices[1]["text"] == (
        "CONTEXT_ONLY_ASSISTANT: 你是希望同事不要手工维护吗？\n"
        "OWNER_EVIDENCE: 对，提取应该无感，使用时再主动选择。"
    )
    assert slices[2]["text"] == (
        "OWNER_EVIDENCE: 不能默认用于工作进度或产出评估。"
    )
    assert len(
        engineering_safe_work_slices(
            "先调研。再比较。最后设置质量门。"
        )
    ) == 3

    rejected_owner_boundary = engineering_safe_work_slices(
        "我周末喜欢散步和做饭。\n做功能前我会先比较方案。",
        projected_messages=[
            {
                "cursor": 1,
                "role": "assistant",
                "evidence_role": "context_only",
                "text": "你平时休息时喜欢做什么？",
            },
            {
                "cursor": 2,
                "role": "user",
                "evidence_role": "owner_statement",
                "text": "我周末喜欢散步和做饭。",
            },
            {
                "cursor": 3,
                "role": "assistant",
                "evidence_role": "context_only",
                "text": "那工作中的方案选择呢？",
            },
            {
                "cursor": 4,
                "role": "user",
                "evidence_role": "owner_statement",
                "text": "做功能前我会先比较方案。",
            },
        ],
    )
    assert len(rejected_owner_boundary) == 1
    assert rejected_owner_boundary[0]["text"] == (
        "CONTEXT_ONLY_ASSISTANT: 那工作中的方案选择呢？\n"
        "OWNER_EVIDENCE: 做功能前我会先比较方案。"
    )

    long_owner_turn = "我做技术方案时" + "会补证据、比较取舍并检查质量门，" * 90
    long_turn_slices = engineering_safe_work_slices(
        long_owner_turn,
        projected_messages=[
            {
                "cursor": 1,
                "role": "user",
                "evidence_role": "owner_statement",
                "text": long_owner_turn,
            }
        ],
    )
    assert len(long_turn_slices) == 1
    assert long_turn_slices[0]["text"].count("OWNER_EVIDENCE:") == 1


@pytest.mark.parametrize(
    "text",
    [
        "好你继续",
        "误触断开了，你继续",
        "我又重新测试了一次，你看看",
    ],
)
def test_automatic_history_drops_transient_interactions(text: str) -> None:
    assert engineering_safe_work_slices(
        text,
        projected_messages=[
            {
                "cursor": 1,
                "role": "user",
                "evidence_role": "owner_statement",
                "text": text,
            }
        ],
    ) == []


@pytest.mark.parametrize(
    "text",
    [
        "先提交，然后我继续测。",
        "修改以后先别继续，我测试通过再开发下一步。",
        "先横向比较三个方案，再做一个小实验。",
        "这次分享稿只是一次交付，但我每次都会先抽原则，再用反例检查误读。",
        "教程里说直接实现，但我会先做小实验再决定技术框架。",
    ],
)
def test_automatic_history_keeps_implicit_owner_workflows_without_fixed_vocabulary(
    text: str,
) -> None:
    slices = engineering_safe_work_slices(
        text,
        projected_messages=[
            {
                "cursor": 1,
                "role": "user",
                "evidence_role": "owner_statement",
                "text": text,
            }
        ],
    )

    assert len(slices) == 1
    assert text in slices[0]["text"]


def test_automatic_history_keeps_reusable_owner_reasoning() -> None:
    slices = engineering_safe_work_slices(
        "不要按每条消息运行治理；我的原则是先用摘要预筛，再处理长期有用的方法。",
        projected_messages=[
            {
                "cursor": 1,
                "role": "user",
                "evidence_role": "owner_statement",
                "text": (
                    "不要按每条消息运行治理；我的原则是先用摘要预筛，"
                    "再处理长期有用的方法。"
                ),
            }
        ],
    )

    assert len(slices) == 1
    assert "我的原则" in slices[0]["text"]


def test_user_history_triage_contract_is_closed() -> None:
    captured: list[tuple[str, int]] = []

    def callable(task: str, payload: dict[str, Any], limit: int):
        captured.append((task, limit))
        return {
            "results": [
                {
                    "binding_id": item["binding_id"],
                    "preview_digest": item["preview_digest"],
                    "decision": "rejected",
                    "reason": "only transient project execution",
                }
                for item in payload["windows"]
            ]
        }

    llm = UserDistillationLLM(callable=callable)
    result = llm.triage_history_windows(
        [
            {
                "binding_id": "binding-a",
                "preview_digest": "sha256:preview-a",
                "preview": {"native_summaries": []},
            }
        ]
    )

    assert captured == [("triage_owner_work_knowledge_history.v1", 420)]
    assert result[0]["decision"] == "rejected"


def test_user_history_triage_prompt_keeps_unspoken_owner_patterns_recallable() -> None:
    assert "明确自述不是必要条件" in USER_HISTORY_TRIAGE_SYSTEM_PROMPT
    assert "至少返回 uncertain" in USER_HISTORY_TRIAGE_SYSTEM_PROMPT
    assert "不要要求出现‘原则、方法、我一般、我通常’" in USER_HISTORY_TRIAGE_SYSTEM_PROMPT
    assert "assistant/tool 单方面行为" in USER_HISTORY_TRIAGE_SYSTEM_PROMPT


def test_user_route_drains_history_triage_before_projection_admission(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    runtime.triage_items = [
        {
            "binding_id": "binding-a",
            "preview_digest": "sha256:preview-a",
            "preview": {"native_summaries": []},
            "lease_token": "lease-a",
        }
    ]

    result = engine.drain_due_work(
        identity,
        workspace,
        LocalPolicies(upload_enabled=False, distill_enabled=True),
    )

    assert llm.history_triage_calls == 1
    assert len(runtime.triage_commits) == 1
    assert result["history_triage"]["status"] == "ok"
    assert result["processed"] == []


def test_safe_projection_preserves_the_runtime_message_page() -> None:
    messages = [
        {
            "cursor": index,
            "role": "user",
            "evidence_role": "owner_statement",
            "text": f"我处理第 {index} 类技术问题时会先核对证据。",
        }
        for index in range(1, 41)
    ]
    projection = safe_projection_payload(
        {
            "projection_digest": sha256_text("forty-owner-turns"),
            "text": "\n".join(item["text"] for item in messages),
            "projected_messages": messages,
        }
    )

    assert len(projection["projected_messages"]) == 40
    assert len(projection["safe_slices"]) == 40


def test_safe_projection_shards_long_owner_turn_below_admission_limit() -> None:
    owner_text = "我设计技术方案时先说明目标和边界。" + "方法步骤与质量门，" * 700
    projection = safe_projection_payload(
        {
            "projection_digest": sha256_text("long-owner-turn"),
            "text": owner_text,
            "projected_messages": [
                {
                    "cursor": 1,
                    "role": "user",
                    "evidence_role": "owner_statement",
                    "text": owner_text,
                }
            ],
        }
    )

    slices = projection["safe_slices"]
    assert len(slices) > 1
    assert max(len(str(item["text"])) for item in slices) <= 3_200
    reconstructed = "".join(str(item["text"]) for item in slices)
    assert reconstructed.replace("OWNER_EVIDENCE: ", "").replace("\n", "") == owner_text


def test_safe_projection_caps_owner_artifact_excerpt_for_admission_cost() -> None:
    excerpt = (" 个人方法正文包含边界、步骤与质量门。\n" * 500)[:8_000]
    projection = safe_projection_payload(
        {
            "projection_digest": sha256_text("owner-artifact-excerpt"),
            "text": "",
            "artifact_candidate_refs": [
                {
                    "artifact_candidate_ref": "artifact_candidate_a",
                    "authorship_basis": (
                        "agent_tool_created_or_modified_under_owner_session"
                    ),
                    "safe_excerpt": excerpt,
                }
            ],
        }
    )

    slices = projection["safe_slices"]
    header = (
        "OWNER_AUTHORED_MATERIAL:\n"
        "authorship_basis="
        "agent_tool_created_or_modified_under_owner_session\n"
    )
    assert len(slices) == 1
    assert max(len(str(item["text"])) for item in slices) <= 1_320
    assert len({str(item["slice_ref"]) for item in slices}) == len(slices)
    assert "".join(
        str(item["text"]).removeprefix(header)
        for item in slices
    ) == excerpt[:1_200]


def test_safe_projection_deduplicates_repeated_owner_artifact_candidates() -> None:
    excerpt = ("# 方法文档\n先判断目标，再拆边界和质量门。\n" * 180)[:8_000]
    candidate = {
        "artifact_candidate_ref": "artifact_candidate_repeated",
        "display_role": "method doc",
        "authorship_basis": "agent_tool_created_or_modified_under_owner_session",
        "safe_excerpt": excerpt,
    }

    projection = safe_projection_payload(
        {
            "projection_digest": sha256_text("repeated-owner-artifact"),
            "text": "",
            "artifact_candidate_refs": [candidate, dict(candidate), dict(candidate)],
        }
    )

    slices = projection["safe_slices"]
    assert len(slices) == 1
    assert len({str(item["slice_ref"]) for item in slices}) == len(slices)
    assert len({str(item["anchor_id"]) for item in slices}) == len(slices)


def test_admission_prompt_keeps_semantically_relevant_candidate_in_bounded_set() -> None:
    candidates = [
        {
            "candidate_ref": f"candidate_{index}",
            "candidate_label": f"无关候选 {index}",
            "semantic_match_terms": [f"无关术语 {index}"],
        }
        for index in range(10)
    ]
    candidates[-1] = {
        "candidate_ref": "candidate_heart_flow",
        "candidate_label": "心流表示阅读与交互连续而不跳跃",
        "semantic_match_terms": ["心流", "连续阅读", "交互不跳跃"],
    }
    selected = admission_prompt_candidates(
        [
            {
                "safe_slices": [
                    {
                        "text": "OWNER_EVIDENCE: 文档需要有心流，阅读要连续，不要突然跳跃。"
                    }
                ]
            }
        ],
        candidates,
    )

    assert len(selected) == 8
    assert any(
        item["candidate_ref"] == "candidate_heart_flow"
        for item in selected
    )
    assert all(len(item["semantic_match_terms"]) <= 8 for item in selected)
    assert all(len(item["future_use_questions"]) <= 3 for item in selected)


def test_artifact_admission_subunit_has_a_bounded_request_shape(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, _identity, _workspace = make_engine(
        tmp_path
    )
    assert user_request_input_limit(
        engine.store.paths,
        ADMISSION_MAX_INPUT_TOKENS_PER_CALL,
    ) == ADMISSION_MAX_INPUT_TOKENS_PER_CALL
    excerpt = ("这是人物方法材料，包含步骤、判断边界和质量门。" * 500)[:8_000]
    projection = safe_projection_payload(
        {
            "projection_digest": sha256_text("bounded-artifact-admission"),
            "text": "",
            "artifact_candidate_refs": [
                {
                    "artifact_candidate_ref": "artifact_candidate_a",
                    "authorship_basis": (
                        "agent_tool_created_or_modified_under_owner_session"
                    ),
                    "safe_excerpt": excerpt,
                }
            ],
        }
    )
    candidates = admission_prompt_candidates(
        [projection],
        [
            {
                "candidate_ref": f"candidate_{index}",
                "candidate_label": f"人物工作方法候选 {index}",
                "work_domain": "technology",
                "card_types": ["user_method_playbook"],
                "missing_evidence": ["real_query"],
                "semantic_match_terms": [
                    "方法步骤",
                    "判断边界",
                    "质量门",
                ],
                "future_use_questions": [
                    "什么时候可以复用这个人的工作方法？"
                ],
                "state": "accumulating",
                "evidence_count": 2,
            }
            for index in range(8)
        ],
    )
    scope = ScopeApplication(
        scope_ref="scope_a",
        scope_role="primary",
        transfer_basis="route_team_publication",
        expected_acl_version=1,
        observed_scope_lifecycle_epoch=1,
    )
    projection_ref = str(projection["projection_ref_id"])

    (
        windows,
        window_scopes,
        _operation_key,
        processing_ids,
        fitted_candidates,
    ) = engine._pack_admission_windows(
        [projection],
        scope_map={projection_ref: [scope]},
        processing_by_digest={projection_ref: "processing-artifact-a"},
        replayed_by_digest={},
        owner_user_id="gz1270",
        existing_candidates=candidates,
    )
    request, _aliases = build_admission_alias_request(
        windows,
        scope_candidates=window_scopes,
        existing_candidates=fitted_candidates,
    )
    assert processing_ids == ["processing-artifact-a"]
    assert user_distillation_input_token_upper_bound(
        "user_work_knowledge_admission_batch.v1",
        {"operation_id": "budget_a", **request},
        admission_schema(),
    ) <= ADMISSION_MAX_INPUT_TOKENS_PER_CALL

    for safe_slice in projection["safe_slices"]:
        window = {**projection, "safe_slices": [safe_slice]}
        fitted = False
        for count in range(len(candidates), -1, -1):
            request, _aliases = build_admission_alias_request(
                [window],
                scope_candidates={
                    str(projection["projection_ref_id"]): [scope]
                },
                existing_candidates=candidates[:count],
            )
            input_tokens = user_distillation_input_token_upper_bound(
                "user_work_knowledge_admission_batch.v1",
                {"operation_id": "budget_a", **request},
                admission_schema(),
            )
            if input_tokens <= ADMISSION_MAX_INPUT_TOKENS_PER_CALL:
                fitted = True
                break
        assert fitted


def test_oversized_projection_does_not_defer_other_admission_projection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    bad = numbered_projection(identity, workspace, 12_001)
    good = numbered_projection(identity, workspace, 12_002)
    good["text"] = "我做技术方案时先横向比较，再用质量门验证。"
    bad_digest = str(bad["projection_digest"])
    good_digest = str(good["projection_digest"])
    original = safe_projection_payload

    def controlled_safe_projection(
        value: dict[str, Any],
    ) -> dict[str, Any]:
        if str(value["projection_digest"]) != bad_digest:
            return original(value)
        return {
            "projection_ref_id": bad_digest,
            "safe_slices": [
                {
                    "slice_ref": "oversized-slice",
                    "anchor_id": "oversized-anchor",
                    "text": "过大输入" * 10_000,
                }
            ],
            "occurred_at": value.get("occurred_at", ""),
            "explicit_owner_statement": True,
            "owner_authored": False,
            "projected_messages": [],
            "workspace_binding": "verified",
        }

    monkeypatch.setattr(
        "shared_context.plugin.user_distillation.engine.safe_projection_payload",
        controlled_safe_projection,
    )

    prepared = engine._prepare_batch_admissions(
        [bad, good],
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="isolation-cycle",
    )

    assert good_digest in prepared
    assert bad_digest not in prepared
    assert isinstance(
        prepared.failures[bad_digest],
        UserDistillationBudgetExceeded,
    )
    assert llm.admission_calls == 1


def test_admission_runs_three_disjoint_bounded_packs_concurrently(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = (
        make_engine(tmp_path)
    )
    llm = ConcurrentAdmissionLLM()
    engine.llm = llm  # type: ignore[assignment]
    values = [
        numbered_projection(identity, workspace, 10_000 + index)
        for index in range(16)
    ]
    for index, value in enumerate(values):
        value["text"] = (
            f"Unity 技术方法 {index} 会先比较方案并检查质量门。"
        )

    prepared = engine._prepare_batch_admissions(
        values,
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="three-concurrent-admission-packs",
    )

    assert set(prepared) == {
        value["projection_digest"] for value in values
    }
    assert llm.admission_calls == 3
    assert llm.max_active == 3
    assert sorted(llm.admission_anchor_counts) == [5, 5, 6]
    with sqlite3.connect(engine.store.db_path) as connection:
        reservations = connection.execute(
            "SELECT state, reserved_input_tokens "
            "FROM budget_reservations ORDER BY reservation_id"
        ).fetchall()
    assert len(reservations) == 3
    assert {state for state, _tokens in reservations} == {"settled"}
    assert all(int(tokens) <= 18_000 for _state, tokens in reservations)


def test_due_drain_serializes_projections_for_same_user_candidates(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    class SlowDeepLLM(MultiAnchorLLM):
        def deep_extract(
            self,
            payload: dict[str, Any],
            *,
            max_completion_tokens: int,
        ) -> dict[str, Any]:
            with deep_lock:
                active_deep[0] += 1
                max_active_deep[0] = max(
                    max_active_deep[0], active_deep[0]
                )
            try:
                time.sleep(0.2)
                return super().deep_extract(
                    payload,
                    max_completion_tokens=max_completion_tokens,
                )
            finally:
                with deep_lock:
                    active_deep[0] -= 1

    deep_lock = threading.Lock()
    active_deep = [0]
    max_active_deep = [0]
    llm = SlowDeepLLM()
    engine.llm = llm  # type: ignore[assignment]
    pending = [
        numbered_projection(identity, workspace, 20_000 + index)
        for index in range(3)
    ]

    class DueRuntime(FakeConversationRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.claimed = False

        def due_projection_work(self, **_value: Any) -> dict[str, Any]:
            count = 0 if self.claimed else len(pending)
            return {
                "status": "due" if count else "idle",
                "due_count": count,
                "pending_count": count,
                "next_due_at_epoch": 0,
            }

        def claim_projection_batch(
            self,
            **_value: Any,
        ) -> list[dict[str, Any]]:
            if self.claimed:
                return []
            self.claimed = True
            return [dict(item) for item in pending]

        @contextmanager
        def projection_batch_lease(self, *_args: Any, **_kwargs: Any):
            yield lambda: None

    runtime = DueRuntime()
    engine.conversation_runtime = runtime
    result = engine.drain_due_work(
        identity,
        workspace,
        LocalPolicies(upload_enabled=False, distill_enabled=True),
    )

    assert result["summary"]["processed"] >= 1
    assert (
        result["summary"]["processed"]
        + result["summary"]["continuations"]
    ) == 3
    assert result["summary"]["deferred"] == 0
    assert max_active_deep[0] == 1
    assert len(runtime.commits) == result["summary"]["processed"]


def test_different_wording_aggregates_through_controlled_candidate_ref(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    llm = ExistingCandidateAggregationLLM()
    engine.llm = llm  # type: ignore[assignment]
    principal = AuthenticatedPrincipal.from_identity(identity)
    first = numbered_projection(identity, workspace, 903)
    first["text"] = "遇到技术功能时我先收集证据并比较现有方案。"
    first["explicit_owner_statement"] = False
    second = numbered_projection(identity, workspace, 904)
    second["text"] = "编码前我会先研究替代路线，比较后再决定。"
    second["explicit_owner_statement"] = False

    first_decisions = engine._prepare_batch_admissions(
        [first],
        principal=principal,
        workspace=workspace,
        cycle_id="candidate-first-admission",
    )[first["projection_digest"]]
    first_result = engine.process_projection(
        first,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="candidate-first-process",
        prepared_decisions=first_decisions,
    )
    candidates_after_first = engine.store.list_knowledge_candidates(
        identity.user_id
    )

    second_decisions = engine._prepare_batch_admissions(
        [second],
        principal=principal,
        workspace=workspace,
        cycle_id="candidate-second-admission",
    )[second["projection_digest"]]
    second_result = engine.process_projection(
        second,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="candidate-second-process",
        prepared_decisions=second_decisions,
    )
    candidates = engine.store.list_knowledge_candidates(identity.user_id)

    assert first_result["status"] == "candidates_accumulated"
    assert candidates_after_first[0]["state"] == "unbound_work_candidate"
    assert "cross_context_value" in candidates_after_first[0]["missing_evidence"]
    assert not first_decisions[0].complete_card_types
    assert llm.existing_candidate_inputs[0] == []
    assert llm.existing_candidate_inputs[1][0]["candidate_ref"] == "c1"
    assert second_decisions[0].knowledge_candidate_ref == (
        first_decisions[0].knowledge_candidate_ref
    )
    assert second_decisions[0].candidate_anchor == (
        first_decisions[0].candidate_anchor
    )
    assert second_result["status"] == "formal_cards_created"
    assert len(candidates) == 1
    assert candidates[0]["state"] == "formalized"
    assert candidates[0]["missing_evidence"] == []
    assert len(candidates[0]["evidence_refs"]) == 2
    assert len(llm.prior_observations) == 1
    assert "调研" in llm.prior_observations[0]["terms"]
    assert first["text"] not in str(llm.prior_observations)

    candidate_cache = (
        engine.store.cache_root
        / "knowledge-candidates"
        / f"{candidates[0]['candidate_ref']}.json"
    )
    assert candidate_cache.exists()
    purged = engine.store.purge_evidence_from_directive(
        command_id="purge-knowledge-candidate",
        directive_digest="directive-knowledge-candidate",
        owner_user_id=identity.user_id,
        claim_ids=list(candidates[0]["evidence_refs"]),
    )
    assert purged["removed_knowledge_candidate_refs"] == [
        candidates[0]["candidate_ref"]
    ]
    assert engine.store.list_knowledge_candidates(identity.user_id) == []
    assert not candidate_cache.exists()


def test_same_chat_cannot_close_transfer_gaps_or_publish(tmp_path):
    engine, repository, _, _, identity, workspace = make_engine(tmp_path)
    engine.llm = ExistingCandidateAggregationLLM()
    principal = AuthenticatedPrincipal.from_identity(identity)
    for index in (903, 904):
        item = numbered_projection(identity, workspace, index)
        item["text"] = "遇到技术功能时我先收集证据并比较现有方案。"
        item["cluster_id"] = "logical-conversation-cluster_00000000000000000001"
        prepared = engine._prepare_batch_admissions(
            [item], principal=principal, workspace=workspace, cycle_id=f"admit-{index}",
        )
        result = engine.process_projection(
            item, principal=principal, workspace=workspace, policies=LocalPolicies(),
            cycle_id=f"process-{index}", prepared_decisions=prepared[item["projection_digest"]],
        )
        assert result["status"] == "candidates_accumulated"
    assert engine.llm.deep_calls == 0
    assert not repository.list_assets("user_distillation")
    assert not engine.generated_assets.outbox.list_pending()


def test_auto_card_without_transfer_proof_stays_on_hold(tmp_path):
    engine, repository, _, llm, identity, workspace = make_engine(tmp_path)
    principal = AuthenticatedPrincipal.from_identity(identity)
    item = numbered_projection(identity, workspace, 905)
    original = llm.admission_batch

    def single_case(payload, *, max_completion_tokens):
        result = original(payload, max_completion_tokens=max_completion_tokens)
        for window in result["windows"]:
            for anchor in window["anchors"]:
                anchor["reuse_basis"] = "single_case"
        return result

    llm.admission_batch = single_case
    prepared = engine._prepare_batch_admissions(
        [item], principal=principal, workspace=workspace, cycle_id="hold-admission",
    )
    result = engine.process_projection(
        item, principal=principal, workspace=workspace, policies=LocalPolicies(),
        cycle_id="hold-process", prepared_decisions=prepared[item["projection_digest"]],
    )
    assert result["status"] == "formal_cards_created"
    for asset in repository.list_assets("user_distillation"):
        assert asset.manifest["central_publication_gate"]["eligible"] is False
        assert engine.store.get_card_control(asset.local_resource_id)["binding_status"] == "quality_hold"
    assert not engine.generated_assets.outbox.list_pending()


def test_retry_clears_active_deferred_payload_and_keeps_typed_history(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 905)
    processing_id = str(value["processing_unit_id"])
    engine.store.begin_processing_unit(
        processing_id,
        owner_user_id=identity.user_id,
        projection_digest=str(value["projection_digest"]),
    )
    engine.store.mark_processing_deferred(
        processing_id,
        failure_class="provider",
        failure_code="llm_provider_unavailable",
        retry_at="2030-01-01T00:00:00+00:00",
    )

    running = engine.store.start_processing_attempt(
        processing_id,
        owner_user_id=identity.user_id,
    )

    assert running["payload"]["attempt_status"] == "running"
    assert "deferred" not in running["payload"]
    assert running["payload"]["last_failure"]["failure_class"] == "provider"
    assert classify_user_route_failure(
        ValueError("admission_anchor_reference_invalid")
    ) == ("schema", "admission_schema_invalid")
    assert user_route_failure_detail_code(
        ValueError("admission_anchor_reference_invalid")
    ) == "admission_anchor_reference_invalid"
    assert classify_user_route_failure(
        PluginLLMError("request_failed:TimeoutError")
    ) == ("deadline", "llm_deadline_exceeded")
    assert classify_user_route_failure(
        PluginLLMError("request_failed:ConnectionError")
    ) == ("provider", "llm_provider_unavailable")
    structured_error = PluginLLMError(
        "user_distillation_structured_output_invalid:"
        "structured_output_incomplete:length"
    )
    assert classify_user_route_failure(structured_error) == (
        "schema",
        "provider_structured_output_invalid",
    )
    assert user_route_failure_detail_code(structured_error) == (
        "structured_output_length"
    )
    assert user_route_failure_detail_code(
        PluginLLMError(
            "user_distillation_llm_request_failed:HTTPError:503"
        )
    ) == "provider_http_503"
    assert classify_user_route_failure(
        LLMQuotaExceeded("endpoint_daily_llm_call_quota_exhausted")
    ) == ("quota", "llm_quota_exceeded")
    assert user_route_failure_detail_code(
        UserDistillationBudgetExceeded(
            "single_admission_subunit_exceeds_cycle_input_budget"
        )
    ) == "single_admission_subunit_exceeds_cycle_input_budget"
    assert classify_user_route_failure(
        UserDistillationBudgetExceeded(
            "single_admission_subunit_exceeds_cycle_input_budget"
        )
    ) == ("internal", "llm_input_contract_exceeded")
    assert classify_user_route_failure(
        LLMDeadlineExceeded("maintenance_llm_deadline_exhausted")
    ) == ("deadline", "llm_deadline_exceeded")


def test_deep_output_limit_covers_multi_card_strict_shape(
    tmp_path: Path,
    monkeypatch,
) -> None:
    monkeypatch.delenv(
        "SHARED_CONTEXT_USER_DISTILLATION_DEEP_OUTPUT_TOKENS",
        raising=False,
    )
    assert deep_output_token_limit() == 8_000

    monkeypatch.setenv(
        "SHARED_CONTEXT_USER_DISTILLATION_DEEP_OUTPUT_TOKENS",
        "20000",
    )
    assert deep_output_token_limit() == 12_000

    monkeypatch.setenv("SHARED_CONTEXT_LLM_BUDGET_ENABLED", "true")
    assert deep_output_token_limit(
        ContextPaths(tmp_path / "local", tmp_path / "team")
    ) == 4_000


def test_deferred_processing_retains_bounded_validator_detail(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 909)
    processing_id = str(value["processing_unit_id"])
    engine.store.begin_processing_unit(
        processing_id,
        owner_user_id=identity.user_id,
        projection_digest=str(value["projection_digest"]),
    )

    deferred = engine.store.mark_processing_deferred(
        processing_id,
        failure_class="schema",
        failure_code="deep_schema_invalid",
        failure_detail_code="deep_claim_basis_mismatch",
        retry_at="2030-01-01T00:00:00+00:00",
    )

    assert deferred["payload"]["last_failure"] == {
        "failure_class": "schema",
        "failure_code": "deep_schema_invalid",
        "failure_detail_code": "deep_claim_basis_mismatch",
        "retry_at": "2030-01-01T00:00:00+00:00",
        "deferred_at": deferred["payload"]["last_failure"][
            "deferred_at"
        ],
    }


def test_bounded_continuation_is_not_recorded_as_a_failure(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 904)
    processing_id = str(value["processing_unit_id"])
    engine.store.begin_processing_unit(
        processing_id,
        owner_user_id=identity.user_id,
        projection_digest=str(value["projection_digest"]),
    )

    continued = engine.store.mark_processing_continuation(
        processing_id,
        reason="admission_shards_remaining",
        retry_at="2030-01-01T00:00:00+00:00",
    )
    running = engine.store.start_processing_attempt(
        processing_id,
        owner_user_id=identity.user_id,
    )

    assert continued["payload"]["attempt_status"] == (
        "continuation_pending"
    )
    assert continued["payload"]["continuation"]["reason"] == (
        "admission_shards_remaining"
    )
    assert "last_failure" not in continued["payload"]
    assert running["payload"]["attempt_status"] == "running"
    assert "continuation" not in running["payload"]


def test_repeated_provider_deferral_persists_exponential_retry_backoff(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 908)
    principal = AuthenticatedPrincipal.from_identity(identity)

    first = engine._defer_projection(
        value,
        principal=principal,
        failure_class="provider",
        failure_code="llm_provider_unavailable",
    )
    second = engine._defer_projection(
        value,
        principal=principal,
        failure_class="provider",
        failure_code="llm_provider_unavailable",
    )

    processing = engine.store.get_processing_unit(value["processing_unit_id"])
    assert processing is not None
    assert processing["payload"]["retry_attempts"] == 2
    first_retry = datetime.fromisoformat(first["retry_at"])
    second_retry = datetime.fromisoformat(second["retry_at"])
    assert second_retry - first_retry >= timedelta(minutes=3, seconds=30)
    assert [item["retry_at"] for item in runtime.deferrals] == [
        first["retry_at"],
        second["retry_at"],
    ]


def test_transport_deferral_never_overwrites_completed_local_result(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 907)
    processing_id = str(value["processing_unit_id"])
    engine.store.begin_processing_unit(
        processing_id,
        owner_user_id=identity.user_id,
        projection_digest=str(value["projection_digest"]),
    )
    completed = engine.store.advance_processing_unit(
        processing_id,
        "completed",
        {
            "receipts": [{"effect": "card-created"}],
            "result": {"status": "formal_cards_created"},
        },
    )

    after_defer = engine.store.mark_processing_deferred(
        processing_id,
        failure_class="provider",
        failure_code="llm_provider_unavailable",
        retry_at="2030-01-01T00:00:00+00:00",
    )

    assert after_defer == completed
    assert after_defer["payload"]["result"] == {
        "status": "formal_cards_created"
    }
    assert "deferred" not in after_defer["payload"]


def test_due_drain_skips_discovery_and_reports_provider_deferred(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 906)
    value["text"] = "我做 Unity 功能前会先调研比较，再设置质量门。"

    class DueRuntime(FakeConversationRuntime):
        def __init__(self, pending: dict[str, Any]) -> None:
            super().__init__()
            self.pending = pending
            self.claimed = False
            self.deferrals: list[dict[str, Any]] = []

        def due_projection_work(self, **_value: Any) -> dict[str, Any]:
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(self, **_value: Any) -> list[dict[str, Any]]:
            if self.claimed:
                return []
            self.claimed = True
            return [dict(self.pending)]

        @contextmanager
        def projection_batch_lease(self, *_args: Any, **_kwargs: Any):
            yield lambda: None

        def defer_processing_unit(self, **value: Any) -> None:
            self.deferrals.append(value)

    class ProviderFailureLLM(MultiAnchorLLM):
        def admission_batch(
            self,
            payload: dict[str, Any],
            *,
            max_completion_tokens: int,
        ) -> dict[str, Any]:
            del payload, max_completion_tokens
            raise PluginLLMError("request_failed:ConnectionError")

    runtime = DueRuntime(value)
    engine.conversation_runtime = runtime
    engine.llm = ProviderFailureLLM()  # type: ignore[assignment]

    result = engine.drain_due_work(
        identity,
        workspace,
        LocalPolicies(upload_enabled=False, distill_enabled=True),
    )

    assert result["status"] == "deferred"
    assert result["summary"] == {
        "due": 1,
        "processed": 0,
        "deferred": 1,
        "continuations": 0,
        "failed": 0,
    }
    assert result["deferred"][0]["failure_class"] == "provider"
    assert result["deferred"][0]["failure_code"] == (
        "llm_provider_unavailable"
    )
    assert runtime.adoptions == []
    assert runtime.markers == []
    assert runtime.reconciliations == []
    assert runtime.deferrals[0]["reason"] == (
        "provider:llm_provider_unavailable"
    )


def test_due_drain_requeues_unfinished_route_stage_as_immediate_continuation(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 903)
    value["text"] = "".join(
        "Unity 技术方法" + "甲" * 780 + "。" for _ in range(30)
    )

    class DueRuntime(FakeConversationRuntime):
        def __init__(self, pending: dict[str, Any]) -> None:
            super().__init__()
            self.pending = pending
            self.claimed = False
            self.deferrals: list[dict[str, Any]] = []

        def due_projection_work(self, **_value: Any) -> dict[str, Any]:
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(self, **_value: Any) -> list[dict[str, Any]]:
            if self.claimed:
                return []
            self.claimed = True
            return [dict(self.pending)]

        @contextmanager
        def projection_batch_lease(self, *_args: Any, **_kwargs: Any):
            yield lambda: None

        def defer_processing_unit(self, **value: Any) -> None:
            self.deferrals.append(value)

        def continue_processing_unit(self, **value: Any) -> None:
            self.continuations.append(value)

    runtime = DueRuntime(value)
    engine.conversation_runtime = runtime
    assert engine.durable_time_slice_seconds == 240.0
    assert engine.durable_minimum_start_seconds == 185.0

    result = engine.drain_due_work(
        identity,
        workspace,
        LocalPolicies(upload_enabled=False, distill_enabled=True),
    )
    processing = engine.store.get_processing_unit(
        str(value["processing_unit_id"])
    )

    assert result["status"] == "ok"
    assert result["summary"] == {
        "due": 1,
        "processed": 0,
        "deferred": 0,
        "continuations": 1,
        "failed": 0,
    }
    assert result["continuations"][0]["continuation_reason"] == (
        "deep_subunits_pending"
    )
    assert runtime.continuations[0]["retry_at"]
    assert runtime.deferrals == []
    assert processing is not None
    assert processing["payload"]["attempt_status"] == (
        "continuation_pending"
    )
    assert "last_failure" not in processing["payload"]
    assert llm.admission_calls == 2
    assert {
        str(engine.store.get_budget_reservation(reservation_id)["state"])
        for reservation_id, _limit in llm.admission_invocations
    } == {"settled"}
    assert len(engine.store.list_llm_effects_for_processing_unit(
        str(value["processing_unit_id"]),
        owner_user_id=identity.user_id,
        operation="admission_batch",
    )) == 0


def test_due_deep_subunit_progress_is_not_reported_as_quota(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 904)

    @contextmanager
    def projection_lease(*_args: Any, **_kwargs: Any):
        yield lambda: None

    runtime.projection_batch_lease = projection_lease  # type: ignore[attr-defined]

    def continue_after_committed_shard(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise UserDistillationContinuationRequired("deep_subunits_pending")

    engine.process_projection = continue_after_committed_shard  # type: ignore[method-assign]
    kind, result = engine._process_claimed_projection_outcome(
        value,
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False, distill_enabled=True),
        cycle_id="deep-continuation-cycle",
        prepared_decisions=[],
        execution_guard=lambda: None,
    )

    assert kind == "continued"
    assert result["continuation_reason"] == "deep_subunits_pending"
    assert runtime.deferrals == []
    assert len(runtime.continuations) == 1
    processing = engine.store.get_processing_unit(
        str(value["processing_unit_id"])
    )
    assert processing is not None
    assert processing["payload"]["attempt_status"] == "continuation_pending"
    assert "last_failure" not in processing["payload"]


def test_unexpected_projection_failure_is_isolated_and_public_lease_is_deferred(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 905)

    @contextmanager
    def projection_lease(*_args: Any, **_kwargs: Any):
        yield lambda: None

    runtime.projection_batch_lease = projection_lease  # type: ignore[attr-defined]

    def fail_projection(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("unexpected_projection_bug")

    engine.process_projection = fail_projection  # type: ignore[method-assign]

    kind, result = engine._process_claimed_projection_outcome(
        value,
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False, distill_enabled=True),
        cycle_id="unexpected-projection-cycle",
        prepared_decisions=[],
        execution_guard=lambda: None,
    )

    assert kind == "failed"
    assert result["failure_class"] == "internal"
    assert result["failure_code"] == "unexpected_projection_failure"
    assert result["local_state_defer_recorded"] is True
    assert len(runtime.deferrals) == 1
    assert runtime.deferrals[0]["processing_unit_id"] == value[
        "processing_unit_id"
    ]


def test_local_failure_journal_error_does_not_leave_public_projection_running(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 909)

    def fail_local_journal(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        raise RuntimeError("local_journal_busy")

    engine.store.mark_processing_deferred = fail_local_journal  # type: ignore[method-assign]

    result = engine._defer_projection(
        value,
        principal=AuthenticatedPrincipal.from_identity(identity),
        failure_class="provider",
        failure_code="llm_provider_unavailable",
    )

    assert result["local_state_defer_recorded"] is False
    assert len(runtime.deferrals) == 1
    assert runtime.deferrals[0]["processing_unit_id"] == value[
        "processing_unit_id"
    ]


def test_due_projection_runs_before_more_history_triage(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )

    class ProjectionFirstRuntime(FakeConversationRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.triage_items = [{"binding_id": "history-waiting"}]
            self.triage_claims = 0

        def due_projection_work(self, **_value: Any) -> dict[str, Any]:
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_history_triage_batch(self, **_value: Any):
            self.triage_claims += 1
            return super().claim_history_triage_batch(**_value)

    runtime = ProjectionFirstRuntime()
    engine.conversation_runtime = runtime
    result = engine.drain_due_work(
        identity,
        workspace,
        LocalPolicies(upload_enabled=False, distill_enabled=True),
    )

    assert runtime.triage_claims == 0
    assert runtime.triage_items == [{"binding_id": "history-waiting"}]
    assert result["history_triage"]["status"] == "idle"
    assert result["runnable_backlog"] is True


def test_history_triage_first_provider_failure_retries_in_seconds(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )

    class RetryRuntime(FakeConversationRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.triage_items = [
                {
                    "binding_id": "history-retry",
                    "preview_digest": "digest",
                    "preview": {},
                    "lease_token": "lease",
                    "triage_attempts": 1,
                }
            ]
            self.triage_deferrals: list[dict[str, Any]] = []

        def defer_history_triage(self, **value: Any) -> None:
            self.triage_deferrals.append(value)

    runtime = RetryRuntime()
    engine.conversation_runtime = runtime
    engine.llm = UserDistillationLLM(
        callable=lambda *_args: (_ for _ in ()).throw(
            PluginLLMError("provider_unavailable")
        )
    )
    started = datetime.now(timezone.utc)
    result = engine._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda: None,
    )

    retry_at = datetime.fromisoformat(
        runtime.triage_deferrals[0]["retry_at"]
    )
    assert result["status"] == "partial"
    assert timedelta(seconds=20) <= retry_at - started <= timedelta(seconds=45)


def test_history_triage_provider_slot_shortage_is_continuation_not_failure(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    runtime = FakeConversationRuntime()
    runtime.triage_items = [
        {
            "binding_id": "history-continue",
            "preview_digest": "digest",
            "preview": {},
            "lease_token": "lease",
            "triage_attempts": 1,
        }
    ]
    engine.conversation_runtime = runtime
    engine.llm = UserDistillationLLM(
        callable=lambda *_args: (_ for _ in ()).throw(
            LLMStartWindowInsufficient(
                "maintenance_llm_provider_concurrency_deferred"
            )
        )
    )

    result = engine._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda: None,
    )

    assert result["status"] == "continued"
    assert len(runtime.triage_continuations) == 1
    assert runtime.triage_continuations[0]["retry_at"]


def test_user_history_triage_releases_claims_when_foreground_preempts(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    runtime = FakeConversationRuntime()
    runtime.triage_items = [
        {
            "binding_id": "history-preempted",
            "preview_digest": "digest",
            "preview": {},
            "lease_token": "lease",
            "triage_attempts": 1,
        }
    ]
    engine.conversation_runtime = runtime
    engine.llm = MultiAnchorLLM()  # type: ignore[assignment]

    with pytest.raises(LeaseLostError, match="window_operation_active"):
        engine._drain_history_triage_batch(
            identity,
            workspace,
            execution_guard=lambda: (_ for _ in ()).throw(
                LeaseLostError("window_operation_active")
            ),
        )

    assert len(runtime.triage_commits) == 0
    assert len(runtime.triage_continuations) == 1
    assert runtime.triage_continuations[0]["binding_id"] == (
        "history-preempted"
    )
    assert runtime.triage_continuations[0]["retry_at"]


def test_due_drain_treats_short_start_window_as_continuation(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 904)

    class DueRuntime(FakeConversationRuntime):
        def __init__(self, pending: dict[str, Any]) -> None:
            super().__init__()
            self.pending = pending
            self.claimed = False

        def due_projection_work(self, **_value: Any) -> dict[str, Any]:
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_projection_batch(
            self,
            **_value: Any,
        ) -> list[dict[str, Any]]:
            if self.claimed:
                return []
            self.claimed = True
            return [dict(self.pending)]

        @contextmanager
        def projection_batch_lease(self, *_args: Any, **_kwargs: Any):
            yield lambda: None

    runtime = DueRuntime(value)
    engine.conversation_runtime = runtime
    ledger = LocalLLMBudgetLedger(tmp_path / "outer-budget")
    with llm_budget_scope(
        ledger,
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        route_scope="user_distillation",
        event_action="service_reconcile",
        deadline_monotonic=time.monotonic() + 30,
    ):
        result = engine.drain_due_work(
            identity,
            workspace,
            LocalPolicies(upload_enabled=False, distill_enabled=True),
        )

    assert result["status"] == "ok"
    assert result["deferred"] == []
    assert result["failed"] == []
    assert result["continuations"][0]["continuation_reason"] == (
        "llm_start_window_insufficient"
    )
    assert runtime.deferrals == []
    assert len(runtime.continuations) == 1
    with sqlite3.connect(engine.store.db_path) as connection:
        assert connection.execute(
            "SELECT COUNT(*) FROM budget_reservations"
        ).fetchone()[0] == 0


def test_route3_uses_owner_team_handbook_scope_without_project_scope(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path,
        project_scope=False,
    )

    scopes = engine._scope_candidates(
        AuthenticatedPrincipal.from_identity(identity),
        workspace,
    )
    governed = engine.scope_directory.get_governed_scope(scopes[0].scope_ref)

    assert len(scopes) == 1
    assert governed is not None
    assert governed.scope_type == "owner_team_handbook"
    assert governed.access_principals == [f"team:{identity.team_id}"]
    assert governed.owner_user_ids == [identity.user_id]


def test_multi_anchor_window_uses_one_triage_and_one_deep_call(tmp_path: Path) -> None:
    engine, repository, runtime, llm, identity, workspace = make_engine(tmp_path)
    value = projection(identity, workspace)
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


def test_partial_deep_admission_omission_is_retried_as_its_own_subunit(
    tmp_path: Path,
) -> None:
    engine, repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    llm = PartialAdmissionOmissionLLM()
    engine.llm = llm
    value = projection(identity, workspace)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="partial-omission-admission",
    )
    decisions = prepared[value["projection_digest"]]

    with pytest.raises(
        UserDistillationContinuationRequired,
        match="deep_subunits_pending",
    ):
        engine.process_projection(
            value,
            principal=principal,
            workspace=workspace,
            policies=LocalPolicies(upload_enabled=False),
            cycle_id="partial-omission-deep-a",
            prepared_decisions=decisions,
        )
    effects = engine.store.list_llm_effects_for_processing_unit(
        value["processing_unit_id"],
        owner_user_id=principal.user_id,
        operation="deep_extraction",
    )
    assert len(effects) == 1
    assert len(effects[0]["result"]["covered_anchor_ids"]) == 1

    result = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="partial-omission-deep-b",
        prepared_decisions=decisions,
    )

    assert result["status"] == "formal_cards_created"
    assert llm.deep_calls == 2
    assert len(result["cards"]) == 2
    assert len(repository.list_assets("user_distillation")) == 2


def test_explicit_deep_rejection_finishes_alongside_a_valid_card(
    tmp_path: Path,
) -> None:
    class PartialRejectionLLM(PartialAdmissionOmissionLLM):
        def deep_extract(self, payload, *, max_completion_tokens):
            result = super().deep_extract(
                payload, max_completion_tokens=max_completion_tokens
            )
            result["rejections"] = [
                {
                    "admission_alias": payload["admissions"][-1]["admission_alias"],
                    "reason": "insufficient_evidence",
                }
            ]
            return result

    engine, repository, runtime, _llm, identity, workspace = make_engine(tmp_path)
    llm = PartialRejectionLLM()
    engine.llm = llm
    value = projection(identity, workspace)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="explicit-rejection",
    )
    result = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="explicit-rejection",
        prepared_decisions=prepared[value["projection_digest"]],
    )

    assert result["status"] == "formal_cards_created"
    assert len(result["cards"]) == 1
    assert len(repository.list_assets("user_distillation")) == 1
    assert len(runtime.commits) == 1
    assert llm.deep_calls == 1


def test_invalid_optional_deep_relation_does_not_retry_valid_cards(
    tmp_path: Path,
) -> None:
    engine, repository, runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    llm = InvalidOptionalRelationLLM()
    engine.llm = llm
    value = numbered_projection(identity, workspace, 920)
    principal = AuthenticatedPrincipal.from_identity(identity)
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="invalid-optional-relation-admission",
    )

    result = engine.process_projection(
        value,
        principal=principal,
        workspace=workspace,
        policies=LocalPolicies(upload_enabled=False),
        cycle_id="invalid-optional-relation-deep",
        prepared_decisions=prepared[value["projection_digest"]],
    )

    assert result["status"] == "formal_cards_created"
    assert len(result["cards"]) == 2
    assert llm.deep_calls == 1
    assert len(repository.list_assets("user_distillation")) == 2
    assert len(runtime.commits) == 1


def test_repeated_admission_reuses_card_through_exact_existing_card_ref(
    tmp_path: Path,
) -> None:
    engine, repository, runtime, _llm, identity, workspace = make_engine(tmp_path)
    llm = DriftingCandidateTextLLM()
    engine.llm = llm
    authenticated = AuthenticatedPrincipal.from_identity(identity)

    for index in (1, 2):
        value = numbered_projection(identity, workspace, index)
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, repository, _runtime, llm, identity, workspace = make_engine(tmp_path)
    principal = AuthenticatedPrincipal.from_identity(identity)
    first = numbered_projection(identity, workspace, 101)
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
            "owner_user_id": proposal.owner_user_id,
            "origin_endpoint_id": proposal.origin_endpoint_id,
            "local_resource_id": proposal.local_resource_id,
            "local_revision": proposal.local_revision,
            "local_content_hash": proposal.local_content_hash,
            "canonical_resource_id": canonical_id,
            "accepted_canonical_revision": 1,
            "accepted_canonical_content_hash": proposal.local_content_hash,
            "input_base_revision": proposal.base_canonical_revision,
            "input_base_content_hash": proposal.base_canonical_content_hash,
            "actual_committed_parent": 0,
            "reason": "",
            "receipt_cursor": cursor,
            "completed_at": proposal.submitted_at,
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
    original_project = engine.store.project_generated_receipt

    def one_conflict(**kwargs):
        if kwargs["local_resource_id"] == first_proposals[0].local_resource_id:
            raise UserDistillationConflict("user_receipt_projection_canonical_identity_conflict")
        return original_project(**kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(engine.store, "project_generated_receipt", one_conflict)
        partial = sync._sync_generated_route("user_distillation", outbox, principal)
        assert partial["projection_conflicts"] == 1
        assert not partial["converged"] and not partial["retry_required"]
        assert {item["status"] for item in partial["receipt_projections"]} == {"conflict", "already_projected"}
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
    second = numbered_projection(identity, workspace, 102)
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
    value = numbered_projection(identity, workspace, 103)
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
            "owner_user_id": proposal.owner_user_id,
            "origin_endpoint_id": proposal.origin_endpoint_id,
            "local_resource_id": proposal.local_resource_id,
            "local_revision": proposal.local_revision,
            "local_content_hash": proposal.local_content_hash,
            "canonical_resource_id": "",
            "accepted_canonical_revision": 0,
            "accepted_canonical_content_hash": "",
            "input_base_revision": proposal.base_canonical_revision,
            "input_base_content_hash": proposal.base_canonical_content_hash,
            "actual_committed_parent": 0,
            "reason": "conflict",
            "receipt_cursor": 1,
            "completed_at": "2026-07-15T00:00:00+00:00",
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


def test_global_llm_quota_rejection_cancels_local_reservation_before_inflight(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(tmp_path)
    ledger = LocalLLMBudgetLedger(
        tmp_path / "endpoint-budget",
        enabled=True,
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
    value = projection(identity, workspace)

    with llm_budget_scope(
        ledger,
        owner_user_id=identity.user_id,
        workspace_id=workspace.workspace_id,
        route_scope="user_distillation",
        event_action="service_reconcile",
    ):
        with pytest.raises(
            LLMQuotaExceeded,
            match="llm_call_quota_exhausted",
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
                payload={
                    "workspace_id": workspace.workspace_id,
                    "window_episode_id": "window-episode-current",
                    "window_id_hash": "window-current",
                    "window_identity_reliable": True,
                    "inbox_ref_id": "",
                    "inbox_high_watermark": 0,
                    "conversation_slice_available": False,
                    "silence_seconds": 600,
                    "threshold_seconds": 600,
                    "repeat_interval_seconds": 600,
                    "silence_period_id_hash": "silence-period-current",
                    "repeat_index": 0,
                    "active_operation_count": 0,
                    "activity_generation": 1,
                },
            ),
        identity,
        workspace,
        policies,
    )

    assert hook_result["reason"] == "hook_observation_disabled"
    assert silence_result["status"] == "ok"
    assert silence_result["route_action"] == (
        "reconcile_user_knowledge_queue"
    )
    assert silence_result["processing_deferred_to_durable_dispatcher"] is True
    assert silence_result["runtime_summary"]["llm_calls"] == 0
    assert len(runtime.adoptions) == 1
    assert runtime.adoptions[0]["lookback_days"] == 30
    assert len(runtime.markers) == 1


def test_processing_replay_after_generated_append_does_not_recall_llm_or_duplicate_revision(
    tmp_path: Path,
) -> None:
    engine, repository, runtime, llm, identity, workspace = make_engine(tmp_path, crash=True)
    value = projection(identity, workspace)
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
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LLM_BUDGET_ENABLED", "true")
    engine, _repository, runtime, llm, identity, workspace = make_engine(tmp_path)
    principal = AuthenticatedPrincipal.from_identity(identity)
    values = [
        numbered_projection(identity, workspace, index)
        for index in range(3)
    ]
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
    value = numbered_projection(identity, workspace, 7)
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
    value = numbered_projection(identity, workspace, 801)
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
        numbered_projection(identity, workspace, index)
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
    captured_windows = [
        item
        for payload in captured
        for item in payload["projections"]
    ]
    assert len(captured_windows) == 3
    captured_material = "\n".join(
        str(safe_slice["text"])
        for item in captured_windows
        for safe_slice in item["safe_slices"]
    )
    assert "心流" in captured_material
    assert "横向比较" in captured_material
    assert "舒适的美术调性" in captured_material
    assert all(
        "source_projection_ref_id" not in item
        for item in captured_windows
        )
    rendered_windows: list[tuple[dict[str, Any], str]] = []
    for window in captured_windows:
        safe_slices = window["safe_slices"]
        rendered = "\n".join(str(item["text"]) for item in safe_slices)
        rendered_windows.append((window, rendered))
        assert all(
            str(item["text"]).startswith("OWNER_EVIDENCE:")
            for item in safe_slices
        )
    assert all(
        any(text in rendered for _window, rendered in rendered_windows)
        for text in texts
    )
    method_window = next(
        window
        for window, rendered in rendered_windows
        if "横向比较" in rendered
    )
    art_window = next(
        window
        for window, rendered in rendered_windows
        if "舒适的美术调性" in rendered
    )
    assert method_window["safe_slices"][0][
        "work_domain_hint"
    ] == ""
    assert art_window["safe_slices"][0][
        "work_domain_hint"
    ] == "art"


def test_real_product_discussion_keeps_reusable_owner_principles_separate(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 805)
    owner_messages = [
        "Agent 选题要能带来定位或效率提升，也必须具体到可以落地。",
        "我希望同事不需要维护和提交，提取是无感的，使用时再主动选择。",
        "我不希望共享上下文默认用于工作进度或产出评估。",
        "我想先做一个共享蒸馏平台。",
        "先产出这次的方案文档，后面再继续聊。",
    ]
    value["text"] = "\n".join(owner_messages)
    value["projected_messages"] = [
        {
            "cursor": index,
            "role": "user",
            "evidence_role": "owner_statement",
            "text": text,
            "timestamp": value["occurred_at"],
        }
        for index, text in enumerate(owner_messages, start=1)
    ]

    def admission_batch(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        del max_completion_tokens
        llm.admission_calls += 1
        windows: list[dict[str, Any]] = []
        for projection_payload in payload["projections"]:
            scope_ref = payload["scope_candidates"][
                projection_payload["projection_ref_id"]
            ][0]["scope_ref"]
            anchors: list[dict[str, Any]] = []
            for safe_slice in projection_payload["safe_slices"]:
                text = str(safe_slice["text"])
                if "定位或效率" in text:
                    status = "admitted_work_candidate"
                    card_types = ["user_judgment_lens"]
                    complete_types = list(card_types)
                    candidate = "Agent 选题需要同时有影响力和可落地性"
                    missing: list[str] = []
                    rejection = "none"
                elif "提取是无感" in text:
                    status = "admitted_work_candidate"
                    card_types = ["user_judgment_lens"]
                    complete_types = list(card_types)
                    candidate = "无感提取与主动使用"
                    missing = []
                    rejection = "none"
                elif "工作进度或产出评估" in text:
                    status = "unbound_work_candidate"
                    card_types = ["user_collaboration_protocol"]
                    complete_types = list(card_types)
                    candidate = "共享上下文不默认用于绩效监控"
                    missing = ["transfer_safety"]
                    rejection = "none"
                else:
                    continue
                transfer_safe = "transfer_safety" not in missing
                anchors.append(
                    {
                        "anchor_id": safe_slice["anchor_id"],
                        "safe_slice_ref": safe_slice["slice_ref"],
                        "admission_status": status,
                        "rejection_reason": rejection,
                        "work_domain": "product",
                        "candidate_anchor": candidate,
                        "semantic_match_terms": [candidate] if candidate else [],
                        "future_use_questions": (
                            ["以后设计或选择这类产品时应依据什么？"]
                            if card_types
                            else []
                        ),
                        "likely_card_types": card_types,
                        "complete_card_types": complete_types,
                        "scope_application_candidates": (
                            [
                                {
                                    "scope_ref": scope_ref,
                                    "scope_role": payload["scope_candidates"][projection_payload["projection_ref_id"]][0]["scope_role"],
                                    "transfer_basis": payload["scope_candidates"][projection_payload["projection_ref_id"]][0]["transfer_basis"],
                                }
                            ]
                            if card_types
                            else []
                        ),
                        "missing_admission_evidence": missing,
                        "claim_basis": "explicit_owner_statement",
                        "route_classification": (
                            "person_knowledge"
                            if card_types
                            else "project_or_route_knowledge"
                        ),
                        "disposition": (
                            "deep_extract"
                            if status == "admitted_work_candidate"
                            else "accumulate_evidence"
                            if status == "unbound_work_candidate"
                            else "negative"
                        ),
                        "short_reason": "bounded golden decision",
                        "risk_flags": [],
                        "gate_results": {
                            "work_scope": True,
                            "real_query": bool(card_types),
                            "person_difference": bool(card_types),
                            "cross_context_value": bool(card_types),
                            "action_delta": bool(card_types),
                            "route_non_duplication": bool(card_types),
                            "useful_structure": bool(card_types),
                            "transfer_safety": transfer_safe,
                        },
                    }
                )
            windows.append(
                {
                    "projection_ref_id": projection_payload[
                        "projection_ref_id"
                    ],
                    "anchors": anchors,
                    "window_risk_flags": [],
                }
            )
        return {"windows": windows}

    llm.admission_batch = admission_batch  # type: ignore[method-assign]
    prepared = engine._prepare_batch_admissions(
        [value],
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="real-product-discussion-golden",
    )[value["projection_digest"]]

    assert [item.status for item in prepared] == [
        "admitted_work_candidate",
        "admitted_work_candidate",
        "unbound_work_candidate",
        "rejected",
        "rejected",
    ]
    assert [item.card_types for item in prepared[:3]] == [
        ["user_judgment_lens"],
        ["user_judgment_lens"],
        ["user_collaboration_protocol"],
    ]
    assert len({item.anchor_id for item in prepared}) == 5


def test_oversized_claimed_admission_batch_makes_bounded_cross_cycle_progress(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    values = [
        numbered_projection(identity, workspace, index)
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
    for index in range(1, 8):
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
    assert all(
        count <= ADMISSION_MAX_ANCHORS_PER_CALL
        for count in llm.admission_anchor_counts
    )
    with sqlite3.connect(engine.store.db_path) as connection:
        reservations = connection.execute(
            "SELECT reserved_input_tokens, state FROM budget_reservations "
            "WHERE operation='admission_batch' ORDER BY created_at"
        ).fetchall()
    assert len(reservations) == llm.admission_calls
    assert all(
        int(tokens) <= ADMISSION_MAX_INPUT_TOKENS_PER_CALL
        for tokens, _state in reservations
    )
    assert {state for _tokens, state in reservations} == {"settled"}


def test_parallel_admission_provider_failure_is_projection_scoped(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    values = [
        numbered_projection(identity, workspace, index)
        for index in (816, 817)
    ]
    original_admission = llm.admission_batch
    lock = threading.Lock()
    invocation = 0

    def fail_one_group(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        nonlocal invocation
        with lock:
            invocation += 1
            current = invocation
        if current == 1:
            raise PluginLLMError("transient_parallel_pack_failure")
        return original_admission(
            payload,
            max_completion_tokens=max_completion_tokens,
        )

    llm.admission_batch = fail_one_group  # type: ignore[method-assign]
    prepared = engine._prepare_batch_admissions(
        values,
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="projection-scoped-provider-failure",
    )

    all_digests = {value["projection_digest"] for value in values}
    assert invocation == 2
    assert len(prepared) == 1
    assert len(prepared.failures) == 1
    assert set(prepared).isdisjoint(prepared.failures)
    assert {*prepared, *prepared.failures} == all_digests
    assert isinstance(next(iter(prepared.failures.values())), PluginLLMError)


def test_maximum_single_projection_is_full_text_sharded_without_material_loss(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 821)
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
    captured_lock = threading.Lock()
    original_admission = llm.admission_batch

    def capture(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        with captured_lock:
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
    normalized = reconstructed.replace("OWNER_EVIDENCE: ", "", 1)
    assert len(normalized) == len(value["text"])
    assert Counter(normalized) == Counter(value["text"])
    with sqlite3.connect(engine.store.db_path) as connection:
        reservations = connection.execute(
            "SELECT reserved_input_tokens FROM budget_reservations "
            "WHERE operation='admission_batch'"
        ).fetchall()
    assert len(reservations) >= 2
    assert all(
        int(row[0]) <= ADMISSION_MAX_INPUT_TOKENS_PER_CALL
        for row in reservations
    )


def test_large_first_projection_does_not_starve_later_small_projection(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    large = numbered_projection(identity, workspace, 831)
    small = numbered_projection(identity, workspace, 832)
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
    captured_material = [
        "\n".join(
            str(safe_slice["text"])
            for item in payload["projections"]
            for safe_slice in item["safe_slices"]
        )
        for payload in captured
    ]
    assert any("心流" in material for material in captured_material)
    assert any("Unity 技术方法" in material for material in captured_material)
    assert all(
        "source_projection_ref_id" not in item
        for payload in captured
        for item in payload["projections"]
    )


def test_partial_admission_shards_replay_after_settlement_crash_without_recall(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 841)
    value["text"] = "".join(
        "Unity 技术方法" + "甲" * 780 + "。" for _ in range(60)
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    first = engine._prepare_batch_admissions(
        [value],
        principal=principal,
        workspace=workspace,
        cycle_id="partial-shard-cycle-a",
    )
    assert first == {}
    assert llm.admission_calls == 3
    calls_after_first = llm.admission_calls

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
    assert calls_after_first < llm.admission_calls <= (
        calls_after_first + 3
    )
    calls_after_crash = llm.admission_calls

    monkeypatch.setattr(engine.store, "settle_budget", original_settle)
    replayed: dict[str, list[Any]] = {}
    for index in range(1, 8):
        replayed.update(
            engine._prepare_batch_admissions(
                [value],
                principal=principal,
                workspace=workspace,
                cycle_id=f"partial-shard-replay-{index}",
            )
        )
        if value["projection_digest"] in replayed:
            break

    assert value["projection_digest"] in replayed
    assert llm.admission_calls >= calls_after_crash
    assert len(
        {operation_id for operation_id, _limit in llm.admission_invocations}
    ) == llm.admission_calls
    with sqlite3.connect(engine.store.db_path) as connection:
        effects = connection.execute(
            "SELECT payload_state, result_json FROM llm_effects "
            "ORDER BY created_at, operation_key"
        ).fetchall()
    assert effects
    assert {state for state, _payload in effects} == {"compacted"}
    assert {payload for _state, payload in effects} == {"{}"}


def test_user_projection_preemption_releases_only_resumed_window(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    processed_origins: list[str] = []

    def process_origin(batch, **value):
        value["execution_guard"]()
        processed_origins.append(str(batch[0]["origin_window_id_hash"]))
        return {
            "status": "ok",
            "processed": [str(batch[0]["processing_unit_id"])],
            "deferred": [],
            "continuations": [],
            "failed": [],
        }

    monkeypatch.setattr(
        engine,
        "_process_origin_projection_batch",
        process_origin,
    )
    exact_checks: list[str] = []

    def authority_guard(*, origin_window_id_hash: str = "") -> None:
        if origin_window_id_hash:
            exact_checks.append(origin_window_id_hash)
        if origin_window_id_hash == "window-a":
            raise LeaseLostError("origin_window_became_active")

    batch = [
        {
            "processing_unit_id": "unit-a",
            "lease_token": "lease-a",
            "activity_generation": 2,
            "origin_window_id_hash": "window-a",
        },
        {
            "processing_unit_id": "unit-b",
            "lease_token": "lease-b",
            "activity_generation": 3,
            "origin_window_id_hash": "window-b",
        },
        {
            "processing_unit_id": "unit-history",
            "lease_token": "lease-history",
            "activity_generation": 0,
            "origin_window_id_hash": "window-active-but-conservative",
        },
    ]

    result = engine._process_claimed_projection_batch(
        batch,
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        policies=LocalPolicies(),
        cycle_id="window-authority-cycle",
        execution_guard=authority_guard,
    )

    assert [
        [str(item["processing_unit_id"]) for item in release["projections"]]
        for release in runtime.releases
    ] == [["unit-a"]]
    assert processed_origins == ["window-b", "window-active-but-conservative"]
    assert exact_checks == ["window-a", "window-b"]
    assert result["released"][0]["processing_unit_id"] == "unit-a"
    assert result["processed"] == ["unit-b", "unit-history"]


def test_user_history_triage_forwards_window_selectors(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )

    class SelectorRuntime(FakeConversationRuntime):
        def __init__(self) -> None:
            super().__init__()
            self.queries: list[tuple[str, dict[str, Any]]] = []

        def due_history_triage_work(self, **value: Any) -> dict[str, Any]:
            self.queries.append(("due", value))
            return {"status": "due", "due_count": 1, "pending_count": 1}

        def claim_history_triage_batch(self, **value: Any) -> list[dict[str, Any]]:
            self.queries.append(("claim", value))
            return []

    runtime = SelectorRuntime()
    engine.conversation_runtime = runtime
    result = engine._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=lambda **_kwargs: None,
        origin_window_id_hash="window-b",
        excluded_origin_window_id_hashes=("window-a",),
    )

    assert result["reason"] == "history_triage_claim_race"
    assert [kind for kind, _value in runtime.queries] == ["due", "claim"]
    assert all(
        value["origin_window_id_hash"] == "window-b"
        and value["excluded_origin_window_id_hashes"] == ("window-a",)
        for _kind, value in runtime.queries
    )


def test_user_history_triage_releases_only_window_resumed_after_llm(
    tmp_path: Path,
) -> None:
    engine, _repository, runtime, _llm, identity, workspace = make_engine(tmp_path)
    resumed_after_llm = False

    class ResumingTriageLLM(MultiAnchorLLM):
        def triage_history_windows(
            self,
            windows: list[dict[str, Any]],
        ) -> list[dict[str, str]]:
            nonlocal resumed_after_llm
            if any(item["binding_id"] == "binding-a" for item in windows):
                resumed_after_llm = True
            return super().triage_history_windows(windows)

    engine.llm = ResumingTriageLLM()
    runtime.triage_items = [
        {
            "binding_id": "binding-a",
            "preview_digest": "digest-a",
            "preview": {},
            "lease_token": "lease-a",
            "activity_generation": 2,
            "origin_window_id_hash": "window-a",
        },
        {
            "binding_id": "binding-b",
            "preview_digest": "digest-b",
            "preview": {},
            "lease_token": "lease-b",
            "activity_generation": 3,
            "origin_window_id_hash": "window-b",
        },
        {
            "binding_id": "binding-history",
            "preview_digest": "digest-history",
            "preview": {},
            "lease_token": "lease-history",
            "activity_generation": 0,
            "origin_window_id_hash": "window-a",
        },
    ]
    exact_checks: list[str] = []

    def authority_guard(*, origin_window_id_hash: str = "") -> None:
        if not origin_window_id_hash:
            return
        exact_checks.append(origin_window_id_hash)
        if resumed_after_llm and origin_window_id_hash == "window-a":
            raise LeaseLostError("origin_window_became_active")

    result = engine._drain_history_triage_batch(
        identity,
        workspace,
        execution_guard=authority_guard,
    )

    assert [item["binding_id"] for item in runtime.triage_continuations] == [
        "binding-a"
    ]
    assert [item["binding_id"] for item in runtime.triage_commits] == [
        "binding-b",
        "binding-history",
    ]
    assert exact_checks.count("window-a") == 2
    assert exact_checks.count("window-b") == 2
    assert result["released"] == [
        {
            "binding_id": "binding-a",
            "origin_window_id_hash": "window-a",
        }
    ]
    assert [item["binding_id"] for item in result["processed"]] == [
        "binding-b",
        "binding-history",
    ]


def test_user_card_lease_keys_converge_different_candidates_on_same_resource(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    value = projection(identity, workspace)
    decisions = engine._prepare_batch_admissions(
        [value],
        principal=AuthenticatedPrincipal.from_identity(identity),
        workspace=workspace,
        cycle_id="card-key-cycle",
    )[value["projection_digest"]]
    admitted = next(item for item in decisions if item.card_types)
    sibling = deepcopy(admitted)
    sibling.knowledge_candidate_ref = "knowledge-candidate-sibling"
    existing = [{"local_resource_id": "local-user-card-a"}]

    first_keys = user_card_convergence_semantic_keys([admitted], existing)
    second_keys = user_card_convergence_semantic_keys([sibling], existing)

    assert "card-resource:local-user-card-a" in first_keys
    assert "card-resource:local-user-card-a" in second_keys


def test_user_evidence_uses_work_episode_across_governance_slices(
    tmp_path: Path,
) -> None:
    engine, _repository, _runtime, _llm, identity, workspace = make_engine(
        tmp_path
    )
    principal = AuthenticatedPrincipal.from_identity(identity)
    first_projection = projection(identity, workspace)
    decisions = engine._prepare_batch_admissions(
        [first_projection],
        principal=principal,
        workspace=workspace,
        cycle_id="episode-boundary-cycle",
    )[first_projection["projection_digest"]]
    admitted = next(item for item in decisions if item.card_types)
    second_projection = dict(first_projection)
    second_projection.update(
        {
            "processing_unit_id": "processing-unit-second-slice",
            "projection_digest": sha256_text("projection-second-slice"),
            "content_digest": sha256_text("content-second-slice"),
            "cursor_range": "4:6",
            "cursor_upper_bound": 6,
            "governance_slice_id": "window-governance-slice-second",
        }
    )
    engine.store.begin_processing_unit(
        str(second_projection["processing_unit_id"]),
        owner_user_id=principal.user_id,
        projection_digest=str(second_projection["projection_digest"]),
    )
    engine.store.start_processing_attempt(
        str(second_projection["processing_unit_id"]),
        owner_user_id=principal.user_id,
    )

    first_claims = engine._commit_evidence(admitted, first_projection, principal)
    second_claims = engine._commit_evidence(admitted, second_projection, principal)

    assert {
        item.episode_boundary_ref for item in [*first_claims, *second_claims]
    } == {"work-episode-a"}
    assert len(
        {item.episode_id for item in [*first_claims, *second_claims]}
    ) == 1


def test_maximum_legal_projection_deep_shards_converge_without_loss(
    tmp_path: Path,
) -> None:
    engine, repository, _runtime, llm, identity, workspace = make_engine(
        tmp_path
    )
    value = numbered_projection(identity, workspace, 851)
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
                    f"workflow-{payload['operation_id']}-{anchor['anchor_id']}"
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
    expected_anchor_count = len(engineering_safe_work_slices(value["text"]))
    assert len(admitted) == expected_anchor_count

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
                "candidate_anchors": [
                    str(item["candidate_anchor"])
                    for item in payload["admissions"]
                ],
                "admission_aliases": [
                    str(item["admission_alias"])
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
        raw = original_deep(
            payload,
            max_completion_tokens=max_completion_tokens,
        )
        # Formal identities are derived from the deep semantic claim, not
        # the broad Admission group.  Keep this capacity test's promised
        # 81 claims distinct at that authoritative layer as well.
        candidate_anchor_by_alias = {
            str(item["admission_alias"]): str(item["candidate_anchor"])
            for item in payload["admissions"]
        }
        for card in raw["cards"]:
            card["normalized_candidate"] = (
                f"{card['normalized_candidate']}:"
                f"{candidate_anchor_by_alias[card['admission_alias']]}"
            )
        return raw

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
        except UserDistillationContinuationRequired as exc:
            assert str(exc) == "deep_subunits_pending"
            continue
        break

    assert result is not None
    assert result["status"] == "formal_cards_created"
    assert len(result["cards"]) == expected_anchor_count
    assert len(
        repository.list_assets("user_distillation")
    ) == expected_anchor_count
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
        candidate_anchor
        for item in deep_batches
        for candidate_anchor in item["candidate_anchors"]
    ]
    assert len(covered) == len(set(covered)) == len(admitted)
    assert set(covered) == {item.candidate_anchor for item in admitted}
    assert all(
        item["admission_aliases"]
        == [f"d{index}" for index in range(1, len(item["admission_aliases"]) + 1)]
        for item in deep_batches
    )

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
    assert all(
        int(tokens) <= DEEP_MAX_INPUT_TOKENS_PER_CALL
        for tokens, _state in reservations
    )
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
    value = numbered_projection(identity, workspace, 852)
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

    deep_material_batches: list[list[str]] = []
    original_deep = llm.deep_extract

    def capture_deep(
        payload: dict[str, Any],
        *,
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        deep_material_batches.append(
            [
                str(item["text"])
                for item in payload["materials"]
            ]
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
    covered_materials = [
        material
        for batch in deep_material_batches
        for material in batch
    ]
    assert len(covered_materials) == len(
        set(covered_materials)
    ) == 8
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
    value = numbered_projection(identity, workspace, 853)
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
