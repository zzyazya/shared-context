from __future__ import annotations

from shared_context.contracts.models import AccessPolicy, ContentIndex, ContentStrategy, Identity, ResourceManifest, ResourceQuality, ResourceSource, WorkspaceRecord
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
