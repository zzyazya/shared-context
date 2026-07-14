from __future__ import annotations

import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from helpers import make_project, resource_ids, start_broker, stop_server, write_git_remote, write_runtime_config
from shared_context.cli import main as cli_main
from shared_context.central.broker import TeamBroker
from shared_context.central.registry import CENTRAL_STEWARD_RETRY_JOB_TYPE
from shared_context.central.steward_llm import llm_doctor, load_llm_config
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    MaintenanceJob,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.storage import JsonStore
from shared_context.plugin.recommendation import RecommendationEngine
from shared_context.plugin.sidecar import LocalSidecar


def test_json_store_atomic_writes_use_unique_temp_files_under_concurrency(tmp_path: Path) -> None:
    store = JsonStore(ContextPaths(tmp_path / "home", tmp_path / "team"))
    target = tmp_path / "home" / "cache" / "central-search" / "candidates" / "res_same.json"

    def write(index: int) -> None:
        for iteration in range(20):
            store.write_json(target, {"writer": index, "iteration": iteration})

    with ThreadPoolExecutor(max_workers=8) as pool:
        list(pool.map(write, range(8)))

    payload = store.read_json(target, {})
    assert payload["writer"] in range(8)
    assert payload["iteration"] in range(20)
    assert not list(target.parent.glob("*.tmp"))


def test_reenable_after_local_cache_reset_is_central_noop(monkeypatch, tmp_path: Path) -> None:
    calls = {"count": 0}

    def fake_llm(*_args, **_kwargs):
        calls["count"] += 1
        return central_llm_route("projects")()

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", fake_llm)
    team = tmp_path / "team"
    home = tmp_path / "owner_home"
    project = make_project(tmp_path, "owner_project")
    write_git_remote(project, "git@example.test/team/project.git")
    broker = configured_broker(tmp_path, home)
    try:
        owner = LocalSidecar(home, team)
        owner.setup_workspace(str(project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        first_count = len(json_files(team / "resources"))
        first_llm_calls = calls["count"]

        shutil.rmtree(home)
        write_runtime_config(home, f"http://127.0.0.1:{broker.server_port}")
        owner_after_reset = LocalSidecar(home, team)
        second = owner_after_reset.setup_workspace(str(project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
    finally:
        stop_server(broker)

    assert second["status"] == "ready"
    assert len(json_files(team / "resources")) == first_count
    assert calls["count"] == first_llm_calls
    assert json_files(team / "indexes" / "by_asset_key" / "owner")
    assert json_files(team / "indexes" / "by_asset_key" / "project")


def test_same_user_same_repo_different_checkout_keeps_resource_identity(monkeypatch, tmp_path: Path) -> None:
    calls = {"count": 0}

    def fake_llm(*_args, **_kwargs):
        calls["count"] += 1
        return central_llm_route("projects")()

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", fake_llm)
    team = tmp_path / "team"
    first_home = tmp_path / "first_home"
    second_home = tmp_path / "second_home"
    first_project = make_project(tmp_path, "first_checkout")
    second_project = make_project(tmp_path, "second_checkout")
    write_git_remote(first_project, "git@example.test/team/project.git")
    write_git_remote(second_project, "git@example.test/team/project.git")
    broker = configured_broker(tmp_path, first_home, second_home)
    try:
        first_owner = LocalSidecar(first_home, team)
        second_owner = LocalSidecar(second_home, team)
        first_owner.setup_workspace(str(first_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        first_count = len(json_files(team / "resources"))
        first_llm_calls = calls["count"]

        second_owner.setup_workspace(str(second_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
    finally:
        stop_server(broker)

    assert len(json_files(team / "resources")) == first_count
    assert calls["count"] == first_llm_calls


def test_same_project_asset_from_another_user_is_mirror_not_duplicate(monkeypatch, tmp_path: Path) -> None:
    calls = {"count": 0}

    def fake_llm(*_args, **_kwargs):
        calls["count"] += 1
        return central_llm_route("projects")()

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", fake_llm)
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    teammate_home = tmp_path / "teammate_home"
    owner_project = make_project(tmp_path, "owner_checkout")
    teammate_project = make_project(tmp_path, "teammate_checkout")
    write_git_remote(owner_project, "git@example.test/team/project.git")
    write_git_remote(teammate_project, "git@example.test/team/project.git")
    broker = configured_broker(tmp_path, owner_home, teammate_home)
    try:
        owner = LocalSidecar(owner_home, team)
        teammate = LocalSidecar(teammate_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        first_count = len(json_files(team / "resources"))
        first_llm_calls = calls["count"]

        teammate.setup_workspace(str(teammate_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
    finally:
        stop_server(broker)

    manifests = [read_json(path) for path in json_files(team / "resources")]
    assert len(manifests) == first_count
    assert calls["count"] == first_llm_calls
    assert any(item["source"]["metadata"].get("asset_mirrors") for item in manifests)


def test_same_project_asset_different_hash_goes_to_engineering_conflict(monkeypatch, tmp_path: Path) -> None:
    calls = {"count": 0}

    def fake_llm(*_args, **_kwargs):
        calls["count"] += 1
        return central_llm_route("projects")()

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", fake_llm)
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    teammate_home = tmp_path / "teammate_home"
    owner_project = make_project(tmp_path, "owner_checkout")
    teammate_project = make_project(tmp_path, "teammate_checkout")
    write_git_remote(owner_project, "git@example.test/team/project.git")
    write_git_remote(teammate_project, "git@example.test/team/project.git")
    (teammate_project / "AGENTS.md").write_text("# Project Rules\n\nUse English replies.\n", encoding="utf-8")
    broker = configured_broker(tmp_path, owner_home, teammate_home)
    try:
        owner = LocalSidecar(owner_home, team)
        teammate = LocalSidecar(teammate_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        first_count = len(json_files(team / "resources"))
        first_llm_calls = calls["count"]

        teammate.setup_workspace(str(teammate_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
    finally:
        stop_server(broker)

    manifests = [read_json(path) for path in json_files(team / "resources")]
    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    assert len(manifests) == first_count
    assert calls["count"] == first_llm_calls
    assert any(item["source"]["metadata"].get("asset_conflicts") for item in manifests)
    assert any(item["job_type"] == "central_asset_identity_conflict" for item in jobs)


def test_project_rules_use_engineering_project_view_even_when_llm_prefers_capabilities(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    monkeypatch.setattr("shared_context.central.registry.central_steward_json", central_llm_route("capabilities"))
    broker = configured_broker(tmp_path, owner_home)
    project = make_project(tmp_path, "owner_project")
    try:
        owner = LocalSidecar(owner_home, team)
        owner.setup_workspace(str(project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(project)))[0]

        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
    finally:
        stop_server(broker)

    assert published["status"] == "ok"
    assert json_files(team / "resources")
    assert json_files(team / "projects")
    assert json_files(team / "users")
    assert not json_files(team / "capabilities")
    assert json_files(team / "overview")
    assert json_files(team / "indexes" / "search" / "by_user")
    assert json_files(team / "indexes" / "search" / "by_project")
    assert json_files(team / "indexes" / "search" / "by_tag")
    assert json_files(team / "indexes" / "search" / "by_intent")
    assert json_files(team / "indexes" / "search" / "by_type")
    assert json_files(team / "resources" / "authorized_summaries")
    assert json_files(team / "timeline" / "steward_actions")

    search_version = read_json(team / "indexes" / "search" / "version.json")
    search_docs = search_doc_payloads(team)
    assert published["resource_id"] in [item["resource_id"] for item in search_docs]
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in json.dumps(search_docs, ensure_ascii=False)
    assert search_version["catalog_version"]
    assert search_version["permission_version"]


def test_missing_central_llm_keeps_resource_pending_with_engineering_capability_view(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("CHAT_API_KEY", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY_ENV", raising=False)
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_team_skill",
        resource_type="cursor_skill",
        title="团队技能",
        owner_user_id=actor.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="技能",
            relative_path=".cursor/skills/team-skill.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:team-skill",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="本地已有摘要。", tags=["cursor-skill"], intents=["能力复用"]),
        status="shared",
    )

    published = broker.publish_resource(resource, actor)

    manifest = read_json(json_files(team / "resources")[0])
    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    assert published["status"] == "ok"
    assert manifest["source"]["metadata"]["central_steward_status"] == "pending"
    assert manifest["source"]["metadata"]["central_view_route"] == "capabilities"
    assert manifest["source"]["metadata"]["central_view_route_source"] == "engineering_pending_fallback"
    assert json_files(team / "capabilities")
    assert any(item["action_type"] == "llm_required_but_unavailable" for item in actions)


def test_publish_defers_steward_llm_when_sync_publish_disabled(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    calls = {"count": 0}

    def fail_if_called(*_args, **_kwargs):
        calls["count"] += 1
        raise AssertionError("central steward llm should not block publish")

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", fail_if_called)
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_fast_publish",
        resource_type="workflow",
        title="快速发布工作流",
        owner_user_id=actor.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="workflow/fast.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:fast-publish",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="可快速发布的工作流摘要。", tags=["workflow"], intents=["发布测试"]),
        status="shared",
    )

    published = broker.publish_resource(resource, actor)

    manifest = read_json(json_files(team / "resources")[0])
    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    search_doc = search_doc_by_id(team, published["resource_id"])
    assert calls["count"] == 0
    assert published["status"] == "ok"
    assert published["requires_steward"] is True
    assert manifest["source"]["metadata"]["central_steward_status"] == "pending"
    assert manifest["source"]["metadata"]["central_view_route"] == "capabilities"
    assert manifest["source"]["metadata"]["central_view_route_source"] == "engineering_pending_fallback"
    assert search_doc["resource_id"] == published["resource_id"]
    assert any(item["action_type"] == "llm_deferred_to_maintenance" for item in actions)
    assert jobs[0]["job_type"] == "central_steward_retry_classification"
    assert jobs[0]["payload"]["retryable"] is True


def test_maintenance_prioritizes_steward_retry_before_secondary_actions(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    registry = TeamBroker(team).registry
    retry_job = MaintenanceJob(
        job_id="job_retry",
        job_type=CENTRAL_STEWARD_RETRY_JOB_TYPE,
        reason="classify pending resource",
        payload={"resource_id": "res_pending", "priority": "normal"},
        created_at="2026-07-10T10:00:00+08:00",
        updated_at="2026-07-10T10:00:00+08:00",
    )
    secondary_job = MaintenanceJob(
        job_id="job_secondary",
        job_type="central_steward_action_merge",
        reason="secondary governance action",
        payload={"resource_id": "res_secondary", "priority": "high"},
        created_at="2026-07-10T10:01:00+08:00",
        updated_at="2026-07-10T10:01:00+08:00",
    )
    registry.store.write_json(registry.paths.team_maintenance_jobs / "job_retry.json", retry_job)
    registry.store.write_json(registry.paths.team_maintenance_jobs / "job_secondary.json", secondary_job)
    processed: list[str] = []

    def fake_process(job: MaintenanceJob) -> dict:
        processed.append(job.job_type)
        job.status = "completed"
        registry.store.write_json(registry.paths.team_maintenance_jobs / f"{job.job_id}.json", job)
        return {"job_id": job.job_id, "job_type": job.job_type, "status": job.status}

    monkeypatch.setattr(registry, "_process_maintenance_job", fake_process)

    result = registry.run_maintenance_jobs(limit=1)

    assert result["processed"][0]["job_type"] == CENTRAL_STEWARD_RETRY_JOB_TYPE
    assert processed == [CENTRAL_STEWARD_RETRY_JOB_TYPE]


def test_central_steward_batches_pending_retry_classification(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_BATCH_SIZE", "6")
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    calls: list[dict] = []

    def steward(task: str, payload: dict, **_kwargs):
        calls.append({"task": task, "resource_count": len(payload.get("resources", []))})
        assert task == "classify_resources_batch"
        return {
            "schema_version": "central_steward.v2",
            "decisions": [
                {
                    "resource_id": item["resource_id"],
                    "summary": f"{item['title']} 的可复用工作流。",
                    "tags": ["workflow", "demo"],
                    "intents": ["Demo 快速验证"],
                    "examples": ["需要快速做 Demo 时使用"],
                    "view_route": "capabilities",
                    "reason": "批量治理判断为可复用能力。",
                    "recommend_reason": "当用户需要快速 Demo 工作流时推荐。",
                    "applicability": ["适合 Demo 验证"],
                    "anti_applicability": [],
                    "risk_flags": [],
                    "confidence": 0.86,
                    "maintenance_actions": [],
                }
                for item in payload["resources"]
            ],
        }

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", steward)
    for index in range(2):
        resource = ResourceManifest(
            resource_id=f"res_demo_workflow_{index}",
            resource_type="workflow",
            title=f"Demo 工作流 {index}",
            owner_user_id=actor.user_id,
            space="team",
            visibility="team",
            source=ResourceSource(
                source_type="owner_local_file",
                locator="owner-local-resource-locator",
                path_display=f"workflows/demo-{index}.md",
                relative_path=f"workflows/demo-{index}.md",
                owner_endpoint_id=actor.local_device_id,
                last_known_hash=f"sha256:demo-{index}",
            ),
            content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
            access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
            content_index=ContentIndex(summary="客户端已生成摘要。", tags=["workflow"], intents=["Demo 快速验证"]),
            status="shared",
        )
        broker.publish_resource(resource, actor)

    maintenance = broker.registry.run_maintenance_jobs(limit=2)
    manifests = [read_json(path) for path in json_files(team / "resources")]

    assert calls == [{"task": "classify_resources_batch", "resource_count": 2}]
    assert len(maintenance["processed"]) == 2
    assert all(item["batch"] is True for item in maintenance["processed"])
    assert all(item["source"]["metadata"]["central_steward_status"] == "classified" for item in manifests)
    assert len(json_files(team / "capabilities")) == 2


def test_central_steward_payload_uses_compact_related_candidates(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resources: list[ResourceManifest] = []
    for index in range(15):
        resource = ResourceManifest(
            resource_id=f"res_related_{index}",
            resource_type="workflow",
            title=f"相关工作流 {index}",
            owner_user_id=actor.user_id,
            space="team",
            visibility="team",
            source=ResourceSource(
                source_type="owner_local_file",
                locator="owner-local-resource-locator",
                path_display=f"workflows/related-{index}.md",
                relative_path=f"workflows/related-{index}.md",
                owner_endpoint_id=actor.local_device_id,
                last_known_hash=f"sha256:related-{index}",
                metadata={
                    "central_view_route": "capabilities",
                    "central_applicability": ["这是一段较长的适用边界，不应该进入 related candidate。"],
                    "central_anti_applicability": ["这是一段较长的不适用边界，不应该进入 related candidate。"],
                },
            ),
            content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
            access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
            content_index=ContentIndex(summary="用于验证技术方案的相关工作流摘要。", tags=["workflow"], intents=["Demo 快速验证"]),
            status="shared",
        )
        broker.registry.store.write_json(broker.registry.paths.team_resources / f"{resource.resource_id}.json", resource)
        resources.append(resource)

    payload = broker.registry._steward_payload(resources[0], None)
    related = payload["existing_resources"]

    assert len(related) == 12
    assert related
    assert set(related[0]) == {
        "resource_id",
        "title",
        "resource_type",
        "view_route",
        "summary_short",
        "tags",
        "intents",
        "quality",
        "risk_flags",
    }
    assert "central_applicability" not in json.dumps(related, ensure_ascii=False)


def test_workspace_scope_search_returns_team_resources_bound_to_workspace(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    workspace = WorkspaceRecord(
        workspace_id="agent",
        root_path=str(tmp_path / "agent"),
        display_name="agent",
        opened_by_agent="cursor",
    )
    resource = ResourceManifest(
        resource_id="res_demo_workflow",
        resource_type="cursor_rule",
        title="Demo 快速开发工作流",
        owner_user_id=actor.user_id,
        workspace_id=workspace.workspace_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display=".cursor/rules/mvp-demo.mdc",
            relative_path=".cursor/rules/mvp-demo.mdc",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:demo-workflow",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(
            summary="用于快速验证技术方案或框架能力的 Demo 工作流。",
            tags=["cursor-rule"],
            intents=["Demo 快速验证"],
        ),
        status="shared",
    )
    generic = ResourceManifest(
        resource_id="res_service_start",
        resource_type="cursor_skill",
        title="AINPC Service Start",
        owner_user_id=actor.user_id,
        workspace_id=workspace.workspace_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="AINPC_niew/.cursor/skills/ainpc-service-start/SKILL.md",
            relative_path="AINPC_niew/.cursor/skills/ainpc-service-start/SKILL.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:service-start",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(
            summary="Start the backend service and continue the startup workflow.",
            tags=["cursor-skill"],
            intents=["服务启动"],
        ),
        status="shared",
    )

    broker.publish_resource(resource, actor)
    broker.publish_resource(generic, actor)
    result = broker.registry.search_resources(
        actor,
        workspace=workspace,
        query="当前有没有做demo的工作流",
        scope="workspace",
        limit=5,
        rerank="off",
    )

    assert result["status"] == "ok"
    assert result["resources"]
    assert result["resources"][0]["resource_id"] == "res_demo_workflow"
    assert result["candidate_pool_size"] == 2


def test_central_search_uses_compact_lexical_shards_and_filters_noise(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_demo_workflow",
        resource_type="workflow",
        title="Demo Workflow",
        owner_user_id=actor.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="workflows/demo.md",
            relative_path="workflows/demo.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:demo-workflow",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(
            summary="Use this demo workflow before and after release checks; bind port 8000 when needed.",
            tags=["demo", "workflow"],
            intents=["Demo 快速验证"],
        ),
        status="shared",
    )

    broker.publish_resource(resource, actor)
    result = broker.registry.search_resources(actor, query="demo workflow", scope="all", limit=5, rerank="off")

    search_root = team / "indexes" / "search"
    term_shards = json_files(search_root / "lexical" / "terms")
    entity_shards = json_files(search_root / "lexical" / "entities")
    term_keys = compact_lexical_keys(team, "terms")
    entity_keys = compact_lexical_keys(team, "entities")
    search_version = read_json(search_root / "version.json")
    assert result["status"] == "ok"
    assert result["resources"][0]["resource_id"] == "res_demo_workflow"
    assert not (search_root / "by_entity").exists()
    assert not (search_root / "by_term").exists()
    assert 1 <= len(term_shards) <= 16
    assert 1 <= len(entity_shards) <= 16
    assert "demo" in term_keys
    assert "workflow" in term_keys
    assert "demo" in entity_keys
    assert "workflow" in entity_keys
    assert not {"and", "before", "bind", "8000"}.intersection(term_keys)
    assert not {"and", "before", "bind", "8000"}.intersection(entity_keys)
    assert "lexical_terms" in search_version["index_groups"]
    assert "lexical_entities" in search_version["index_groups"]


def test_central_llm_doctor_reports_resolved_url_without_key(monkeypatch) -> None:
    monkeypatch.delenv("CHAT_API_KEY", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", raising=False)
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT", "https://example.test/api")

    result = llm_doctor(check_connection=True)

    assert result["status"] == "missing_api_key"
    assert result["endpoint"] == "https://example.test/api"
    assert result["chat_completions_url"] == "https://example.test/api/chat/completions"
    assert result["connection"]["status"] == "skipped"


def test_central_llm_loads_explicit_shared_context_env_file(monkeypatch, tmp_path: Path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "CHAT_ENDPOINT=https://central.example.test/api\n"
        "CHAT_MODEL=central-model\n"
        "CHAT_API_KEY=central-key\n",
        encoding="utf-8",
    )
    monkeypatch.delenv("CHAT_ENDPOINT", raising=False)
    monkeypatch.delenv("CHAT_MODEL", raising=False)
    monkeypatch.delenv("CHAT_API_KEY", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_MODEL", raising=False)
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_API_KEY", raising=False)
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(env_file))

    config = load_llm_config()

    assert config.endpoint == "https://central.example.test/api"
    assert config.model == "central-model"
    assert config.api_key == "central-key"


def test_central_llm_loads_team_env_and_private_env_can_override(monkeypatch, tmp_path: Path) -> None:
    team_env = tmp_path / "shared-context.team.env"
    private_env = tmp_path / ".env"
    team_env.write_text(
        "CHAT_ENDPOINT=https://team-central.example.test/api\n"
        "CHAT_MODEL=team-central-model\n"
        "CHAT_API_KEY=team-central-key\n",
        encoding="utf-8",
    )
    private_env.write_text("CHAT_MODEL=private-central-model\n", encoding="utf-8")
    for key in [
        "CHAT_ENDPOINT",
        "CHAT_MODEL",
        "CHAT_API_KEY",
        "SHARED_CONTEXT_CENTRAL_LLM_ENDPOINT",
        "SHARED_CONTEXT_CENTRAL_LLM_MODEL",
        "SHARED_CONTEXT_CENTRAL_LLM_API_KEY",
    ]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_ENV_FILE", str(team_env))
    monkeypatch.setenv("SHARED_CONTEXT_ENV_FILE", str(private_env))

    config = load_llm_config()

    assert config.endpoint == "https://team-central.example.test/api"
    assert config.model == "private-central-model"
    assert config.api_key == "team-central-key"


def test_revoke_marks_manifest_and_removes_from_search_index(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    broker = configured_broker(tmp_path, owner_home)
    project = make_project(tmp_path, "owner_project")
    try:
        owner = LocalSidecar(owner_home, team)
        owner.setup_workspace(str(project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        revoked = owner.revoke_context_resource(published["resource_id"])
    finally:
        stop_server(broker)

    manifest_text = "\n".join(path.read_text(encoding="utf-8") for path in json_files(team / "resources"))
    assert revoked["status"] == "ok"
    assert '"status": "revoked"' in manifest_text
    assert published["resource_id"] not in [item["resource_id"] for item in search_doc_payloads(team)]


def test_central_search_cache_accelerates_recommendation_without_raw_text(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker = configured_broker(tmp_path, owner_home, requester_home)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        first = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
        second = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
        cache_text = "\n".join(path.read_text(encoding="utf-8") for path in (requester_home / "cache" / "central-search").glob("**/*.json"))
    finally:
        stop_server(broker)

    assert published["resource_id"] in resource_ids(first)
    assert published["resource_id"] in resource_ids(second)
    assert first["central_search_cache"]["status"] == "refreshed"
    assert second["central_search_cache"]["status"] == "hit"
    assert second["central_search_cache"]["served_stale_cache"] is False
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in cache_text
    assert "does_not_cache_raw_text" in cache_text


def test_resources_get_supports_summary_disclosure_after_central_search(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker = configured_broker(tmp_path, owner_home, requester_home)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        found = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
        inspected = requester.inspect_context_resource(published["resource_id"], workspace_path=str(requester_project))
        summary = requester.read_context_resource(published["resource_id"], operation="summary", workspace_path=str(requester_project))
    finally:
        stop_server(broker)

    assert published["resource_id"] in resource_ids(found)
    assert inspected["status"] == "ok"
    assert inspected["usage_guidance"]["read_path"] == "shared_context_read"
    assert summary["status"] == "readable_now"
    assert summary["loaded_mode"] == "summary"
    assert summary["source_boundary"] == "manifest_summary"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in summary["content"]
    assert summary["source_fingerprint_cache"]["status"] == "updated"


def test_central_search_cache_does_not_serve_stale_when_broker_is_unavailable(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker = configured_broker(tmp_path, owner_home, requester_home)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        first = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))

        requester.team = OfflineTeam()
        second = requester.recommend_context_resources(query="Chinese", workspace_path=str(requester_project))
    finally:
        stop_server(broker)

    assert published["resource_id"] in resource_ids(first)
    assert published["resource_id"] not in resource_ids(second)
    assert second["central_search_cache"]["served_stale_cache"] is False
    assert second["central_search"]["status"] == "broker_unavailable"


def test_public_project_resource_uses_current_checkout_reference(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("shared_context.central.registry.central_steward_json", central_llm_route("projects"))
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker = configured_broker(tmp_path, owner_home, requester_home)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    write_git_remote(owner_project, "https://example.com/weiguang/server.git")
    write_git_remote(requester_project, "https://example.com/weiguang/server.git")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        project_result = owner.create_public_project_view(
            str(owner_project),
            project_id="weiguang_server",
            display_name="微光服务端",
            confirmed_by_user=True,
        )
        recommended = owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project))
        owner_id = next(item["resource_id"] for item in recommended["resources"] if item["source_display"] == "AGENTS.md")
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)

        packed = requester.get_context_pack([published["resource_id"]], task="读取公共项目规则", workspace_path=str(requester_project))
        searched = requester.read_context_resource(
            published["resource_id"],
            operation="search",
            query="UNIQUE_FULL_BODY",
            workspace_path=str(requester_project),
        )
    finally:
        stop_server(broker)

    assert project_result["status"] == "ok"
    assert published["status"] == "ok"
    assert not packed["loaded_resources"]
    assert packed["local_file_references"][0]["local_relative_path"] == "AGENTS.md"
    assert packed["local_file_references"][0]["reason"] == "public_project_checkout"
    assert packed["local_file_references"][0]["matched_project_id"] == "weiguang_server"
    assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" not in packed["pack"]
    assert searched["status"] == "use_local_file_tools"
    assert searched["local_relative_path"] == "AGENTS.md"
    assert searched["reason"] == "current_workspace_file_should_be_read_with_agent_native_file_tools"


def test_project_route_without_public_project_creates_private_project_view(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr("shared_context.central.registry.central_steward_json", central_llm_route("projects"))
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker = configured_broker(tmp_path, owner_home, requester_home)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    write_git_remote(owner_project, "https://example.com/private/product.git")
    write_git_remote(requester_project, "https://example.com/private/product.git")
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        private_project_id = owner.state.find_workspace(workspace_path=owner_project, exact=True).workspace_id

        packed = requester.get_context_pack([published["resource_id"]], task="读取项目资源", workspace_path=str(requester_project))
        official = owner.team.add_project_official_resource(private_project_id, published["resource_id"], owner.state.require_identity())
    finally:
        stop_server(broker)

    manifest = next(
        read_json(path)
        for path in json_files(team / "resources")
        if read_json(path).get("resource_id") == published["resource_id"]
    )
    project_payload = next(
        read_json(path)
        for path in json_files(team / "projects")
        if read_json(path).get("project_id") == manifest["workspace_id"]
    )

    assert published["status"] == "ok"
    assert project_payload["visibility"] == "private"
    assert project_payload["project_id"] == manifest["workspace_id"]
    assert manifest["source"]["metadata"]["central_view_route"] == "projects"
    assert manifest["source"]["metadata"]["matched_project_id"] == project_payload["project_id"]
    assert manifest["source"]["metadata"]["matched_project_visibility"] == "private"
    assert "matched_public_project_id" not in manifest["source"]["metadata"]
    assert json_files(team / "indexes" / "search" / "by_project")
    assert not packed["local_file_references"]
    assert any(item["resource_id"] == published["resource_id"] for item in packed["skipped_resources"])
    assert "public_project_checkout" not in json.dumps(packed, ensure_ascii=False)
    assert official["status"] == "forbidden"
    assert official["reason"] == "public_project_required"


def test_public_project_view_steward_actions_and_maintenance_jobs_are_file_backed(tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    broker = configured_broker(tmp_path, owner_home)
    project = make_project(tmp_path, "owner_project")
    try:
        owner = LocalSidecar(owner_home, team)
        setup = owner.setup_workspace(str(project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        identity = owner.state.require_identity()
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(project)))[0]

        project_result = owner.create_public_project_view(
            str(project),
            project_id="weiguang_server",
            display_name="微光服务端",
            confirmed_by_user=True,
        )
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        official = owner.team.add_project_official_resource("weiguang_server", published["resource_id"], identity)
        forbidden_official = owner.team.add_project_official_resource(
            "weiguang_server",
            published["resource_id"],
            Identity(user_id="gz1002", local_device_id="other-device", team_id="weiguang"),
        )
        job_result = owner.team.enqueue_maintenance_job(
            MaintenanceJob(
                job_id="job_central_classify",
                job_type="central_view_classification",
                reason="定期整理中央服视图分类。",
                created_by="central_steward",
            ),
            actor_user_id="central_steward",
        )
    finally:
        stop_server(broker)

    assert project_result["status"] == "ok"
    assert published["status"] == "ok"
    assert official["status"] == "ok"
    assert forbidden_official["status"] == "forbidden"
    assert job_result["status"] == "ok"
    assert json_files(team / "projects")
    assert json_files(team / "indexes" / "search" / "by_project")
    assert json_files(team / "timeline" / "steward_actions")
    assert json_files(team / "timeline" / "maintenance_jobs")
    assert json_files(team / "overview")


def test_public_project_resource_gets_official_candidate_proposal(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    broker = configured_broker(tmp_path, owner_home)
    project = make_project(tmp_path, "owner_project")
    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "公共项目内可复用的项目规则。",
            "tags": ["project-rule"],
            "intents": ["规则遵循"],
            "view_route": "projects",
            "reason": "该资源带有公共项目身份，适合作为项目维度资源。",
            "confidence": 0.86,
            "maintenance_actions": [{"action_type": "promote", "reason": "可由项目负责人确认后设为官方资源。", "priority": "normal"}],
        },
    )
    try:
        owner = LocalSidecar(owner_home, team)
        owner.setup_workspace(str(project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        owner.create_public_project_view(str(project), project_id="weiguang_server", display_name="微光服务端", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(project)))[0]

        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        maintenance = owner.run_central_maintenance(limit=10)
    finally:
        stop_server(broker)

    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    official_jobs = [item for item in jobs if item["job_type"] == "central_steward_official_resource_candidate"]

    assert published["status"] == "ok"
    assert official_jobs
    assert official_jobs[0]["payload"]["project_id"] == "weiguang_server"
    assert official_jobs[0]["payload"]["requires_project_maintainer_confirmation"] is True
    assert any(item["action_type"] == "official_resource_candidate" for item in actions)
    assert any(item["job_type"] == "central_steward_official_resource_candidate" for item in maintenance["processed"])


def test_central_maintenance_does_not_hold_file_lock_during_llm(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    lock_path = tmp_path / ".lock"

    def steward(_task, _payload, **_kwargs):
        assert not lock_path.exists()
        return {
            "summary": "可复用的 Demo 工作流。",
            "tags": ["demo", "workflow"],
            "intents": ["Demo 快速验证"],
            "view_route": "capabilities",
            "reason": "这是跨项目可复用的工作流能力。",
            "confidence": 0.86,
            "maintenance_actions": [],
        }

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", steward)
    resource = ResourceManifest(
        resource_id="res_demo_workflow",
        resource_type="cursor_rule",
        title="Demo 快速开发工作流",
        owner_user_id=actor.user_id,
        workspace_id="agent",
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display=".cursor/rules/mvp-demo.mdc",
            relative_path=".cursor/rules/mvp-demo.mdc",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:demo-workflow",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="用于快速验证技术方案或框架能力的 Demo 工作流。", tags=["cursor-rule"], intents=["Demo 快速验证"]),
        status="shared",
    )

    published = broker.publish_resource(resource, actor)
    maintenance = broker.registry.run_maintenance_jobs(limit=1)

    assert published["status"] == "ok"
    assert maintenance["processed"][0]["status"] == "completed"
    assert json_files(team / "capabilities")
    assert not lock_path.exists()


def test_central_retry_maintenance_jobs_are_resource_scoped_and_deduped(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)

    first = broker.registry._enqueue_steward_maintenance_job(
        CENTRAL_STEWARD_RETRY_JOB_TYPE,
        "res_demo_workflow",
        "first failure",
        {"failure_type": "timeout"},
    )
    second = broker.registry._enqueue_steward_maintenance_job(
        CENTRAL_STEWARD_RETRY_JOB_TYPE,
        "res_demo_workflow",
        "second failure",
        {"failure_type": "invalid_response"},
    )
    broker.registry._write_maintenance_job(
        MaintenanceJob(
            job_id="job_duplicate_retry",
            job_type=CENTRAL_STEWARD_RETRY_JOB_TYPE,
            status="queued",
            reason="legacy duplicate retry job",
            payload={"resource_id": "res_demo_workflow"},
        )
    )

    result = broker.registry.run_maintenance_jobs(limit=0)
    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    retry_jobs = [item for item in jobs if item["job_type"] == CENTRAL_STEWARD_RETRY_JOB_TYPE]

    assert first.job_id == second.job_id
    assert result["remaining_queued"] == 1
    assert len([item for item in retry_jobs if item["status"] in {"queued", "retryable"}]) == 1
    assert any(item["payload"].get("result") == "duplicate_retry_superseded" for item in retry_jobs)


def test_central_steward_promotes_workflow_assets_to_capabilities(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_STEWARD_SYNC_ON_PUBLISH", "0")
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")

    def steward(_task, _payload, **_kwargs):
        return {
            "summary": "用于快速验证技术方案或框架能力的 Demo 工作流。",
            "tags": ["cursor-rule", "workflow", "demo"],
            "intents": ["Demo 快速验证", "MVP 原型验证"],
            "examples": ["快速做一个可运行 Demo"],
            "view_route": "projects",
            "reason": "模型误把项目目录位置当成项目视图决定。",
            "confidence": 0.86,
            "maintenance_actions": [],
            "duplicate_hint": {"resource_ids": [], "confidence": 0, "reason": "无重复资源。"},
        }

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", steward)
    resource = ResourceManifest(
        resource_id="res_demo_workflow",
        resource_type="cursor_rule",
        title="Demo 快速开发工作流",
        owner_user_id=actor.user_id,
        workspace_id="agent",
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display=".cursor/rules/mvp-demo.mdc",
            relative_path=".cursor/rules/mvp-demo.mdc",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:demo-workflow",
            metadata={"route_hint": "project_view", "project_context_role": "project_rule"},
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="用于快速验证技术方案或框架能力的 Demo 工作流。", tags=["cursor-rule", "project-rule"], intents=["项目规则"]),
        status="shared",
    )

    broker.publish_resource(resource, actor)
    maintenance = broker.registry.run_maintenance_jobs(limit=1)
    manifest = read_json(json_files(team / "resources")[0])

    assert maintenance["processed"][0]["status"] == "completed"
    assert manifest["source"]["metadata"]["central_steward_status"] == "classified"
    assert manifest["source"]["metadata"]["central_view_route"] == "capabilities"
    assert json_files(team / "capabilities")


def test_project_maintainers_cli_sets_gz_ids_and_rejects_invalid_ids(tmp_path: Path) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    broker = configured_broker(tmp_path, home)

    try:
        register_code = cli_main(["--home", str(home), "--team-home", str(team), "register", "gz9999"])
        set_code = cli_main(
            [
                "--home",
                str(home),
                "--team-home",
                str(team),
                "project",
                "maintainers",
                "--project-id",
                "weiguang_server",
                "--set",
                "gz1270",
                "--set",
                "gz1001",
                "--display-name",
                "微光服务端",
                "--create-if-missing",
            ]
        )
        invalid_code = cli_main(
            [
                "--home",
                str(home),
                "--team-home",
                str(team),
                "project",
                "maintainers",
                "--project-id",
                "weiguang_server",
                "--set",
                "bad-user",
            ]
        )
    finally:
        stop_server(broker)
    project_payload = read_json(json_files(team / "projects")[0])

    assert register_code == 0
    assert set_code == 0
    assert invalid_code == 1
    assert [item["user_id"] for item in project_payload["maintainers"]] == ["gz1270", "gz1001"]


def test_project_maintainer_updates_require_admin_or_existing_maintainer(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    bootstrap_actor = Identity(user_id="gz9999", local_device_id="admin-device", team_id="weiguang")
    maintainer = Identity(user_id="gz1001", local_device_id="maintainer-device", team_id="weiguang")
    intruder = Identity(user_id="gz2000", local_device_id="intruder-device", team_id="weiguang")

    bootstrapped = broker.set_project_maintainers(
        "weiguang_server",
        ["gz1001"],
        bootstrap_actor,
        display_name="微光服务端",
        create_if_missing=True,
    )
    forbidden = broker.set_project_maintainers("weiguang_server", ["gz2000"], intruder)
    maintainer_update = broker.set_project_maintainers("weiguang_server", ["gz1001", "gz2000"], maintainer)
    broker.store.write_json(broker.paths.team_admins, {"team_admin_user_ids": ["gz9999"]})
    admin_update = broker.set_project_maintainers("weiguang_server", ["gz1270"], bootstrap_actor)

    assert bootstrapped["status"] == "ok"
    assert forbidden["status"] == "forbidden"
    assert forbidden["reason"] == "team_admin_or_project_maintainer_required"
    assert maintainer_update["status"] == "ok"
    assert [item["user_id"] for item in maintainer_update["project"]["maintainers"]] == ["gz1001", "gz2000"]
    assert admin_update["status"] == "ok"
    assert [item["user_id"] for item in admin_update["project"]["maintainers"]] == ["gz1270"]


def test_central_view_route_controls_capability_view(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_user_note",
        resource_type="context_note",
        title="用户侧方案备注",
        owner_user_id=actor.user_id,
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="个人备注",
            relative_path="notes/user-note.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:user-note",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="用户侧方案备注摘要。", tags=["note"], intents=["方案补充"]),
        status="shared",
    )

    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "用户侧方案备注摘要。",
            "tags": ["user-note"],
            "intents": ["方案补充"],
            "view_route": "users",
            "reason": "该资源服务用户个人视图，不应进入团队能力视图。",
            "confidence": 0.7,
        },
    )

    published = broker.publish_resource(resource, actor)

    manifest = read_json(json_files(team / "resources")[0])
    search_doc = search_doc_by_id(team, published["resource_id"])
    assert published["status"] == "ok"
    assert manifest["source"]["metadata"]["central_view_route"] == "users"
    assert search_doc["view_route"] == "users"
    assert not json_files(team / "capabilities")


def test_central_steward_applies_rich_contract_metadata(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_plan_workflow",
        resource_type="workflow",
        title="方案对齐工作流",
        description="从想法整理为产品方案、技术方案和任务书。",
        owner_user_id=actor.user_id,
        space="personal",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="个人 workflow：方案对齐",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:plan-workflow",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="旧摘要。", tags=["plan"], intents=["整理"]),
        status="shared",
    )

    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "schema_version": "central_steward.v2",
            "summary": "用于把模糊想法收敛成产品方案、技术方案和任务书的跨项目工作流。",
            "tags": ["product-plan", "tech-plan", "workflow", "workflow"],
            "intents": ["方案整理", "技术对齐", "任务拆解"],
            "examples": ["把一个粗略想法整理成正式技术方案", "把产品方案拆成实现任务书"],
            "view_route": "capabilities",
            "reason": "该资源是跨项目可复用工作流，适合进入团队能力视图。",
            "recommend_reason": "当前任务涉及方案收敛或任务拆解时优先推荐。",
            "applicability": ["产品方案整理", "技术方案收敛"],
            "anti_applicability": ["需要读取项目源码细节的调试任务"],
            "risk_flags": ["scope_requires_confirmation"],
            "confidence": 0.88,
            "maintenance_actions": [
                {
                    "action_type": "promote",
                    "reason": "可沉淀为团队通用方案工作流。",
                    "priority": "high",
                }
            ],
        },
    )

    published = broker.publish_resource(resource, actor)

    manifest = read_json(json_files(team / "resources")[0])
    search_doc = search_doc_by_id(team, published["resource_id"])
    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]

    assert published["status"] == "ok"
    assert manifest["content_index"]["examples"] == ["把一个粗略想法整理成正式技术方案", "把产品方案拆成实现任务书"]
    assert manifest["source"]["metadata"]["central_recommend_reason"] == "当前任务涉及方案收敛或任务拆解时优先推荐。"
    assert manifest["source"]["metadata"]["central_applicability"] == ["产品方案整理", "技术方案收敛"]
    assert manifest["source"]["metadata"]["central_risk_flags"] == ["scope_requires_confirmation"]
    assert search_doc["central_recommend_reason"] == "当前任务涉及方案收敛或任务拆解时优先推荐。"
    assert search_doc["applicability"] == ["产品方案整理", "技术方案收敛"]
    assert search_doc["examples"] == ["把一个粗略想法整理成正式技术方案", "把产品方案拆成实现任务书"]
    assert any(item["action_type"] == "risk_hint" for item in actions)
    assert any(item["action_type"] == "maintenance_action" for item in actions)
    assert {item["job_type"] for item in jobs} >= {
        "central_steward_risk_review",
        "central_steward_action_promote",
    }
    assert any(item["payload"]["priority"] == "high" for item in jobs)


def test_low_confidence_central_steward_keeps_resource_pending(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_unclear",
        resource_type="context_note",
        title="一些不明确的备注",
        owner_user_id=actor.user_id,
        space="personal",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="个人备注",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:unclear",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="不明确备注。", tags=["note"], intents=["补充"]),
        status="shared",
    )

    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "证据不足，无法稳定判断该备注应进入哪个中央视图。",
            "tags": ["note"],
            "intents": ["补充"],
            "view_route": "capabilities",
            "reason": "manifest 信息过少。",
            "confidence": 0.2,
        },
    )

    published = broker.publish_resource(resource, actor)

    manifest = read_json(json_files(team / "resources")[0])
    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    assert published["status"] == "ok"
    assert manifest["source"]["metadata"]["central_steward_status"] == "pending"
    assert manifest["source"]["metadata"]["central_view_route"] == "users"
    assert manifest["source"]["metadata"]["central_view_route_source"] == "engineering_pending_fallback"
    assert manifest["quality"]["review_state"] == "central_steward_pending"
    assert not json_files(team / "capabilities")
    assert any(item["action_type"] == "llm_low_confidence" for item in actions)
    assert jobs[0]["job_type"] == "central_steward_retry_classification"
    assert jobs[0]["payload"]["retryable"] is True


def test_schema_validator_rejects_malformed_central_steward_response(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_bad_schema",
        resource_type="workflow",
        title="坏 schema 工作流",
        owner_user_id=actor.user_id,
        space="personal",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="workflow/bad-schema.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:bad-schema",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="坏 schema 摘要。", tags=["workflow"], intents=["方案整理"]),
        status="shared",
    )
    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "结构错误的响应。",
            "tags": "workflow",
            "intents": ["方案整理"],
            "view_route": "capabilities",
            "reason": "tags 应该是数组。",
            "confidence": 0.8,
        },
    )

    broker.publish_resource(resource, actor)

    manifest = read_json(json_files(team / "resources")[0])
    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    assert manifest["source"]["metadata"]["central_steward_status"] == "pending"
    assert any(item["action_type"] == "llm_invalid_response" for item in actions)
    invalid = next(item for item in actions if item["action_type"] == "llm_invalid_response")
    assert "$.tags:type_array_required" in invalid["payload"]["errors"]


def test_retry_pending_steward_resources_reclassifies_when_llm_recovers(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")
    resource = ResourceManifest(
        resource_id="res_retry",
        resource_type="workflow",
        title="待重试工作流",
        owner_user_id=actor.user_id,
        space="personal",
        visibility="team",
        source=ResourceSource(
            source_type="owner_local_file",
            locator="owner-local-resource-locator",
            path_display="workflow/retry.md",
            owner_endpoint_id=actor.local_device_id,
            last_known_hash="sha256:retry",
        ),
        content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
        access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
        content_index=ContentIndex(summary="待重试摘要。", tags=["workflow"], intents=["方案整理"]),
        status="shared",
    )

    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "证据不足。",
            "tags": ["workflow"],
            "intents": ["方案整理"],
            "view_route": "capabilities",
            "reason": "首次置信度不足。",
            "confidence": 0.2,
        },
    )
    broker.publish_resource(resource, actor)

    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "可复用的方案整理工作流。",
            "tags": ["workflow"],
            "intents": ["方案整理"],
            "view_route": "capabilities",
            "reason": "重试后证据足够，可进入团队能力视图。",
            "confidence": 0.83,
        },
    )

    retried = broker.registry.retry_pending_steward_resources(limit=5)
    manifest = read_json(json_files(team / "resources")[0])

    assert retried["retried"][0]["resource_id"] == "res_retry"
    assert retried["retried"][0]["status"] == "classified"
    assert manifest["source"]["metadata"]["central_steward_status"] == "classified"
    assert manifest["source"]["metadata"]["central_view_route"] == "capabilities"
    assert json_files(team / "capabilities")


def test_duplicate_hint_only_keeps_existing_resource_ids(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = TeamBroker(team)
    actor = Identity(user_id="gz1001", local_device_id="device_gz1001", team_id="weiguang")

    def make_resource(resource_id: str, title: str) -> ResourceManifest:
        return ResourceManifest(
            resource_id=resource_id,
            resource_type="workflow",
            title=title,
            owner_user_id=actor.user_id,
            space="personal",
            visibility="team",
            source=ResourceSource(
                source_type="owner_local_file",
                locator="owner-local-resource-locator",
                path_display=title,
                owner_endpoint_id=actor.local_device_id,
                last_known_hash=f"sha256:{resource_id}",
            ),
            content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
            access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
            content_index=ContentIndex(summary=title, tags=["workflow"], intents=["方案整理"]),
            status="shared",
        )

    def steward(_task, payload, **_kwargs):
        resource_id = payload["resource"]["resource_id"]
        decision = {
            "summary": "方案整理工作流。",
            "tags": ["workflow"],
            "intents": ["方案整理"],
            "view_route": "capabilities",
            "reason": "跨项目可复用工作流。",
            "confidence": 0.82,
        }
        if resource_id == "res_second":
            decision["duplicate_hint"] = {
                "resource_ids": ["res_first", "res_missing"],
                "confidence": 0.9,
                "reason": "与已有方案整理工作流高度相似。",
            }
        return decision

    monkeypatch.setattr("shared_context.central.registry.central_steward_json", steward)

    first = broker.publish_resource(make_resource("res_first", "方案整理工作流 A"), actor)
    second = broker.publish_resource(make_resource("res_second", "方案整理工作流 B"), actor)

    actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    duplicate_actions = [item for item in actions if item["action_type"] == "duplicate_hint"]
    merge_jobs = [item for item in jobs if item["job_type"] == "central_steward_merge_proposal"]
    maintenance = broker.registry.run_maintenance_jobs(limit=10)
    updated_jobs = [read_json(path) for path in json_files(team / "timeline" / "maintenance_jobs")]
    updated_actions = [read_json(path) for path in json_files(team / "timeline" / "steward_actions")]
    assert first["status"] == "ok"
    assert second["status"] == "ok"
    assert duplicate_actions
    assert duplicate_actions[0]["payload"]["resource_ids"] == ["res_first"]
    assert merge_jobs
    assert merge_jobs[0]["payload"]["related_resource_ids"] == ["res_first"]
    assert merge_jobs[0]["payload"]["proposal"] == "compare_then_merge_deprecate_or_keep_separate"
    assert merge_jobs[0]["payload"]["alias_map"] == {"res_second": "res_first"}
    assert any(item["status"] == "proposed" and item["job_type"] == "central_steward_merge_proposal" for item in updated_jobs)
    assert any(item["action_type"] == "merge_proposal" for item in updated_actions)
    assert any(item["job_type"] == "central_steward_merge_proposal" for item in maintenance["processed"])


def test_recommendation_is_risk_aware_and_exposes_central_boundaries() -> None:
    requester = Identity(user_id="gz2000", local_device_id="device_gz2000", team_id="weiguang")

    def make_resource(resource_id: str, title: str, confidence: float, metadata: dict) -> ResourceManifest:
        resource = ResourceManifest(
            resource_id=resource_id,
            resource_type="workflow",
            title=title,
            owner_user_id="gz1001",
            space="team",
            visibility="team",
            source=ResourceSource(
                source_type="owner_local_file",
                locator="owner-local-resource-locator",
                path_display=title,
                owner_endpoint_id="device_gz1001",
                metadata=metadata,
            ),
            content_strategy=ContentStrategy(mode="owner_read_through", snapshot_policy="summary_only"),
            access=AccessPolicy(discover=["team:weiguang"], read=["team:weiguang"], publish_state="shared"),
            content_index=ContentIndex(summary=title, tags=["workflow"], intents=["方案整理"]),
            status="shared",
        )
        resource.quality.confidence = confidence
        return resource

    risky = make_resource(
        "res_risky",
        "敏感方案整理工作流",
        0.95,
        {
            "central_view_route": "capabilities",
            "central_risk_flags": ["sensitive_content_detected"],
            "central_applicability": ["授权环境内方案整理"],
            "central_anti_applicability": ["需要直接读取敏感原文"],
            "central_recommend_reason": "只在授权边界明确时推荐。",
        },
    )
    safe = make_resource("res_safe", "通用方案整理工作流", 0.75, {"central_view_route": "capabilities"})

    result = RecommendationEngine().recommend([risky, safe], requester, None, query="", limit=2)
    risky_payload = next(item for item in result if item["resource_id"] == "res_risky")

    assert result[0]["resource_id"] == "res_safe"
    assert risky_payload["requires_user_confirmation"] is True
    assert risky_payload["risk_flags"] == ["sensitive_content_detected"]
    assert risky_payload["applicability"] == ["授权环境内方案整理"]
    assert risky_payload["anti_applicability"] == ["需要直接读取敏感原文"]


def test_high_risk_resource_blocks_full_pack_and_snapshot(monkeypatch, tmp_path: Path) -> None:
    team = tmp_path / "team"
    owner_home = tmp_path / "owner_home"
    requester_home = tmp_path / "requester_home"
    broker = configured_broker(tmp_path, owner_home, requester_home)
    owner_project = make_project(tmp_path, "owner_project")
    requester_project = make_project(tmp_path, "requester_project")
    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        lambda *_args, **_kwargs: {
            "summary": "含敏感风险的团队工作流摘要。",
            "tags": ["workflow"],
            "intents": ["方案整理"],
            "view_route": "capabilities",
            "reason": "资源可复用，但 manifest 提示存在敏感内容风险。",
            "risk_flags": ["sensitive_content_detected"],
            "confidence": 0.82,
        },
    )
    try:
        owner = LocalSidecar(owner_home, team)
        requester = LocalSidecar(requester_home, team)
        owner.setup_workspace(str(owner_project), user_id="gz1001", team_id="weiguang", confirmed_by_user=True)
        requester.setup_workspace(str(requester_project), user_id="gz1002", team_id="weiguang", confirmed_by_user=True)
        owner_id = resource_ids(owner.recommend_context_resources(query="Chinese", workspace_path=str(owner_project)))[0]
        published = owner.submit_context_resource(owner_id, visibility="team", confirmed_by_user=True)
        owner.team.set_owner_endpoint_status(owner.state.require_identity().local_device_id, "offline")

        access = requester.check_context_access(published["resource_id"], workspace_path=str(requester_project))
        packed = requester.get_context_pack([published["resource_id"]], task="risk", workspace_path=str(requester_project))
    finally:
        stop_server(broker)

    assert access["risk_policy"]["full_read_blocked"] is True
    assert access["allowed_operations"] == ["summary"]
    assert not packed["loaded_resources"]
    assert packed["skipped_resources"][0]["requires_user_confirmation"] is True
    assert "central_risk_requires_owner_confirmation" in packed["skipped_resources"][0]["reason"]
    assert "snapshot_fallback" not in packed["pack"]


def json_files(path: Path) -> list[Path]:
    return sorted(item for item in path.glob("*.json") if item.is_file())


def read_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def search_doc_payloads(team: Path) -> list[dict]:
    docs: list[dict] = []
    for path in sorted((team / "indexes" / "search" / "docs").glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                docs.append(json.loads(line))
    return docs


def search_doc_by_id(team: Path, resource_id: str) -> dict:
    return next(item for item in search_doc_payloads(team) if item["resource_id"] == resource_id)


def compact_lexical_keys(team: Path, index_name: str) -> set[str]:
    keys: set[str] = set()
    for path in json_files(team / "indexes" / "search" / "lexical" / index_name):
        payload = read_json(path)
        keys.update(payload.get("keys", {}).keys())
    return keys


def central_llm_route(view_route: str):
    def _route(*_args, **_kwargs):
        return {
            "summary": f"Central Steward LLM 将资源分类到 {view_route} 视图。",
            "tags": [f"{view_route}-tag"],
            "intents": [f"{view_route}-intent"],
            "view_route": view_route,
            "reason": f"测试中模拟 Central Steward LLM 输出 {view_route}。",
            "risk_flags": [],
            "confidence": 0.82,
            "maintenance_actions": [],
        }

    return _route


class OfflineTeam:
    def search_meta(self, *_args, **_kwargs) -> dict:
        return {"status": "broker_unavailable"}

    def search_resources(self, *_args, **_kwargs) -> dict:
        return {"status": "broker_unavailable", "resources": []}

    def get_resource(self, *_args, **_kwargs):
        return None


def configured_broker(tmp_path: Path, *homes: Path):
    team = tmp_path / "team"
    broker = start_broker(team)
    broker_url = f"http://127.0.0.1:{broker.server_port}"
    for home in homes:
        write_runtime_config(home, broker_url)
    return broker
