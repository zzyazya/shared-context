from __future__ import annotations

import pytest

from shared_context.contracts.models import AccessPolicy, ContentIndex, ContentStrategy, Identity, ResourceManifest, ResourceQuality, ResourceSource, WorkspaceRecord
from shared_context.plugin.recommendation import (
    RecommendationEngine,
    analyze_query,
    candidate_relevance_score,
)


def make_resource(resource_id: str, resource_type: str, title: str, summary: str, tags: list[str], intents: list[str]) -> ResourceManifest:
    return ResourceManifest(
        resource_id=resource_id,
        resource_type=resource_type,
        title=title,
        owner_user_id="gz1270",
        space="personal",
        visibility="team",
        source=ResourceSource(source_type="synthetic_catalog_resource", path_display=title, last_known_hash=f"sha256:{resource_id}"),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:default-team"], read=["team:default-team"], publish_state="shared"),
        content_index=ContentIndex(summary=summary, tags=tags, intents=intents),
        quality=ResourceQuality(confidence=0.7),
        status="shared",
    )


def test_chinese_natural_language_query_finds_demo_workflow() -> None:
    identity = Identity(user_id="gz2000", local_device_id="device_gz2000")
    demo_workflow = make_resource(
        "res_demo_workflow",
        "workflow",
        "Demo 制作工作流",
        "用于准备产品 demo、演示脚本和验收步骤。",
        ["workflow", "demo"],
        ["Demo 制作", "演示准备"],
    )
    plan_workflow = make_resource(
        "res_plan_workflow",
        "workflow",
        "方案对齐工作流",
        "用于把模糊想法整理成产品方案和技术方案。",
        ["workflow", "plan"],
        ["方案整理"],
    )
    project_rule = make_resource(
        "res_project_rule",
        "project_rule",
        "项目规则",
        "用于约束代码风格和回复方式。",
        ["project-rule"],
        ["代码风格"],
    )

    result = RecommendationEngine().recommend(
        [project_rule, plan_workflow, demo_workflow],
        identity,
        None,
        query="当前有没有做demo的工作流",
        limit=3,
    )

    assert result[0]["resource_id"] == "res_demo_workflow"
    assert result[0]["confidence"] > result[1]["confidence"]
    assert {item["resource_id"] for item in result} == {
        "res_demo_workflow",
        "res_plan_workflow",
    }


def test_query_analysis_maps_usage_intent_to_resource_type_and_synonyms() -> None:
    features = analyze_query("有没有演示流程或者 demo 工作流")

    assert "demo" in features["terms"]
    assert "演示" in features["terms"]
    assert "workflow" in features["terms"]
    assert "workflow" in features["resource_types"]


@pytest.mark.parametrize(
    "query",
    [
        "代码审查 skill rules",
        "有没有代码评审相关的技能或工作流",
        "Find a code review skill or rules",
        "project_rules；只读查询当前项目共享里可见的代码审查相关 Skill、Rules、规范或工作流，确认是否存在并概述适用范围；当前项目共享范围内与代码审查、代码评审、Code Review、CR、PR Review、审查清单或合并审查有关的 Skill、Rules 或工作流",
    ],
)
def test_topic_relevance_precedes_format_and_negative_applicability(query):
    review = {
        "title": "AI 代码评审（多系统规则集）",
        "content_index": {
            "summary": "提供评审流程、路径到规则索引与输出规范，检查代码改动是否违反各系统禁区规则。",
            "tags": ["ai-code-review", "代码评审", "代码审阅"],
            "intents": ["评审代码改动"],
        },
    }
    directory = {
        "title": "CodeMaker Skills",
        "summary": "项目共享的 Skill、Rules、规范和工作流索引。",
        "tags": ["skill", "rules", "workflow"],
    }
    log = {
        "title": "用日志排查定位问题",
        "summary": "打印日志、复现和排查故障。",
        "source": {
            "metadata": {
                "central_anti_applicability": ["代码审查", "代码评审", "code review"],
            }
        },
    }
    assert candidate_relevance_score(review, query) > candidate_relevance_score(directory, query)
    assert candidate_relevance_score(review, query) > candidate_relevance_score(log, query)


def test_named_skill_entry_precedes_its_supporting_references():
    entry = {
        "title": "AI 代码评审",
        "source": {"path_display": ".codemaker/skills/ai-code-review/SKILL.md"},
        "tags": ["ai-code-review"],
    }
    reference = {
        "title": "ActSk 主动技能评审规则",
        "source": {"path_display": ".codemaker/skills/ai-code-review/references/rules-actsk.md"},
        "tags": ["ai-code-review"],
    }
    assert candidate_relevance_score(entry, "ai-code-review") > candidate_relevance_score(reference, "ai-code-review")


def test_type_synonyms_do_not_crowd_out_query_subject():
    features = analyze_query(
        "project_rules；查询代码审查相关 Skill、Rules、规范或工作流；code review PR review checklist"
    )
    assert "review" in features["terms"]
    assert "code" in features["terms"]


def test_local_project_scope_is_current_workspace_exact_and_team_is_shared() -> None:
    identity = Identity(
        user_id="gz2000",
        local_device_id="device_gz2000",
    )
    workspace = WorkspaceRecord(
        workspace_id="workspace-a",
        root_path="D:/workspace-a",
        display_name="Workspace A",
    )
    project_a = make_resource(
        "res-a",
        "project_rule",
        "A rules",
        "shared local scope token",
        ["scope-token"],
        [],
    )
    project_b = make_resource(
        "res-b",
        "project_rule",
        "B rules",
        "shared local scope token",
        ["scope-token"],
        [],
    )
    for resource, workspace_id in (
        (project_a, "workspace-a"),
        (project_b, "workspace-b"),
    ):
        resource.space = "project"
        resource.visibility = "project"
        resource.workspace_id = workspace_id

    engine = RecommendationEngine()
    for requested_scope in ("workspace", "project"):
        result = engine.recommend(
            [project_a, project_b],
            identity,
            workspace,
            query="scope-token",
            scope=requested_scope,
            limit=10,
        )
        assert [item["resource_id"] for item in result] == ["res-a"]
    team = engine.recommend(
        [project_a, project_b],
        identity,
        workspace,
        query="scope-token",
        scope="team",
        limit=10,
    )
    assert {item["resource_id"] for item in team} == {"res-a", "res-b"}


def test_real_route1_questions_apply_type_and_lexical_relevance_floor() -> None:
    identity = Identity(user_id="gz2000", local_device_id="device_gz2000")
    resources = [
        make_resource(
            "res-rules",
            "project_rule",
            "Project Rules",
            "代码风格和提交约束。",
            ["rules"],
            ["项目约束"],
        ),
        make_resource(
            "res-skill",
            "codex_skill",
            "Debug Deployment Skill",
            "调试并部署服务。",
            ["debug", "deployment"],
            ["调试部署"],
        ),
        make_resource(
            "res-workflow",
            "workflow",
            "Demo Delivery Workflow",
            "制作和交付产品 demo。",
            ["demo", "workflow"],
            ["演示交付"],
        ),
        make_resource(
            "res-unrelated",
            "project_rule",
            "Cursor Reply Style",
            "只约束回复格式。",
            ["reply-style"],
            ["回复格式"],
        ),
    ]
    engine = RecommendationEngine()

    inventory = engine.recommend(
        resources,
        identity,
        None,
        query="当前项目有哪些规则、skill、workflow",
        limit=10,
    )
    focused = engine.recommend(
        resources,
        identity,
        None,
        query="调试、部署、demo 工作流",
        limit=10,
    )

    assert {item["resource_id"] for item in inventory} == {
        "res-rules",
        "res-skill",
        "res-workflow",
        "res-unrelated",
    }
    assert {item["resource_id"] for item in focused} == {
        "res-skill",
        "res-workflow",
    }
