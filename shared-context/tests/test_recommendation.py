from __future__ import annotations

from shared_context.contracts.models import AccessPolicy, ContentIndex, ContentStrategy, Identity, ResourceManifest, ResourceQuality, ResourceSource
from shared_context.plugin.recommendation import RecommendationEngine, analyze_query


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


def test_query_analysis_maps_usage_intent_to_resource_type_and_synonyms() -> None:
    features = analyze_query("有没有演示流程或者 demo 工作流")

    assert "demo" in features["terms"]
    assert "演示" in features["terms"]
    assert "workflow" in features["terms"]
    assert "workflow" in features["resource_types"]
