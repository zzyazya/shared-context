from __future__ import annotations

from shared_context.central import steward_llm
from shared_context.contracts.http_client import RequestBudget, request_budget_scope
from shared_context.plugin.central_client import HttpTeamBrokerClient


def test_handbook_reranker_sends_only_bounded_compact_cards(monkeypatch) -> None:
    captured = {}

    def fake(query, query_plan, candidates, timeout=0):
        captured.update(
            {
                "query": query,
                "query_plan": query_plan,
                "candidates": candidates,
                "timeout": timeout,
            }
        )
        return {
            "resource_ids": [
                candidates[1]["resource_id"],
                "candidate_not_supplied",
                candidates[0]["resource_id"],
            ]
        }

    monkeypatch.setattr(steward_llm, "central_search_rerank_json", fake)
    outcome = steward_llm.central_handbook_rerank(
        {
            "text": "他怎样设计 Unity 架构减少 Bug？",
            "question_type": "apply_method",
            "work_domains": ["technology"],
        },
        [
            {
                "candidate_ref_id": "candidate-a",
                "title": "Unity 质量门",
                "summary": "先研究风险，再设计边界与验证门。",
                "resource_type": "user_method_playbook",
                "domain_tags": ["unity"],
                "question_types": ["apply_method"],
                "future_use_questions": ["如何减少 Bug"],
                "rank_score": 5,
                "content_hash": "must-not-be-sent",
                "method_components": [{"private": "must-not-be-sent"}],
            },
            {
                "candidate_ref_id": "candidate-b",
                "title": "架构判断",
                "summary": "用单向依赖和状态约束降低缺陷。",
                "resource_type": "user_judgment_lens",
                "domain_tags": ["architecture"],
                "question_types": ["understand_judgment"],
                "rank_score": 4,
            },
        ],
        remaining_budget_ms=3800,
    )

    assert outcome["resource_ids"] == ["candidate-b", "candidate-a"]
    assert outcome["ranking_resolution"] == "semantic_applied"
    assert outcome["semantic_applied"] is True
    assert outcome["deterministic_fallback"] is False
    assert outcome["deadline_exhausted"] is False
    assert captured["query"] == "他怎样设计 Unity 架构减少 Bug？"
    assert captured["timeout"] <= 1.2
    assert captured["timeout"] > 0
    assert len(captured["candidates"]) == 2
    serialized = str(captured["candidates"])
    assert "must-not-be-sent" not in serialized


def test_handbook_reranker_exhausted_budget_fails_closed_without_provider_call(
    monkeypatch,
) -> None:
    called = False

    def fake(*_args, **_kwargs):
        nonlocal called
        called = True
        raise AssertionError("provider must not run after budget is exhausted")

    monkeypatch.setattr(steward_llm, "central_search_rerank_json", fake)
    outcome = steward_llm.central_handbook_rerank(
        {"text": "选择合适的方法"},
        [
            {
                "candidate_ref_id": "candidate-a",
                "title": "A",
                "summary": "A",
            },
            {
                "candidate_ref_id": "candidate-b",
                "title": "B",
                "summary": "B",
            },
        ],
        remaining_budget_ms=500,
    )

    assert called is False
    assert outcome["resource_ids"] == []
    assert outcome["ranking_resolution"] == "deadline_exhausted"
    assert outcome["deadline_exhausted"] is True
    assert outcome["semantic_applied"] is False


def test_handbook_http_client_propagates_relative_remaining_budget(monkeypatch) -> None:
    client = HttpTeamBrokerClient("http://broker", "token")
    captured = {}

    def fake(url, payload, *args, **kwargs):
        captured.update({"url": url, "payload": payload})
        return {"status": "unknown", "results": [], "count": 0}

    monkeypatch.setattr(client, "_authenticated_post", fake)
    with request_budget_scope(RequestBudget.after_seconds(2.0)):
        client.search_user_handbook({"text": "broad"})

    assert captured["url"].endswith("/user-handbook/search")
    assert 0 < captured["payload"]["remaining_budget_ms"] <= 2000
