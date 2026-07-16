from __future__ import annotations

from shared_context.central import steward_llm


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
    order = steward_llm.central_handbook_rerank(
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
    )

    assert order == ["candidate-b", "candidate-a"]
    assert captured["query"] == "他怎样设计 Unity 架构减少 Bug？"
    assert captured["timeout"] == 6.0
    assert len(captured["candidates"]) == 2
    serialized = str(captured["candidates"])
    assert "must-not-be-sent" not in serialized
