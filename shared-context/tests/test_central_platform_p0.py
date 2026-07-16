from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
import json
import os
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from shared_context.central.http_server import make_broker_server
from shared_context.central.broker import TeamBroker
from shared_context.central.registry import CentralRegistry
from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.http_client import post_json
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ProjectMaintainer,
    ProjectRecord,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.central_client import HttpTeamBrokerClient


def _register(
    base_url: str,
    *,
    user_id: str,
    endpoint_id: str,
) -> HttpTeamBrokerClient:
    client = HttpTeamBrokerClient(base_url, "broker-token")
    result = client.register_owner_endpoint(
        endpoint_id,
        user_id,
        "team-a",
        token=f"secret-{endpoint_id}",
    )
    assert result["status"] == "ok"
    return client


def _headers(endpoint_id: str) -> dict[str, str]:
    return {
        "X-Shared-Context-Endpoint": endpoint_id,
        "X-Shared-Context-Endpoint-Token": f"secret-{endpoint_id}",
    }


def _manifest(
    *,
    resource_id: str,
    owner: Identity,
    workspace_id: str,
    content: str = "v1",
) -> ResourceManifest:
    return ResourceManifest(
        resource_id=resource_id,
        resource_type="workflow",
        title="Secret workflow",
        owner_user_id=owner.user_id,
        workspace_id=workspace_id,
        space="project",
        visibility="project",
        source=ResourceSource(
            source_type="synthetic_catalog_resource",
            owner_endpoint_id=owner.local_device_id,
            repo_fingerprint="repo_secret",
            last_known_hash=sha256_text(content),
            metadata={"workspace_display_name": "Secret Project"},
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            snapshot_policy="summary_only",
        ),
        access=AccessPolicy(
            discover=[f"project:{workspace_id}"],
            read=[f"project:{workspace_id}"],
            publish_state="shared",
        ),
        content_index=ContentIndex(
            summary="secretflow reusable workflow",
            tags=["secretflow"],
            intents=["secretflow"],
        ),
        status="shared",
    )


def test_generic_search_is_read_only_and_maintenance_repairs_missing_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_search_recovery",
        owner=owner,
        workspace_id="workspace-search-recovery",
    )
    resource.space = "team"
    resource.visibility = "team"
    resource.access.discover = ["team:team-a"]
    resource.access.read = ["team:team-a"]
    assert broker.publish_resource(resource, owner)["status"] == "ok"

    original_rebuild = broker.registry.rebuild_indexes
    rebuild_calls: list[bool] = []

    def counted_rebuild(*, rebuild_overview: bool = True) -> None:
        rebuild_calls.append(rebuild_overview)
        original_rebuild(rebuild_overview=rebuild_overview)

    monkeypatch.setattr(broker.registry, "rebuild_indexes", counted_rebuild)

    # A current immutable generation is reused without a rebuild or a full
    # integrity walk on every Agent query.
    monkeypatch.setattr(
        broker.registry,
        "_validate_search_generation",
        lambda *_args, **_kwargs: pytest.fail(
            "current search must use the validated immutable generation"
        ),
    )
    current = broker.search_resources(owner, query="secretflow")
    assert current["status"] == "ok"
    assert rebuild_calls == []

    # Removing the derived pointer must not turn the next user request into a
    # catalog scan/rebuild.  Both search and user inspection fail visibly and
    # leave recovery to the maintenance worker.
    monkeypatch.undo()
    broker.registry.paths.team_search_current.unlink()
    monkeypatch.setattr(broker.registry, "rebuild_indexes", counted_rebuild)
    unavailable = broker.search_resources(owner, query="secretflow")
    inspected = broker.inspect_user_context(owner.user_id, owner)
    assert unavailable["status"] == "index_unavailable"
    assert inspected["status"] == "partial"
    assert inspected["index_state"] == "maintenance_rebuild_required"
    assert rebuild_calls == []

    maintenance = broker.process_internal_maintenance_jobs(limit=0)
    assert maintenance["search_index"]["status"] == "rebuilt"
    assert rebuild_calls == [False]
    recovered = broker.search_resources(owner, query="secretflow")
    assert recovered["status"] == "ok"
    assert [item["resource_id"] for item in recovered["resources"]] == [
        resource.resource_id
    ]


def test_generic_maintenance_does_not_rebuild_current_generation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_search_current",
        owner=owner,
        workspace_id="workspace-search-current",
    )
    assert broker.publish_resource(resource, owner)["status"] == "ok"
    monkeypatch.setattr(
        broker.registry,
        "rebuild_indexes",
        lambda **_kwargs: pytest.fail(
            "unchanged maintenance must not rebuild Generic search"
        ),
    )

    maintenance = broker.process_internal_maintenance_jobs(limit=0)

    assert maintenance["status"] == "ok"
    assert maintenance["search_index"]["status"] == "current"
    assert maintenance["search_index"]["rebuilt"] is False


def test_generic_read_paths_never_scan_authoritative_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_derived_read_only",
        owner=owner,
        workspace_id="workspace-derived-read-only",
    )
    resource.space = "team"
    resource.visibility = "team"
    resource.access.discover = ["team:team-a"]
    resource.access.read = ["team:team-a"]
    assert broker.publish_resource(resource, owner)["status"] == "ok"

    # Re-opening validates authority once at the startup maintenance boundary;
    # the first subsequent search still has to load query hints from the
    # immutable generation rather than from an in-memory rebuild side effect.
    registry = CentralRegistry(broker.store)

    def authority_scan_forbidden(*_args, **_kwargs):
        raise AssertionError("request_must_not_scan_generic_authority")

    monkeypatch.setattr(registry, "list_resources", authority_scan_forbidden)
    monkeypatch.setattr(registry, "list_projects", authority_scan_forbidden)
    monkeypatch.setattr(registry, "_user_aliases", authority_scan_forbidden)

    searched = registry.search_resources(
        owner,
        query="secretflow",
        rerank="off",
    )
    meta = registry.search_meta(owner)
    inspected = registry.inspect_user_context(owner.user_id, owner)
    assert searched["status"] == "ok"
    assert [item["resource_id"] for item in searched["resources"]] == [
        resource.resource_id
    ]
    assert meta["resource_count"] == 1
    assert [item["resource_id"] for item in inspected["resources"]] == [
        resource.resource_id
    ]

    # Missing derived state is visible but still cannot turn a request into a
    # rebuild or into an authority existence probe.
    registry.paths.team_search_current.unlink()
    assert registry.search_resources(owner, query="secretflow")["status"] == (
        "index_unavailable"
    )
    assert registry.search_meta(owner)["status"] == "index_unavailable"
    assert registry.inspect_user_context(owner.user_id, owner)["status"] == (
        "partial"
    )


def test_generic_inspect_rejects_tampered_immutable_sqlite_and_recovers(
    tmp_path: Path,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_inspect_integrity",
        owner=owner,
        workspace_id="workspace-inspect-integrity",
    )
    resource.space = "team"
    resource.visibility = "team"
    resource.access.discover = ["team:team-a"]
    resource.access.read = ["team:team-a"]
    assert broker.publish_resource(resource, owner)["status"] == "ok"
    root = broker.registry._active_search_root()
    index_path = root / "user_inspect.sqlite3"
    encoded = bytearray(index_path.read_bytes())
    encoded[-1] ^= 0x01
    index_path.write_bytes(encoded)
    # Immutable generations are fully sealed on process start/pointer switch;
    # clearing the validated seal simulates the next Broker process without
    # imposing an O(index-files) integrity walk on every Agent request.
    broker.registry._clear_search_generation_caches()

    searched = broker.search_resources(owner, query="secretflow")
    inspected = broker.inspect_user_context(owner.user_id, owner)
    assert searched["status"] == "index_unavailable"
    assert inspected["status"] == "partial"
    assert inspected["index_state"] == "maintenance_rebuild_required"
    assert inspected["resources"] == []

    maintenance = broker.process_internal_maintenance_jobs(limit=0)
    assert maintenance["search_index"]["status"] == "rebuilt"
    recovered = broker.inspect_user_context(owner.user_id, owner)
    assert [item["resource_id"] for item in recovered["resources"]] == [
        resource.resource_id
    ]


def test_empty_authority_retires_pointer_without_failing_slow_windows_reader(
    tmp_path: Path,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_empty_retirement",
        owner=owner,
        workspace_id="workspace-empty-retirement",
    )
    resource.space = "team"
    resource.visibility = "team"
    resource.access.discover = ["team:team-a"]
    resource.access.read = ["team:team-a"]
    assert broker.publish_resource(resource, owner)["status"] == "ok"
    root = broker.registry._active_search_root()
    index_path = root / "user_inspect.sqlite3"
    connection = sqlite3.connect(
        index_path.resolve().as_uri() + "?mode=ro&immutable=1",
        uri=True,
    )
    try:
        assert connection.execute(
            "SELECT COUNT(*) FROM inspect_meta"
        ).fetchone()[0] == 3
        for path in broker.paths.team_resources.glob("*.json"):
            path.unlink()
        for path in broker.paths.team_projects.glob("*.json"):
            path.unlink()
        old_epoch = time.time() - 7200
        os.utime(root, (old_epoch, old_epoch))

        maintenance = broker.registry.maintain_search_indexes()

        assert maintenance["status"] == "empty_unmaterialized"
        assert not broker.paths.team_search_current.exists()
        # The already-open immutable reader remains usable whether Windows
        # deferred physical cleanup or the filesystem retained its handle.
        assert connection.execute(
            "SELECT COUNT(*) FROM inspect_meta"
        ).fetchone()[0] == 3
        assert broker.search_resources(owner, query="secretflow")[
            "index_state"
        ] == "empty_unmaterialized"
    finally:
        connection.close()
    # Once the slow reader releases its handle, keep=0 must not retain a
    # forever-orphaned newest generation merely because no active pointer
    # exists.
    if broker.paths.team_search_generations.is_dir():
        for path in broker.paths.team_search_generations.iterdir():
            if path.is_dir() and not path.name.startswith(".building-"):
                os.utime(path, (old_epoch, old_epoch))
    assert broker.registry.maintain_search_indexes()["status"] == (
        "empty_unmaterialized"
    )
    assert not [
        path
        for path in broker.paths.team_search_generations.glob("*")
        if path.is_dir() and not path.name.startswith(".building-")
    ]


def test_generic_inspect_does_not_leak_private_project_through_visible_resource(
    tmp_path: Path,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    viewer = Identity("gz1002", "viewer", team_id="team-a")
    private_project_id = "private-project-identity-must-not-leak"
    assert broker.upsert_project(
        ProjectRecord(
            project_id=private_project_id,
            display_name="PRIVATE_PROJECT_DISPLAY_MUST_NOT_LEAK",
            workspace_ids=[private_project_id],
            visibility="private",
            created_by=owner.user_id,
            maintainers=[ProjectMaintainer(user_id=owner.user_id)],
            member_user_ids=[owner.user_id],
        ),
        owner,
    )["status"] == "ok"
    resource = _manifest(
        resource_id="res_team_visible_private_project",
        owner=owner,
        workspace_id=private_project_id,
    )
    resource.space = "team"
    resource.visibility = "team"
    resource.access.discover = ["team:team-a"]
    resource.access.read = ["team:team-a"]
    assert broker.publish_resource(resource, owner)["status"] == "ok"

    inspected = broker.inspect_user_context(owner.user_id, viewer)
    serialized = json.dumps(inspected, ensure_ascii=False)
    assert [item["resource_id"] for item in inspected["resources"]] == [
        resource.resource_id
    ]
    assert inspected["projects"] == []
    assert private_project_id not in serialized
    assert "PRIVATE_PROJECT_DISPLAY_MUST_NOT_LEAK" not in serialized
    assert "workspace_id" not in inspected["resources"][0]


def test_generic_generation_publication_serializes_concurrent_builders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_concurrent_generation",
        owner=owner,
        workspace_id="workspace-concurrent-generation",
    )
    assert broker.publish_resource(resource, owner)["status"] == "ok"
    registries = [broker.registry, CentralRegistry(broker.store)]
    for registry in registries:
        monkeypatch.setattr(
            registry,
            "_prune_search_generations",
            lambda **_kwargs: pytest.fail(
                "generation publication must not synchronously prune readers"
            ),
        )

    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = [
            pool.submit(
                registries[index % len(registries)].rebuild_indexes,
                rebuild_overview=False,
            )
            for index in range(4)
        ]
        for future in futures:
            future.result(timeout=30)

    for registry in registries:
        assert registry._active_search_root().is_dir()
    assert not list(
        broker.paths.team_search_generations.glob(".building-*")
    )
    current = broker.store.read_json(broker.paths.team_search_current, {})
    assert current["build_complete"] is True
    assert current["generation_digest"]


def test_project_scope_service_preserves_public_and_nonmaintainer_projects(
    tmp_path: Path,
) -> None:
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    broker = server.governance_control_plane.broker
    assert broker is not None
    owner = Identity("gz1001", "owner", team_id="team-a")
    member = AuthenticatedPrincipal("gz1002", "member", "team-a")
    intruder = AuthenticatedPrincipal("gz1003", "intruder", "team-a")

    created = broker.upsert_project(
        ProjectRecord(
            project_id="project-a",
            display_name="Project A",
            workspace_ids=["workspace-a"],
            visibility="public",
            maintainers=[ProjectMaintainer(user_id=owner.user_id)],
            member_user_ids=[owner.user_id, member.user_id],
            created_by=owner.user_id,
        ),
        owner,
    )
    members_result = broker.set_project_members(
        "project-a",
        [owner.user_id, member.user_id],
        owner,
    )
    assert members_result["status"] == "ok"
    created = {
        **created,
        "project": members_result["project"],
    }
    before = deepcopy(created["project"])

    preserved = broker.project_service.ensure_owner_private_workspace(
        member,
        workspace_id="workspace-a",
        display_name="Forged replacement",
        aliases=["forged"],
        repo_fingerprints=["repo-forged"],
    )
    forbidden = broker.project_service.ensure_owner_private_workspace(
        intruder,
        workspace_id="workspace-a",
        display_name="Intruder replacement",
        aliases=["intruder"],
        repo_fingerprints=["repo-intruder"],
    )
    after = broker.registry.find_project("project-a")
    scope = broker.scope_directory.resolve_workspace_project_scope(
        member,
        "workspace-a",
    )
    server.server_close()

    assert preserved["status"] == "ok"
    assert preserved["action"] == "existing_project_preserved"
    assert forbidden == {
        "status": "forbidden",
        "reason": "workspace_project_membership_required",
    }
    assert after is not None
    assert after.visibility == "public"
    assert after.display_name == before["display_name"]
    assert after.aliases == before["aliases"]
    assert after.repo_fingerprints == before["repo_fingerprints"]
    assert scope.subject_id == "project-a"
    assert set(scope.member_user_ids) == {"gz1001", "gz1002"}
    assert not hasattr(broker.registry, "upsert_project")


def test_project_scope_projection_failure_rolls_back_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    actor = Identity("gz1001", "owner", team_id="team-a")
    scope_ref = broker.project_service.scope_projector.project_scope_ref(
        "project-failed"
    )

    def fail_projection(*_args: object, **_kwargs: object) -> object:
        raise RuntimeError("injected_scope_projection_failure")

    monkeypatch.setattr(
        broker.project_service.scope_projector,
        "project_project_record",
        fail_projection,
    )
    with pytest.raises(
        RuntimeError,
        match="injected_scope_projection_failure",
    ):
        broker.upsert_project(
            ProjectRecord(
                project_id="project-failed",
                display_name="Must Roll Back",
                maintainers=[ProjectMaintainer(user_id=actor.user_id)],
                member_user_ids=[actor.user_id],
                created_by=actor.user_id,
            ),
            actor,
        )

    assert broker.registry.find_project("project-failed") is None
    assert broker.scope_directory.get_governed_scope(scope_ref) is None
    assert broker.project_service.list_authorized(
        AuthenticatedPrincipal(actor.user_id, actor.local_device_id, actor.team_id)
    ) == []


def test_internal_worker_is_the_only_generic_steward_runner(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    calls: list[str] = []

    def steward(_action: str, payload: dict, **_kwargs: object) -> dict:
        items = payload.get("resources") or [payload["resource"]]
        calls.extend(str(item["resource_id"]) for item in items)
        decisions = [
            {
                "resource_id": item["resource_id"],
                "summary": "Governed workflow",
                "tags": ["secretflow"],
                "intents": ["secretflow"],
                "examples": [],
                "view_route": "projects",
                "reason": "project workflow",
                "recommend_reason": "reuse",
                "applicability": [],
                "anti_applicability": [],
                "risk_flags": [],
                "confidence": 0.9,
                "maintenance_actions": [],
            }
            for item in items
        ]
        if _action == "classify_resource":
            return decisions[0]
        return {
            "schema_version": "central_steward.v2",
            "decisions": decisions,
        }

    monkeypatch.setattr(
        "shared_context.central.registry.central_steward_json",
        steward,
    )
    server = make_broker_server("127.0.0.1", 0, tmp_path / "team")
    control = server.governance_control_plane
    broker = control.broker
    assert broker is not None
    owner = Identity("gz1001", "owner", team_id="team-a")
    resource = _manifest(
        resource_id="res_worker",
        owner=owner,
        workspace_id="workspace-worker",
    )
    resource.resource_type = "project_rule"

    published = broker.publish_resource(resource, owner)
    pending = broker.registry.find_resource("res_worker")
    assert pending is not None
    assert calls == []
    assert pending.source.metadata["central_steward_status"] == "pending"
    processed = control.process_once(limit_per_route=4)
    classified = broker.registry.find_resource("res_worker")
    project = broker.registry.find_project("workspace-worker")
    scope = broker.scope_directory.get_governed_scope(
        broker.project_service.scope_projector.project_scope_ref(
            "workspace-worker"
        )
    )
    server.server_close()

    assert published["status"] == "ok"
    assert processed["generic"]["processed"]
    assert calls == ["res_worker"], processed["generic"]
    assert project is not None
    assert scope is not None
    assert classified is not None
    assert classified.source.metadata["central_steward_status"] == "classified"


def test_http_workspace_hint_cannot_forge_generic_acl_or_project_listing(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    server = make_broker_server(
        "127.0.0.1",
        0,
        team,
        token="broker-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    owner_client = _register(
        base_url,
        user_id="gz1001",
        endpoint_id="owner",
    )
    attacker_client = _register(
        base_url,
        user_id="gz1002",
        endpoint_id="attacker",
    )
    owner = Identity("gz1001", "owner", team_id="team-a")
    forged_workspace = WorkspaceRecord(
        workspace_id="secret-project",
        root_path="C:/forged/private/path",
        display_name="Secret Project",
        vcs_root="repo_secret",
    )
    try:
        ensured = owner_client.ensure_private_workspace_project(
            workspace_id="secret-project",
            display_name="Secret Project",
            aliases=[],
            repo_fingerprints=["repo_secret"],
        )
        assert ensured["status"] == "ok"
        published = owner_client.publish_resource(
            _manifest(
                resource_id="res_secret",
                owner=owner,
                workspace_id="secret-project",
            ),
            owner,
        )
        assert published["status"] == "ok", published

        owner_search = owner_client.search_resources(
            owner,
            None,
            query="secretflow",
            rerank="off",
        )
        candidate = next(
            item
            for item in owner_search["resources"]
            if item["resource_id"] == "res_secret"
        )
        selector = candidate["exact_selector"]
        attacker = Identity("gz1002", "attacker", team_id="team-a")
        forged_search = attacker_client.search_resources(
            attacker,
            forged_workspace,
            query="secretflow",
            rerank="off",
        )
        forged_meta = attacker_client.search_meta(attacker, forged_workspace)
        forged_inspect = attacker_client.inspect_user_context(
            owner.user_id,
            attacker,
            forged_workspace,
        )
        forged_get = post_json(
            base_url + "/resources/get",
            {
                "resource_id": "res_secret",
                "identity": {"user_id": "gz1001"},
                "workspace": forged_workspace.__dict__,
                "exact_selector": selector,
            },
            token="broker-token",
            extra_headers=_headers("attacker"),
        )
        forged_read = post_json(
            base_url + "/read-through",
            {
                "resource_id": "res_secret",
                "requester": {"user_id": "gz1001"},
                "workspace": forged_workspace.__dict__,
                "load_mode": "summary",
                "exact_selector": selector,
            },
            token="broker-token",
            extra_headers=_headers("attacker"),
        )
        attacker_projects = attacker_client.list_projects()
    finally:
        server.shutdown()
        server.server_close()

    assert forged_search["resources"] == []
    assert forged_meta["resource_count"] == 0
    assert forged_inspect["projects"] == []
    assert forged_inspect["resources"] == []
    assert forged_inspect["owner_endpoints"] == []
    assert forged_inspect["target_user"]["exists"] is False
    assert forged_inspect["counts"]["not_visible_resource_count"] == 0
    assert forged_get["status"] == "not_found"
    assert forged_read["status"] == "needs_permission"
    assert attacker_projects == []


def test_generic_http_exact_selector_rejects_manifest_or_content_drift(
    tmp_path: Path,
) -> None:
    team = tmp_path / "team"
    server = make_broker_server(
        "127.0.0.1",
        0,
        team,
        token="broker-token",
    )
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base_url = f"http://127.0.0.1:{server.server_port}"
    client = _register(base_url, user_id="gz1001", endpoint_id="owner")
    owner = Identity("gz1001", "owner", team_id="team-a")
    try:
        client.ensure_private_workspace_project(
            workspace_id="project-a",
            display_name="Project A",
            aliases=[],
            repo_fingerprints=["repo_secret"],
        )
        first = _manifest(
            resource_id="res_exact",
            owner=owner,
            workspace_id="project-a",
            content="v1",
        )
        first_publish = client.publish_resource(first, owner)
        assert first_publish["status"] == "ok", first_publish
        search = client.search_resources(
            owner,
            query="secretflow",
            rerank="off",
        )
        selector = next(
            item["exact_selector"]
            for item in search["resources"]
            if item["resource_id"] == "res_exact"
        )
        exact_get = post_json(
            base_url + "/resources/get",
            {
                "resource_id": "res_exact",
                "identity": {},
                "exact_selector": selector,
            },
            token="broker-token",
            extra_headers=_headers("owner"),
        )
        advanced = _manifest(
            resource_id="res_exact",
            owner=owner,
            workspace_id="project-a",
            content="v2",
        )
        assert client.publish_resource(advanced, owner)["status"] == "ok"
        stale_get = post_json(
            base_url + "/resources/get",
            {
                "resource_id": "res_exact",
                "identity": {},
                "exact_selector": selector,
            },
            token="broker-token",
            extra_headers=_headers("owner"),
        )
        stale_read = post_json(
            base_url + "/read-through-slice",
            {
                "resource_id": "res_exact",
                "requester": {},
                "operation": "summary",
                "exact_selector": selector,
            },
            token="broker-token",
            extra_headers=_headers("owner"),
        )
    finally:
        server.shutdown()
        server.server_close()

    assert exact_get["status"] == "ok"
    assert stale_get == {
        "status": "stale",
        "resource_id": "res_exact",
        "reason": "generic_exact_resource_selector_stale",
    }
    assert stale_read["status"] == "stale"
    assert stale_read["reason"] == "generic_exact_resource_selector_stale"


def test_generic_search_reads_only_validated_immutable_generation(
    tmp_path: Path,
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "owner", team_id="team-a")
    assert broker.publish_resource(
        _manifest(
            resource_id="res_index_integrity",
            owner=owner,
            workspace_id="project-integrity",
        ),
        owner,
    )["status"] == "ok"
    root = broker.registry._active_search_root()
    assert root.parent == broker.paths.team_search_generations
    assert not (broker.paths.team_search_index / "docs").exists()

    docs_path = root / "docs" / "shard_00.jsonl"
    encoded = docs_path.read_text(encoding="utf-8")
    docs_path.write_text(
        encoded.replace(
            "secretflow reusable workflow",
            "tampered compact summary",
        ),
        encoding="utf-8",
    )
    broker.registry._clear_search_generation_caches()
    with pytest.raises(
        RuntimeError,
        match="central_search_generation_digest_mismatch",
    ):
        broker.registry._active_search_root()

    # A rebuild publishes a fresh content-addressed directory and atomically
    # switches the pointer without deleting the corrupt root under readers.
    broker.registry.rebuild_indexes()
    assert broker.registry._active_search_root().is_dir()

    # A mutable-root fallback must never become authoritative, even if it
    # contains plausible index files from an interrupted/old build.
    broker.store.write_json(
        broker.paths.team_search_index / "version.json",
        {"schema_version": "central_search.v8"},
    )
    broker.paths.team_search_current.unlink()
    with pytest.raises(
        RuntimeError,
        match="central_search_current_pointer_invalid",
    ):
        broker.registry._active_search_root()

    broker.registry.rebuild_indexes()
    current = broker.store.read_json(broker.paths.team_search_current, {})
    current["generation_dir"] = "../forged"
    broker.store.write_json(broker.paths.team_search_current, current)
    with pytest.raises(
        RuntimeError,
        match="central_search_current_pointer_invalid",
    ):
        broker.registry._active_search_root()
