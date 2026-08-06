from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

import pytest

from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    owner_team_handbook_scope_ref,
)
from shared_context.contracts.handbook import LOCAL_USER_HANDBOOK_INDEX_VERSION
from shared_context.contracts.utils import sha256_text, stable_id
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactRouteView,
    stable_full_file_version,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.user_handbook import (
    LocalUserHandbookIndex,
    _index_bytes,
)
from shared_context.plugin.user_distillation.engine import safe_card_metadata
from shared_context.plugin.user_distillation.models import (
    EvidenceClaim,
    KnowledgeCardDraft,
    ScopeApplication,
)


OWNER = "gz1001"


class UnavailableCentral:
    def search_user_handbook(self, _query: dict[str, Any], *, limit: int):
        del limit
        raise ConnectionError("central-offline")

    def read_user_handbook_card(self, _request: dict[str, Any]):
        raise ConnectionError("central-offline")


class UnknownCentral:
    def search_user_handbook(self, _query: dict[str, Any], *, limit: int):
        del limit
        return {"status": "unknown", "results": [], "count": 0}


def test_local_index_preserves_short_title_ngrams_with_long_anchor() -> None:
    content = _index_bytes(
        OWNER,
        [
            {
                "candidate_ref_id": "local:flow:1",
                "owner_user_id": OWNER,
                "resource_type": "user_lexicon_entry",
                "title": "“硬切”与“阅读心流”",
                "summary": "owner 使用阅读心流表达连贯且不跳跃的理解路径。",
                "work_domain": "production_collaboration",
                "candidate_anchor": (
                    "硬切指仅按结构边界机械拆分材料却没有重新设计连贯的阅读路径"
                    "阅读心流要求在不丢失原设计的前提下重新编排内容"
                ),
                "domain_tags": ["文档编排"],
                "transferable_application_contexts": ["长文档拆分"],
                "person_specific_delta": "owner 会额外检查阅读路径。",
                "problem_types": ["阅读路径断裂"],
                "question_types": ["interpret_expression"],
                "future_use_questions": ["他说心流时是什么意思？"],
                "governed_scope_refs": [],
                "confirmation_state": "inferred",
                "maintenance_state": "clean",
                "method_components": [],
                "local_resource_id": "lcard-flow",
                "local_revision": 1,
                "local_content_hash": sha256_text("flow"),
                "updated_at": "2026-07-22T00:00:00+08:00",
            }
        ],
    )
    connection = sqlite3.connect(":memory:")
    try:
        connection.deserialize(content)
        count = connection.execute(
            "SELECT COUNT(*) FROM postings WHERE owner_user_id=? AND term=?",
            (OWNER, "心流"),
        ).fetchone()[0]
    finally:
        connection.close()

    assert count == 1


def _scope(sidecar: LocalSidecar, owner: str = OWNER) -> ScopeApplication:
    identity = sidecar.state.get_identity()
    assert identity is not None and identity.user_id == owner
    scope = sidecar.scope_directory.resolve_owner_private_scope(
        AuthenticatedPrincipal.from_identity(identity)
    )
    return ScopeApplication(
        scope_ref=scope.scope_ref,
        scope_role="primary",
        transfer_basis="current_work_application",
        expected_acl_version=scope.acl_version,
        observed_scope_lifecycle_epoch=scope.lifecycle_epoch,
    )


def _claim(sidecar: LocalSidecar, claim_id: str, card_type: str) -> EvidenceClaim:
    key_id, digest = sidecar.user_distillation_store.source_hmac_digest(
        owner_user_id=OWNER,
        source_ref_id=f"source-{claim_id}",
        source_generation=1,
        cursor_range="1:2",
        projection_digest=f"projection-{claim_id}",
    )
    claim = EvidenceClaim(
        claim_id=claim_id,
        owner_user_id=OWNER,
        candidate_anchor=f"anchor-{claim_id}",
        card_type=card_type,
        safe_summary="Owner explicitly described a reusable work method.",
        evidence_mode="explicit_owner_statement",
        claim_basis="explicit_owner_statement",
        cluster_id=f"cluster-{claim_id}",
        episode_id=f"episode-{claim_id}",
        episode_boundary_ref=f"boundary-{claim_id}",
        episode_slice_ref=f"safe-slice-{claim_id}",
        source_ref_id=f"source-{claim_id}",
        source_generation=1,
        source_range_class="message_cursor_range",
        source_hmac_digest=digest,
        hmac_key_id=key_id,
        projection_version="user-work-anchor.v3",
        occurred_at="2026-07-15T10:00:00+08:00",
        scope_applications=[_scope(sidecar)],
        source_cursor_from=1,
        source_cursor_to=2,
        source_projection_digest=f"projection-{claim_id}",
    )
    sidecar.user_distillation_store.append_evidence(claim)
    return claim


def test_empty_local_handbook_is_healthy_unknown_without_building_index(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()

    local = sidecar.local_user_handbook.search(
        OWNER,
        {"text": "no evidence yet"},
        limit=8,
    )
    fused = sidecar.search_user_handbook(
        OWNER,
        text="no evidence yet",
    )

    assert local["status"] == "unknown"
    assert local["reason"] == "insufficient_owner_specific_evidence"
    assert local["retryable"] is False
    assert local["candidate_scanned"] == 0
    assert local["catalog_version"] == "local-user-handbook:0:empty"
    assert not sidecar.local_user_handbook.index_path.exists()
    assert fused["status"] == "unknown"
    assert fused["partial_reasons"] == []
    assert fused["sources"]["local"]["status"] == "unknown"


def _install_card(
    sidecar: LocalSidecar,
    *,
    local_id: str = "lcard-local-method",
    marker: str = "LOCAL_METHOD_TOKEN",
    canonical_id: str = "",
    canonical_revision: int = 0,
    method_components: list[dict[str, Any]] | None = None,
    title: str = "Local method",
    summary: str = "",
    candidate_anchor: str = "local method",
    resource_type: str = "user_method_playbook",
    content_body: str = "",
    person_specific_delta: str = "",
    work_domain: str = "technology",
    domain_tags: list[str] | None = None,
    transferable_application_contexts: list[str] | None = None,
    origin_examples: list[str] | None = None,
    problem_types: list[str] | None = None,
    question_types: list[str] | None = None,
    scope_applications: list[ScopeApplication] | None = None,
) -> tuple[KnowledgeCardDraft, Any]:
    claim = _claim(sidecar, f"claim-{local_id}", resource_type)
    default_body = (
        f"## 步骤\n{marker}\n\n"
        "## 质量门\n使用精确版本验证。\n\n"
        "## 停止条件\n关键结果已经验证。\n\n"
        "## 个人归属依据\nowner 在多个工作回合中重复采用该方法。"
    )
    body = content_body or default_body
    card = KnowledgeCardDraft(
        local_resource_id=local_id,
        owner_user_id=OWNER,
        resource_type=resource_type,
        title=title,
        summary=summary or f"Reusable local method {marker}",
        work_domain=work_domain,
        candidate_anchor=candidate_anchor,
        candidate_identity=f"identity-{local_id}",
        content_body=body,
        scope_applications=list(scope_applications or [_scope(sidecar)]),
        evidence_refs=[claim.claim_id],
        transferable_application_contexts=list(
            transferable_application_contexts or ["技术方法协作"]
        ),
        origin_examples=list(
            origin_examples or [f"{title} 的实际工作记录"]
        ),
        person_specific_delta=person_specific_delta
        or "owner 会把步骤、精确质量门和停止条件组合成稳定的工作方法。",
        domain_tags=list(domain_tags or [marker]),
        problem_types=list(problem_types or ["learn_new_framework"]),
        question_types=list(question_types or ["apply_method"]),
        future_use_questions=["How should this local method be applied?"],
        method_components=list(method_components or []),
        claim_basis="explicit_owner_statement",
        extraction_confidence=1.0,
    )
    card.validate()
    manifest = safe_card_metadata(card)
    repository = sidecar.local_generated_assets
    if canonical_id:
        _, revision, _ = repository.attach_canonical_base(
            "user_distillation",
            local_id,
            card.resource_type,
            OWNER,
            canonical_resource_id=canonical_id,
            exact_canonical_revision=canonical_revision,
            exact_canonical_content_hash=card.content_hash,
            content=body,
            manifest=manifest,
            attachment_id=f"attach-{local_id}",
        )
        binding_status = "bound"
    else:
        repository.create_asset(
            "user_distillation",
            card.resource_type,
            OWNER,
            local_resource_id=local_id,
            manifest=manifest,
        )
        revision = repository.append_local_revision(
            "user_distillation",
            local_id,
            body,
            processing_unit_id=f"unit-{local_id}",
            route_payload={"manifest": manifest},
        )
        binding_status = "local_only"
    sidecar.user_distillation_store.record_card_control(
        card,
        revision.local_revision,
        revision.local_content_hash,
        canonical_resource_id=canonical_id,
        accepted_canonical_revision=canonical_revision,
        accepted_canonical_content_hash=card.content_hash if canonical_id else "",
        binding_status=binding_status,
    )
    return card, revision


def _sidecar(tmp_path: Path) -> LocalSidecar:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity(OWNER, team_id="team-a")
    changed = sidecar.set_personal_permissions(
        upload_enabled=False,
        confirmed_by_user=True,
    )
    assert changed["status"] == "ok"
    return sidecar


def test_sidecar_construction_with_existing_identity_does_not_maintain_handbook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    bootstrap = LocalSidecar(home, team)
    bootstrap.state.register_identity(OWNER, team_id="team-a")
    maintenance_calls: list[str] = []
    monkeypatch.setattr(
        LocalUserHandbookIndex,
        "maintenance_rebuild_if_needed",
        lambda _self, owner_user_id: maintenance_calls.append(owner_user_id),
    )

    rebuilt = LocalSidecar(home, team)

    assert rebuilt.state.get_identity() is not None
    assert maintenance_calls == []


def test_owner_search_lazily_maintains_local_handbook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()
    _install_card(sidecar, marker="LAZY_OWNER_SEARCH_TOKEN")
    maintenance_calls: list[str] = []
    original = sidecar._maintain_local_user_handbook

    def maintain(owner_user_id: str) -> dict[str, Any]:
        maintenance_calls.append(owner_user_id)
        return original(owner_user_id)

    monkeypatch.setattr(sidecar, "_maintain_local_user_handbook", maintain)

    found = sidecar.search_user_handbook(
        OWNER,
        text="LAZY_OWNER_SEARCH_TOKEN",
    )

    assert maintenance_calls == [OWNER]
    assert found["status"] == "ok"
    assert found["sources"]["local"]["status"] == "ok"
    assert found["results"][0]["local_resource_id"] == (
        "lcard-local-method"
    )


def test_shared_handbook_consume_never_maintains_owner_local_index(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    sidecar.team = UnknownCentral()
    monkeypatch.setattr(
        sidecar,
        "_maintain_local_user_handbook",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("shared consume must not maintain local handbook")
        ),
    )

    result = sidecar.consume_shared_user_handbook(
        "gz1002",
        question_types=["apply_method"],
        text="Apply the teammate's method to this task.",
        retrieval_query="method execution steps",
        workspace_path=str(tmp_path),
        focus_mode="broad",
        focus_identity="",
    )

    assert result["status"] == "unknown"
    assert result["selected_card"] == {}
    assert not sidecar.local_user_handbook.index_path.exists()


def test_shared_broad_consume_does_not_select_lexical_first_on_ranking_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    candidate = {
        "candidate_ref_id": "candidate-a",
        "canonical_resource_id": "lart_candidate_a",
        "owner_user_id": "gz1002",
        "resource_type": "user_method_playbook",
        "title": "候选方法",
        "summary": "候选摘要",
        "handbook_read_selector": {
            "selector_version": "user_handbook_read_selector.v1",
            "source": "central",
            "owner_user_id": "gz1002",
            "canonical_resource_id": "lart_candidate_a",
            "exact_revision": 1,
            "expected_content_hash": "sha256:" + "a" * 64,
            "scope_ref": "owner_team_handbook:team-a:gz1002",
            "grant_id": "grant-a",
        },
    }
    monkeypatch.setattr(
        sidecar,
        "search_user_handbook",
        lambda *_args, **_kwargs: {
            "status": "partial",
            "reason": "handbook_rerank_budget_exhausted",
            "results": [candidate],
            "count": 1,
            "ranking_resolution": "deadline_exhausted",
            "ranking_reason": "handbook_rerank_budget_exhausted",
            "semantic_applied": False,
            "deterministic_fallback": False,
            "deadline_exhausted": True,
            "clarification_questions": ["你更希望优先看哪一种方法？"],
        },
    )

    def fail_exact_read(*_args, **_kwargs):
        raise AssertionError("ambiguous broad result must not exact-read")

    monkeypatch.setattr(sidecar, "read_user_handbook_card", fail_exact_read)
    result = sidecar.consume_shared_user_handbook(
        "gz1002",
        question_types=["apply_method"],
        text="把同事的方法应用到当前任务",
        retrieval_query="当前任务的方法选择",
        workspace_path=str(tmp_path),
        focus_mode="broad",
        focus_identity="",
    )

    assert result["status"] == "partial"
    assert result["selected_card"] == {}
    assert result["ranking_resolution"] == "deadline_exhausted"
    assert result["alternative_candidates"][0]["title"] == "候选方法"


def test_local_only_card_is_maintained_searched_and_progressively_read(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnavailableCentral()
    _install_card(sidecar)
    maintained = sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    assert maintained["status"] == "rebuilt"

    found = sidecar.search_user_handbook(
        OWNER,
        text="LOCAL_METHOD_TOKEN",
        problem_types=["learn_new_framework"],
    )
    assert found["status"] == "partial"
    assert found["retryable"] is True
    assert found["sources"]["local"]["status"] == "ok"
    assert found["sources"]["central"]["status"] == "central_unavailable"
    assert found["sources"]["central"]["ranking_resolution"] == "not_needed"
    assert found["sources"]["central"]["deterministic_fallback"] is False
    assert found["sources"]["central"]["deadline_exhausted"] is False
    assert found["count"] == 1
    assert found["results"][0]["central_freshness_unverified"] is True
    assert "canonical_freshness_unverified" not in found["results"][0]
    selector = found["results"][0]["handbook_read_selector"]
    assert selector["source"] == "local"
    searched = sidecar.read_user_handbook_card(
        selector,
        operation="search",
        query="LOCAL_METHOD_TOKEN",
    )
    assert searched["status"] == "readable_now"
    assert searched["loaded_mode"] == "search"
    assert searched["match_count"] == 1
    assert "content" not in searched
    ranged = sidecar.read_user_handbook_card(
        selector,
        operation="line_range",
        start_line=1,
        line_count=2,
    )
    assert ranged["line_count"] == 2
    assert ranged["end_line"] == 2
    assert "content" not in ranged


def test_consumption_interprets_exact_lexicon_context_without_returning_body(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnavailableCentral()
    body = """# 心流

## 人物差异

这里关注跨语境的连续理解和行动路径，不是普通的专注状态。

## 核心含义

减少理解和行动路径中的断点，并保持连续推进。

## 语境义项

### 技术文档

阅读结构连续、有推导且不跳跃。

**语境选择信号**

- 正在评价章节结构和阅读路径

**行动翻译**

- 重排章节并补足概念前置和转场

### 产品页面

用户能自然理解当前状态、动作和下一步。

**语境选择信号**

- 正在评价页面操作路径

**行动翻译**

- 强化信息层级、默认路径和操作反馈

## 常见误解

- 不等于长时间专注或单纯视觉流畅

## 边界与反例

- 必要的风险确认不属于无意义打断

## 行动翻译

- 先定位理解或操作路径中的断点

## 避免误解的澄清问题

- 这里是在说文档阅读、页面操作还是 Agent 协作？
"""
    _install_card(
        sidecar,
        local_id="lcard-heart-flow",
        title="心流",
        summary="跨语境保持理解和行动连续。",
        candidate_anchor="心流",
        resource_type="user_lexicon_entry",
        content_body=body,
        person_specific_delta=(
            "这里关注跨语境的连续理解和行动路径，不是普通的专注状态。"
        ),
        work_domain="production_collaboration",
        problem_types=["interpret_owner_expression"],
        question_types=["interpret_expression"],
    )
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)

    result = sidecar.consume_user_handbook(
        OWNER,
        question_type="interpret_expression",
        text="他说这个技术文档没有心流，我应该怎么改？",
        terms=["心流"],
    )

    assert result["status"] == "partial"
    assert result["answer_schema"] == (
        "user_handbook_interpret_expression.v1"
    )
    assert result["answer"]["selected_contexts"] == ["技术文档"]
    assert result["answer"]["recommended_actions"] == [
        "重排章节并补足概念前置和转场",
        "先定位理解或操作路径中的断点",
    ]
    assert result["raw_card_body_returned"] is False
    assert "content" not in result
    assert result["evidence_contract"]["must_not_speak_as_owner"] is True

    # Owner-facing consumption may use a local formal card while Central is
    # offline, but Assist Professional Lens is a teammate-facing mode and
    # must fail closed instead of inheriting that owner-private fallback.
    sidecar.state.enable_workspace(tmp_path)
    assist_result = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("interpret_expression",),
        text="他说这个技术文档没有心流，我应该怎么改？",
        retrieval_query="",
        focus_mode="named",
        focus_identity="心流",
        workspace_path=str(tmp_path),
    )
    assert assist_result["status"] == "unknown"
    assert assist_result["answer"] == {}
    assert assist_result["selected_card"] == {}


def test_consumption_returns_unknown_and_clarification_without_owner_evidence(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()

    result = sidecar.consume_user_handbook(
        OWNER,
        question_type="collaborate_with",
        text="他说先停，我现在应该做什么？",
    )

    assert result["status"] == "unknown"
    assert result["answer"] == {}
    assert result["clarification_questions"]
    assert result["raw_evidence_read"] is False


def test_assist_handbook_requires_enabled_workspace_and_exact_owner_team_scope(
    tmp_path: Path,
) -> None:
    class ObservingCentral:
        def __init__(self) -> None:
            self.queries: list[dict[str, Any]] = []

        def search_user_handbook(
            self,
            query: dict[str, Any],
            *,
            limit: int,
        ) -> dict[str, Any]:
            self.queries.append({**query, "limit": limit})
            return {"status": "unknown", "results": [], "count": 0}

    sidecar = _sidecar(tmp_path)
    central = ObservingCentral()
    sidecar.team = central

    blocked = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("apply_method",),
        text="How should this method be applied?",
        retrieval_query="method application steps",
        focus_mode="broad",
        focus_identity="",
        workspace_path=str(tmp_path),
    )
    assert blocked["status"] == "forbidden"
    assert blocked["reason"] == "assist_workspace_not_enabled"
    assert central.queries == []

    sidecar.state.enable_workspace(tmp_path)
    long_goal = " ".join(
        f"task-constraint-{index}" for index in range(40)
    )
    consumed = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("apply_method",),
        text=long_goal,
        retrieval_query="method application steps",
        focus_mode="broad",
        focus_identity="",
        workspace_path=str(tmp_path),
    )
    assert consumed["answer"] == {}
    assert len(central.queries) == 1
    assert central.queries[0]["text"] == "method application steps"
    assert central.queries[0]["governed_scope_ref"] == (
        owner_team_handbook_scope_ref("team-a", OWNER)
    )


def test_assist_handbook_resolves_one_exact_card_across_compatible_types(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    selector = {
        "source": "central",
        "owner_user_id": OWNER,
        "canonical_resource_id": "canonical_judgment_frequency",
        "exact_revision": 1,
        "expected_content_hash": "sha256:" + "a" * 64,
        "scope_ref": owner_team_handbook_scope_ref("team-a", OWNER),
        "grant_id": "grant_judgment_frequency",
    }
    searches: list[dict[str, Any]] = []
    reads: list[dict[str, Any]] = []

    def search(owner_user_id: str, **kwargs: Any) -> dict[str, Any]:
        searches.append({"owner_user_id": owner_user_id, **kwargs})
        return {
            "status": "ok",
            "reason": "",
            "results": [
                {
                    "owner_user_id": OWNER,
                    "resource_type": "user_judgment_lens",
                    "title": "能力沉淀按独立任务计频",
                    "summary": "按独立任务观察重复需求。",
                    "confirmation_state": "inferred",
                    "maintenance_state": "clean",
                    "inferred": True,
                    "handbook_read_selector": selector,
                }
            ],
            "count": 1,
        }

    def read_exact(
        handbook_read_selector: dict[str, Any],
        **kwargs: Any,
    ) -> dict[str, Any]:
        reads.append(
            {"selector": dict(handbook_read_selector), **kwargs}
        )
        return {
            "status": "readable_now",
            "content": (
                "## 决策问题\n何时把重复需求沉淀为能力？\n\n"
                "## 判断信号优先级\n- 至少两个独立任务重复出现\n\n"
                "## 对协作者行动的影响\n- 同一长线程的返工不重复计频"
            ),
        }

    monkeypatch.setattr(sidecar, "search_user_handbook", search)
    monkeypatch.setattr(sidecar, "read_user_handbook_card", read_exact)

    result = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=(
            "understand_judgment",
            "interpret_expression",
            "apply_method",
        ),
        text=(
            "根据当前项目的正式工作事实找出唯一优先工作包，再应用 "
            "gz0777 已分享的“能力沉淀按独立任务计频”方法判断是否适合"
            "沉淀为团队可复用能力；正式事实优先，不按来源分段。"
        ),
        retrieval_query="",
        focus_mode="named",
        focus_identity="能力沉淀按独立任务计频",
        workspace_path=str(tmp_path),
    )

    assert result["status"] == "ok"
    assert result["question_type"] == "understand_judgment"
    assert result["selected_card"]["resource_type"] == (
        "user_judgment_lens"
    )
    assert result["answer"]["signal_priority"] == [
        "至少两个独立任务重复出现"
    ]
    assert len(searches) == 1
    assert searches[0]["question_type"] == ""
    assert searches[0]["text"] == "能力沉淀按独立任务计频"
    assert searches[0]["terms"] == ["能力沉淀按独立任务计频"]
    assert searches[0]["resource_types"] == [
        "user_judgment_lens",
        "user_lexicon_entry",
        "user_method_playbook",
    ]
    assert len(reads) == 1
    assert reads[0]["selector"] == selector


def test_assist_named_focus_skips_ranked_near_match_and_reads_exact_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    scope_ref = owner_team_handbook_scope_ref("team-a", OWNER)

    def candidate(title: str, suffix: str) -> dict[str, Any]:
        return {
            "owner_user_id": OWNER,
            "resource_type": "user_method_playbook",
            "title": title,
            "summary": f"Summary for {title}",
            "confirmation_state": "confirmed",
            "maintenance_state": "clean",
            "inferred": False,
            "handbook_read_selector": {
                "source": "central",
                "owner_user_id": OWNER,
                "canonical_resource_id": f"canonical_{suffix}",
                "exact_revision": 1,
                "expected_content_hash": "sha256:" + suffix * 64,
                "scope_ref": scope_ref,
                "grant_id": f"grant_{suffix}",
            },
        }

    wrong = candidate("提示词优化二段法", "b")
    exact = candidate("提示词优化三段法", "c")
    reads: list[dict[str, Any]] = []
    monkeypatch.setattr(
        sidecar,
        "search_user_handbook",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "reason": "",
            "results": [wrong, exact],
            "count": 2,
        },
    )

    def read_exact(selector: dict[str, Any], **_kwargs: Any) -> dict[str, Any]:
        reads.append(dict(selector))
        return {
            "status": "readable_now",
            "content": "## 步骤\n- 先明确目标\n- 再识别约束\n- 最后生成结果",
        }

    monkeypatch.setattr(sidecar, "read_user_handbook_card", read_exact)

    result = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("apply_method",),
        text="用 gz0777 的提示词优化三段法生成提示词",
        retrieval_query="",
        focus_mode="named",
        focus_identity="提示词优化三段法",
        workspace_path=str(tmp_path),
    )

    assert result["status"] == "ok"
    assert result["selected_card"]["title"] == "提示词优化三段法"
    assert reads == [exact["handbook_read_selector"]]


def test_assist_named_focus_without_exact_title_performs_no_exact_read(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    near_match = {
        "owner_user_id": OWNER,
        "resource_type": "user_method_playbook",
        "title": "提示词优化二段法",
        "summary": "名称相近但不是用户指定的方法。",
        "maintenance_state": "clean",
        "handbook_read_selector": {
            "source": "central",
            "owner_user_id": OWNER,
            "canonical_resource_id": "canonical_near_match",
            "exact_revision": 1,
            "expected_content_hash": "sha256:" + "d" * 64,
            "scope_ref": owner_team_handbook_scope_ref("team-a", OWNER),
            "grant_id": "grant_near_match",
        },
    }
    monkeypatch.setattr(
        sidecar,
        "search_user_handbook",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "reason": "",
            "results": [near_match],
            "count": 1,
        },
    )
    monkeypatch.setattr(
        sidecar,
        "read_user_handbook_card",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("near match must not be read")
        ),
    )

    result = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("apply_method",),
        text="用 gz0777 的提示词优化三段法生成提示词",
        retrieval_query="",
        focus_mode="named",
        focus_identity="提示词优化三段法",
        workspace_path=str(tmp_path),
    )

    assert result["status"] == "unknown"
    assert result["reason"] == "handbook_named_identity_not_found"
    assert result["selected_card"] == {}


def test_assist_named_focus_does_not_claim_missing_when_candidates_saturate(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    monkeypatch.setattr(
        sidecar,
        "search_user_handbook",
        lambda *_args, **_kwargs: {
            "status": "ok",
            "reason": "",
            "retryable": False,
            "truncated": False,
            "results": [{}, {}, {}],
            "count": 3,
        },
    )
    monkeypatch.setattr(
        sidecar,
        "read_user_handbook_card",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a saturated lookup must not perform an exact read")
        ),
    )

    result = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("apply_method",),
        text="用 gz0777 的提示词优化三段法生成提示词",
        retrieval_query="",
        focus_mode="named",
        focus_identity="提示词优化三段法",
        workspace_path=str(tmp_path),
    )

    assert result["status"] == "unknown"
    assert result["reason"] == "handbook_named_identity_lookup_unavailable"
    assert result["selected_card"] == {}


def test_assist_named_focus_central_outage_does_not_claim_title_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.state.enable_workspace(tmp_path)
    monkeypatch.setattr(
        sidecar,
        "search_user_handbook",
        lambda *_args, **_kwargs: {
            "status": "partial",
            "reason": (
                "handbook_search_sources_partial:"
                "URLError:connection_refused"
            ),
            "retryable": True,
            "results": [],
            "count": 0,
            "sources": {
                "local": {
                    "status": "not_applicable",
                    "reason": (
                        "assist_shared_handbook_requires_central_grant"
                    ),
                    "retryable": False,
                    "count": 0,
                    "truncated": False,
                },
                "central": {
                    "status": "central_unavailable",
                    "reason": "URLError:connection_refused",
                    "retryable": True,
                    "count": 0,
                    "truncated": False,
                },
            },
        },
    )
    monkeypatch.setattr(
        sidecar,
        "read_user_handbook_card",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("an unavailable lookup must not perform an exact read")
        ),
    )

    result = sidecar.assist_usage_ports.handbook.consume(
        subject_user_id=OWNER,
        question_types=("apply_method",),
        text="用 gz0777 的提示词优化三段法生成提示词",
        retrieval_query="",
        focus_mode="named",
        focus_identity="提示词优化三段法",
        workspace_path=str(tmp_path),
    )

    assert result["status"] == "unknown"
    assert result["reason"] == (
        "handbook_named_identity_lookup_unavailable"
    )
    assert result["retryable"] is True
    assert result["selected_card"] == {}


def test_named_focus_partial_mixed_lookup_does_not_claim_title_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    monkeypatch.setattr(
        sidecar,
        "search_user_handbook",
        lambda *_args, **_kwargs: {
            "status": "partial",
            "reason": "handbook_search_sources_partial:index_rebuilding",
            "retryable": False,
            "truncated": False,
            "results": [],
            "count": 0,
        },
    )
    monkeypatch.setattr(
        sidecar,
        "read_user_handbook_card",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("a partial lookup must not perform an exact read")
        ),
    )

    result = sidecar.consume_user_handbook(
        OWNER,
        question_type="apply_method",
        text="用提示词优化三段法生成提示词",
        _central_shared_only=False,
        _exact_identity_value="提示词优化三段法",
    )

    assert result["status"] == "unknown"
    assert result["reason"] == (
        "handbook_named_identity_lookup_unavailable"
    )
    assert result["retryable"] is False
    assert result["selected_card"] == {}


def test_local_origin_examples_do_not_drive_recall(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()
    _install_card(
        sidecar,
        local_id="lcard-origin-not-recall",
        marker="PERSON_METHOD_SIGNAL",
        title="低心智知识质量评估法",
        summary="按人物差异和行动价值筛选长期工作知识。",
        candidate_anchor="low cognitive knowledge quality review",
        transferable_application_contexts=["团队知识质量治理"],
        origin_examples=["共享上下文", "Route 3"],
        problem_types=["knowledge_quality"],
    )
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)

    by_origin = sidecar.search_user_handbook(OWNER, text="Route 3")
    by_transferable_context = sidecar.search_user_handbook(
        OWNER,
        text="团队知识质量治理",
    )

    assert by_origin["status"] == "unknown"
    assert by_origin["results"] == []
    assert by_transferable_context["status"] == "ok"
    assert by_transferable_context["results"][0]["origin_examples"] == [
        "共享上下文",
        "Route 3",
    ]


def test_attached_canonical_base_remains_local_when_central_is_unavailable(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnavailableCentral()
    _install_card(
        sidecar,
        canonical_id="canonical-local-base",
        canonical_revision=3,
        marker="ATTACHED_BASE_TOKEN",
    )
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    found = sidecar.search_user_handbook(OWNER, text="ATTACHED_BASE_TOKEN")
    assert found["status"] == "partial"
    assert found["retryable"] is True
    assert found["sources"]["central"]["status"] == "central_unavailable"
    assert found["results"][0]["central_freshness_unverified"] is True
    assert found["results"][0]["canonical_freshness_unverified"] is True
    selector = found["results"][0]["handbook_read_selector"]
    assert selector["source"] == "local"
    assert sidecar.read_user_handbook_card(selector)["status"] == "readable_now"


def test_local_cards_are_never_queried_for_another_owner(tmp_path: Path) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()
    _install_card(sidecar)
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    sidecar.local_user_handbook.search = lambda *_args, **_kwargs: (_ for _ in ()).throw(
        AssertionError("cross-owner local search")
    )
    found = sidecar.search_user_handbook("gz1002", text="LOCAL_METHOD_TOKEN")
    assert found["status"] == "unknown"
    assert found["sources"]["local"]["count"] == 0


def test_local_handbook_filters_exact_governed_scope_without_cross_scope_mix(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()
    alpha_scope = ScopeApplication(
        scope_ref="project:alpha",
        scope_role="primary",
        transfer_basis="current_work_application",
        expected_acl_version=1,
        observed_scope_lifecycle_epoch=1,
    )
    beta_scope = ScopeApplication(
        scope_ref="project:beta",
        scope_role="primary",
        transfer_basis="current_work_application",
        expected_acl_version=1,
        observed_scope_lifecycle_epoch=1,
    )
    _install_card(
        sidecar,
        local_id="lcard-scope-alpha",
        marker="SCOPED_METHOD_ALPHA",
        title="Scoped method alpha",
        scope_applications=[alpha_scope],
    )
    _install_card(
        sidecar,
        local_id="lcard-scope-beta",
        marker="SCOPED_METHOD_BETA",
        title="Scoped method beta",
        scope_applications=[beta_scope],
    )
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)

    alpha = sidecar.search_user_handbook(
        OWNER,
        text="Scoped method",
        governed_scope_ref="project:alpha",
    )
    beta = sidecar.search_user_handbook(
        OWNER,
        text="Scoped method",
        governed_scope_ref="project:beta",
    )

    assert [item["local_resource_id"] for item in alpha["results"]] == [
        "lcard-scope-alpha"
    ]
    assert alpha["results"][0]["governed_scope_refs"] == ["project:alpha"]
    assert [item["local_resource_id"] for item in beta["results"]] == [
        "lcard-scope-beta"
    ]
    assert beta["results"][0]["governed_scope_refs"] == ["project:beta"]


def test_local_handbook_scope_partition_filters_before_candidate_budget(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    index = sidecar.local_user_handbook

    def document(
        document_id: str,
        governed_scope_ref: str,
    ) -> dict[str, Any]:
        return {
            "candidate_ref_id": document_id,
            "owner_user_id": OWNER,
            "resource_type": "user_method_playbook",
            "title": "SCOPE_PARTITION_BUDGET_TOKEN",
            "summary": "same bounded recall token",
            "work_domain": "technology",
            "candidate_anchor": "scope partition method",
            "domain_tags": [],
            "problem_types": ["learn_new_framework"],
            "question_types": ["apply_method"],
            "future_use_questions": [],
            "governed_scope_refs": [governed_scope_ref],
            "confirmation_state": "owner_confirmed",
            "maintenance_state": "clean",
            "method_components": [],
            "local_resource_id": document_id,
            "local_revision": 1,
            "local_content_hash": sha256_text(document_id),
            "updated_at": "2026-07-16T00:00:00+00:00",
        }

    documents = [
        document(f"local:aaa-hidden-{index_value:03d}:1", "project:hidden")
        for index_value in range(300)
    ]
    documents.append(document("local:zzz-target:1", "project:target"))
    index.root.mkdir(parents=True, exist_ok=True)
    index.index_path.write_bytes(_index_bytes(OWNER, documents))
    source_state = index._source_state(OWNER)
    index.store.write_json(
        index.state_path,
        {
            "schema_version": LOCAL_USER_HANDBOOK_INDEX_VERSION,
            "owner_user_id": OWNER,
            "source_state": source_state,
            "catalog_version": "scope-budget-test",
        },
    )

    result = index.search(
        OWNER,
        {
            "text": "SCOPE_PARTITION_BUDGET_TOKEN",
            "governed_scope_ref": "project:target",
        },
        limit=8,
    )

    assert result["status"] == "ok"
    assert result["candidate_scanned"] == 1
    assert [item["candidate_ref_id"] for item in result["results"]] == [
        "local:zzz-target:1"
    ]


def test_local_handbook_v1_state_fails_closed_then_maintenance_rebuilds_v6(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()
    _install_card(sidecar, marker="V1_CLEAN_CUT_TOKEN")
    index = sidecar.local_user_handbook
    rebuilt = index.maintenance_rebuild_if_needed(OWNER)
    assert rebuilt["schema_version"] == LOCAL_USER_HANDBOOK_INDEX_VERSION
    stale_state = index.store.read_json(index.state_path, {})
    stale_state["schema_version"] = "local_user_handbook_index.v1"
    index.store.write_json(index.state_path, stale_state)

    unavailable = index.search(
        OWNER,
        {"text": "V1_CLEAN_CUT_TOKEN"},
        limit=8,
    )
    maintained = index.maintenance_rebuild_if_needed(OWNER)
    available = index.search(
        OWNER,
        {"text": "V1_CLEAN_CUT_TOKEN"},
        limit=8,
    )

    assert unavailable["status"] == "unknown"
    assert unavailable["reason"] == "local_handbook_search_index_unavailable"
    assert maintained["status"] == "rebuilt"
    assert maintained["schema_version"] == "local_user_handbook_index.v6"
    assert available["status"] == "ok"


def test_old_local_selector_is_stale_after_local_revision_advances(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    card, first = _install_card(sidecar)
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    old_selector = sidecar.search_user_handbook(
        OWNER, text="LOCAL_METHOD_TOKEN"
    )["results"][0]["handbook_read_selector"]
    updated = KnowledgeCardDraft(
        **{
            **card.__dict__,
            "content_body": card.content_body + "\nUPDATED_LOCAL_REVISION",
        }
    )
    revision = sidecar.local_generated_assets.append_local_revision(
        "user_distillation",
        card.local_resource_id,
        updated.content_body,
        processing_unit_id="unit-local-method-v2",
        expected_parent_revision=first.local_revision,
        expected_parent_content_hash=first.local_content_hash,
        route_payload={"manifest": safe_card_metadata(updated)},
    )
    sidecar.user_distillation_store.record_card_control(
        updated,
        revision.local_revision,
        revision.local_content_hash,
    )
    stale = sidecar.read_user_handbook_card(old_selector)
    assert stale["status"] == "stale"
    assert "content" not in stale


def test_exact_central_snapshot_is_covered_by_clean_local_snapshot(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    card, _ = _install_card(
        sidecar,
        canonical_id="canonical-same-snapshot",
        canonical_revision=4,
        marker="SAME_SNAPSHOT_TOKEN",
    )
    second, _ = _install_card(
        sidecar,
        local_id="lcard-local-method-second",
        canonical_id="canonical-same-snapshot",
        canonical_revision=4,
        marker="SAME_SNAPSHOT_TOKEN",
    )
    assert second.content_hash == card.content_hash
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)

    class ExactCentral:
        def search_user_handbook(self, _query, *, limit):
            del limit
            return {
                "status": "ok",
                "results": [
                    {
                        "candidate_ref_id": "central-same",
                        "canonical_resource_id": "canonical-same-snapshot",
                        "owner_user_id": OWNER,
                        "resolved_revision": 4,
                        "content_hash": card.content_hash,
                        "scope_ref": "",
                        "grant_id": "",
                        "title": "Central snapshot",
                        "updated_at": "2026-07-15T10:00:00+08:00",
                        "handbook_read_selector": {
                            "selector_version": "user_handbook_read_selector.v1",
                            "source": "central",
                            "owner_user_id": OWNER,
                            "canonical_resource_id": "canonical-same-snapshot",
                            "exact_revision": 4,
                            "expected_content_hash": card.content_hash,
                            "scope_ref": "",
                            "grant_id": "",
                        },
                    }
                ],
                "count": 1,
            }

    sidecar.team = ExactCentral()
    found = sidecar.search_user_handbook(OWNER, text="SAME_SNAPSHOT_TOKEN")
    assert found["count"] == 1
    selected = found["results"][0]
    assert selected["handbook_read_selector"]["source"] == "local"
    assert selected["canonical_resource_id"] == "canonical-same-snapshot"


def test_local_search_never_rebuilds_and_stale_catalog_fails_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    sidecar = _sidecar(tmp_path)
    card, _ = _install_card(sidecar)
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    asset = sidecar.local_generated_assets.get_asset(
        "user_distillation", card.local_resource_id
    )
    assert asset is not None
    sidecar.local_generated_assets.update_manifest(
        "user_distillation",
        card.local_resource_id,
        {**safe_card_metadata(card), "title": "Changed metadata"},
        expected_control_revision=asset.control_revision,
    )
    monkeypatch.setattr(
        sidecar.local_user_handbook,
        "rebuild",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            AssertionError("search-time rebuild")
        ),
    )
    result = sidecar.local_user_handbook.search(OWNER, {"text": "local"}, limit=8)
    assert result["status"] == "unknown"
    assert result["reason"] == "local_handbook_search_index_unavailable"


def test_local_method_component_uses_exact_owner_private_artifact(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    identity = sidecar.state.get_identity()
    assert identity is not None
    component_path = tmp_path / "learning-plan.md"
    component_path.write_text("# Plan\nLOCAL_COMPONENT_BODY", encoding="utf-8")
    version = stable_full_file_version(component_path)
    handle = sidecar.local_artifact_registry.resolve_or_register(
        ArtifactObservation(
            ArtifactPrincipal(identity.user_id, identity.local_device_id),
            "workspace_file",
            "repo:local-handbook",
            str(component_path),
            "learning-plan.md",
        ),
        version,
        ArtifactRouteClaim(
            "user_distillation",
            "method_component_ref",
            {"content_strategy": "local_only"},
        ),
    )
    owner_scope = sidecar.scope_directory.resolve_owner_private_scope(
        AuthenticatedPrincipal.from_identity(identity)
    )
    sidecar.local_artifact_registry.upsert_route_view(
        handle,
        ArtifactRouteView(
            "user_distillation",
            owner_scope.scope_ref,
                {
                    "resource_id": handle.local_artifact_id,
                    "resource_type": "template",
                    "title": "Learning plan",
                    "description": "Exact local learning plan component.",
                    "source": {
                        "metadata": {
                            "identity_kind": "local_artifact",
                            "local_artifact_id": handle.local_artifact_id,
                        }
                    },
                    "access": {
                        "discover": [f"user:{identity.user_id}"],
                        "read": [f"user:{identity.user_id}"],
                    },
                },
        ),
    )
    endpoint_ref = stable_id(
        "endpoint-artifact-binding",
        f"{identity.user_id}:{identity.local_device_id}:{handle.local_artifact_id}",
    )
    component = {
        "component_ref_id": "component-plan",
        "step_key": "plan",
        "component_slot_key": "learning-plan",
        "component_role": "learning_plan_template",
        "component_kind": "markdown",
        "requiredness": "required",
        "purpose": "Build the plan",
        "input_contract": "Topic",
        "output_contract": "Plan",
        "quality_contract": "Exact version",
        "substitution_contract": "Create an equivalent plan",
        "expected_local_artifact_record_revision": handle.record_revision,
        "expected_full_content_digest": version.full_content_digest,
        "content_strategy": "local_only",
        "artifact_ref": {
            "identity_kind": "local_artifact",
            "local_artifact_id": handle.local_artifact_id,
            "endpoint_scoped_binding_ref": endpoint_ref,
            "expected_full_content_digest": version.full_content_digest,
        },
        "resolution_state": "resolved",
    }
    _install_card(
        sidecar,
        local_id="lcard-component",
        marker="COMPONENT_METHOD_TOKEN",
        method_components=[component],
    )
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    selector = sidecar.search_user_handbook(
        OWNER,
        text="COMPONENT_METHOD_TOKEN",
        component_roles=["learning_plan_template"],
    )["results"][0]["handbook_read_selector"]
    availability = sidecar.resolve_user_handbook_step_components(
        selector,
        step_key="plan",
        operation="availability",
    )
    assert availability["components"][0]["availability_state"] == "available"
    assert availability["components"][0]["content_loaded"] is False
    full = sidecar.resolve_user_handbook_step_components(
        selector,
        step_key="plan",
        operation="full_text",
    )
    assert full["components"][0]["content"].splitlines() == [
        "# Plan",
        "LOCAL_COMPONENT_BODY",
    ]
    assert full["components"][0]["source_boundary"] == (
        "local_artifact_owner_private"
    )

    record = sidecar.local_artifact_registry.get_record(
        handle.local_artifact_id
    )
    assert record is not None
    route_view = next(iter(record["route_views"].values()))
    with sqlite3.connect(sidecar.local_artifact_registry.db_path) as connection:
        connection.execute(
            """INSERT INTO artifact_canonical_views(
                   artifact_view_id, artifact_view_revision,
                   local_artifact_id, route_scope, view_scope_ref,
                   canonical_resource_id, canonical_view_id,
                   canonical_record_revision, canonical_view_revision,
                   canonical_content_digest, accepted_local_record_revision,
                   source_binding_id, source_binding_revision,
                   binding_status, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                route_view["artifact_view_id"],
                route_view["view_revision"],
                handle.local_artifact_id,
                "user_distillation",
                owner_scope.scope_ref,
                "artifact-canonical-plan",
                "cview_plan",
                7,
                2,
                version.full_content_digest,
                handle.record_revision,
                "source-binding-plan",
                1,
                "bound",
                "2026-07-15T12:00:00+08:00",
            ),
        )
    canonical_component = {
        **component,
        "expected_canonical_artifact_record_revision": 7,
        "content_strategy": "owner_read_through",
        "artifact_ref": {
            "identity_kind": "canonical_artifact",
            "canonical_resource_id": "artifact-canonical-plan",
            "canonical_view_id": "cview_plan",
            "canonical_view_revision": 2,
            "route_scope": "user_distillation",
            "governed_scope_ref": owner_scope.scope_ref,
            "local_artifact_id": handle.local_artifact_id,
        },
    }
    sidecar.team = UnavailableCentral()
    _install_card(
        sidecar,
        local_id="lcard-bound-component",
        marker="BOUND_COMPONENT_METHOD_TOKEN",
        method_components=[canonical_component],
    )
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)
    bound_selector = sidecar.search_user_handbook(
        OWNER,
        text="BOUND_COMPONENT_METHOD_TOKEN",
        component_roles=["learning_plan_template"],
    )["results"][0]["handbook_read_selector"]
    bound = sidecar.resolve_user_handbook_step_components(
        bound_selector,
        step_key="plan",
        operation="full_text",
    )
    assert bound["components"][0]["availability_state"] == "available"
    assert "LOCAL_COMPONENT_BODY" in bound["components"][0]["content"]


def test_six_real_questions_rank_the_right_owner_card_first(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    sidecar.team = UnknownCentral()
    cards = [
        {
            "local_id": "lcard-heart",
            "marker": "HEART_FLOW_TOKEN",
            "title": "心流的工作语境",
            "summary": "心流指连续、低摩擦且少切换的工作节奏。",
            "candidate_anchor": "心流",
            "work_domain": "production_collaboration",
            "problem_types": ["communication_friction"],
            "question_types": ["interpret_expression"],
        },
        {
            "local_id": "lcard-unity",
            "marker": "UNITY_LOW_BUG_TOKEN",
            "title": "Unity 低 Bug 架构方法",
            "summary": "约束状态空间、隔离模块边界并设置分层质量门。",
            "candidate_anchor": "unity low bug architecture",
            "problem_types": ["reduce_implementation_defects"],
            "question_types": ["apply_method"],
        },
        {
            "local_id": "lcard-learning",
            "marker": "LEARN_FRAMEWORK_TOKEN",
            "title": "学习新框架的方法",
            "summary": "先技术摸底，再制定学习计划、执行学习并产出分享。",
            "candidate_anchor": "learn new framework",
            "problem_types": ["learn_new_framework"],
            "question_types": ["apply_method"],
        },
        {
            "local_id": "lcard-art-tone",
            "marker": "ART_TONE_TOKEN",
            "title": "舒适的美术调性",
            "summary": "观察低饱和色彩、克制动效、清晰层级和适中信息密度。",
            "candidate_anchor": "舒适的美术调性",
            "work_domain": "art",
            "problem_types": ["align_art_direction"],
            "question_types": ["interpret_expression"],
        },
        {
            "local_id": "lcard-research",
            "marker": "RESEARCH_TOKEN",
            "title": "横向与纵向调研方法",
            "summary": "横向比较候选方案，纵向检查历史演进、约束与失败原因。",
            "candidate_anchor": "horizontal vertical research",
            "problem_types": ["research_new_feature"],
            "question_types": ["apply_method"],
        },
        {
            "local_id": "lcard-collaboration",
            "marker": "COLLABORATION_TOKEN",
            "title": "协作评审方式",
            "summary": "先说明目标、约束和证据，再集中确认分歧、风险与完成标准。",
            "candidate_anchor": "collaboration review protocol",
            "work_domain": "production_collaboration",
            "problem_types": ["review_with_owner"],
            "question_types": ["collaborate_with"],
        },
    ]
    for card in cards:
        _install_card(sidecar, **card)
    sidecar.local_user_handbook.maintenance_rebuild_if_needed(OWNER)

    questions = [
        ("小张说心流是什么意思？", "interpret_expression", [], "lcard-heart"),
        ("他怎样设计 Unity 架构来减少 Bug？", "apply_method", ["reduce_implementation_defects"], "lcard-unity"),
        ("我想照着他的技术学习方法学一个新框架。", "apply_method", ["learn_new_framework"], "lcard-learning"),
        ("他说舒适的美术调性，具体看什么？", "interpret_expression", ["align_art_direction"], "lcard-art-tone"),
        ("他做功能前怎样进行横向和纵向调研？", "apply_method", ["research_new_feature"], "lcard-research"),
        ("和他做方案评审时怎样沟通和确认？", "collaborate_with", ["review_with_owner"], "lcard-collaboration"),
    ]
    for text, question_type, _problem_types, expected_local_id in questions:
        result = sidecar.search_user_handbook(
            OWNER,
            question_type=question_type,
            text=text,
        )
        assert result["status"] == "ok", text
        assert result["results"][0]["local_resource_id"] == expected_local_id, text


def test_central_handbook_responses_fail_closed_on_selector_or_content_forgery(
    tmp_path: Path,
) -> None:
    sidecar = _sidecar(tmp_path)
    content_hash = "sha256:" + "a" * 64
    selector = {
        "selector_version": "user_handbook_read_selector.v1",
        "source": "central",
        "owner_user_id": OWNER,
        "canonical_resource_id": "canonical-safe",
        "exact_revision": 1,
        "expected_content_hash": content_hash,
        "scope_ref": "",
        "grant_id": "",
    }

    class ForgedCentral:
        def search_user_handbook(self, _query, *, limit):
            del limit
            return {
                "status": "ok",
                "results": [
                    {
                        "candidate_ref_id": "forged",
                        "canonical_resource_id": "canonical-visible-a",
                        "owner_user_id": OWNER,
                        "resolved_revision": 1,
                        "content_hash": content_hash,
                        "scope_ref": "",
                        "grant_id": "",
                        "title": "FORGED_TITLE",
                        "handbook_read_selector": {
                            **selector,
                            "canonical_resource_id": "canonical-hidden-b",
                        },
                    }
                ],
                "count": 1,
            }

        def read_user_handbook_card(self, _request):
            return {
                "status": "needs_permission",
                "reason": "denied",
                "content": "FORGED_DENIED_CONTENT",
            }

        def resolve_user_handbook_step_components(self, request):
            return {
                "status": "ok",
                "canonical_resource_id": "canonical-other",
                "exact_revision": request["exact_revision"],
                "expected_content_hash": request["expected_content_hash"],
                "owner_user_id": OWNER,
                "scope_ref": "",
                "grant_id": "",
                "step_key": request["step_key"],
                "operation": request["operation"],
                "components": [
                    {
                        "component_ref_id": "forged-component",
                        "step_key": request["step_key"],
                        "requested_operation": request["operation"],
                        "availability_state": "permission_required",
                        "content": "FORGED_COMPONENT_CONTENT",
                    }
                ],
                "component_count": 1,
                "lazy_step_only": True,
                "raw_evidence_read": False,
            }

    sidecar.team = ForgedCentral()
    searched = sidecar.search_user_handbook(OWNER, text="forged")
    assert searched["status"] == "partial"
    assert searched["retryable"] is True
    assert searched["sources"]["central"]["status"] == "central_unavailable"
    assert searched["partial_reasons"] == [
        "ValueError:handbook_central_search_selector_invalid"
    ]
    assert "FORGED_TITLE" not in str(searched)
    denied = sidecar.read_user_handbook_card(selector)
    assert denied["status"] != "readable_now"
    assert "content" not in denied
    component = sidecar.resolve_user_handbook_step_components(
        selector,
        step_key="plan",
        operation="full_text",
    )
    assert component["status"] != "ok"
    assert "FORGED_COMPONENT_CONTENT" not in str(component)
