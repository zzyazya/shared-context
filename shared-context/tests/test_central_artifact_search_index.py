from __future__ import annotations

import json
import threading
import time
from pathlib import Path

import pytest

from shared_context.contracts.artifact_access import (
    artifact_read_installation_proof_digest,
)
from shared_context.central.artifact_registry import (
    ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET,
    ARTIFACT_SEARCH_INDEX_KIND,
    AuthenticatedArtifactPrincipal,
    CentralArtifactConflict,
    CentralArtifactRegistry,
    command_payload_hash,
)
from shared_context.central.control_plane import (
    CentralGovernanceControlPlane,
)
from shared_context.plugin.artifact_registry import artifact_route_view_id


DIGEST = "sha256:" + "a" * 64
WORKSPACE_SCOPE = "workspace:w"


def _principal(
    user_id: str = "owner",
    endpoint_id: str = "endpoint-owner",
    *,
    maintainer: bool = False,
) -> AuthenticatedArtifactPrincipal:
    scopes = frozenset({WORKSPACE_SCOPE, f"owner:{user_id}"})
    return AuthenticatedArtifactPrincipal(
        user_id=user_id,
        endpoint_id=endpoint_id,
        scope_grants=scopes,
        maintainer_scopes=(
            frozenset({WORKSPACE_SCOPE}) if maintainer else frozenset()
        ),
        scope_acl_versions={scope: 1 for scope in scopes},
        scope_lifecycle_epochs={scope: 1 for scope in scopes},
    )


def _publish_payload(
    *,
    title: str,
    local_revision: int,
    artifact_view_revision: int,
    canonical_resource_id: str = "",
    base_record_revision: int = 0,
    base_digest: str = "",
) -> dict:
    local_artifact_id = "local-artifact"
    return {
        "operation": "publish_manifest",
        "local_artifact_id": local_artifact_id,
        "local_binding_id": "local-binding",
        "local_record_revision": local_revision,
        "full_content_digest": DIGEST,
        "bytes_hashed": 10,
        "file_size": 10,
        "canonical_resource_id": canonical_resource_id,
        "base_canonical_record_revision": base_record_revision,
        "base_canonical_content_digest": base_digest,
        "principal_user_id": "owner",
        "principal_endpoint_id": "endpoint-owner",
        "visibility": "project",
        "scope_ref": WORKSPACE_SCOPE,
        "canonical_key": "bounded-search-artifact",
        "artifact_view_id": artifact_route_view_id(
            local_artifact_id,
            "project_context_assets",
            WORKSPACE_SCOPE,
        ),
        "artifact_view_revision": artifact_view_revision,
        "route_scope": "project_context_assets",
        "view_scope_ref": WORKSPACE_SCOPE,
        "manifest": {
            "schema_version": "artifact_manifest.v1",
            "resource_type": "context_asset",
            "title": title,
            "description": f"Search metadata for {title}",
            "route_scope": "project_context_assets",
            "content_index": {
                "summary": title,
                "tags": [title],
                "intents": [],
                "examples": [],
            },
        },
        "read_operations": ["summary", "search", "full_text"],
        "read_principals": ["owner"],
        "read_scopes": [WORKSPACE_SCOPE],
        "acl_version": 1,
        "scope_lifecycle_epoch": 1,
    }


def _submit(
    registry: CentralArtifactRegistry,
    command_id: str,
    payload: dict,
    actor: AuthenticatedArtifactPrincipal,
) -> dict:
    registry.submit_command(
        command_id,
        command_payload_hash(payload),
        str(payload["operation"]),
        payload,
        actor,
    )
    return registry.process_submitted_command(command_id, actor)


def _ack_publish_grant(
    registry: CentralArtifactRegistry,
    actor: AuthenticatedArtifactPrincipal,
    *,
    canonical_view_id: str = "",
) -> None:
    directive = next(
        item
        for item in registry.pending_read_grant_directives(actor)
        if not canonical_view_id
        or item["canonical_view_id"] == canonical_view_id
    )
    local_effect = {
        "grant_id": directive["grant_id"],
        "grant_revision": directive["grant_revision"],
        "canonical_resource_id": directive["canonical_resource_id"],
        "canonical_view_id": directive["canonical_view_id"],
        "canonical_view_revision": directive["canonical_view_revision"],
        "artifact_view_id": directive["artifact_view_id"],
        "artifact_view_revision": directive[
            "expected_artifact_view_revision"
        ],
        "route_scope": directive["route_scope"],
        "governed_scope_ref": directive["governed_scope_ref"],
        "source_binding_id": directive["source_binding_id"],
        "source_binding_revision": directive[
            "expected_source_binding_revision"
        ],
        "local_artifact_id": directive["local_artifact_id"],
        "local_binding_id": directive["local_binding_id"],
        "local_record_revision": directive[
            "expected_local_record_revision"
        ],
        "full_content_digest": directive["expected_full_content_digest"],
        "scope_ref": directive["scope_ref"],
        "acl_version": directive["acl_version"],
        "scope_lifecycle_epoch": directive["scope_lifecycle_epoch"],
        "operations": sorted(directive["operations"]),
        "directive_digest": directive["directive_digest"],
        "installation_state": "active",
    }
    local_effect["installation_proof_digest"] = (
        artifact_read_installation_proof_digest(local_effect)
    )
    registry.acknowledge_read_grant_directive(
        actor,
        {
            "grant_id": directive["grant_id"],
            "grant_revision": directive["grant_revision"],
            "source_binding_id": directive["source_binding_id"],
            "directive_digest": directive["directive_digest"],
            "canonical_resource_id": directive["canonical_resource_id"],
            "canonical_view_id": directive["canonical_view_id"],
            "canonical_view_revision": directive[
                "canonical_view_revision"
            ],
            "artifact_view_id": directive["artifact_view_id"],
            "artifact_view_revision": directive[
                "expected_artifact_view_revision"
            ],
            "route_scope": directive["route_scope"],
            "governed_scope_ref": directive["governed_scope_ref"],
            "effect": "installed",
            "local_effect": local_effect,
        },
    )


def _seed_indexed_view(
    registry: CentralArtifactRegistry,
    db,
    *,
    ordinal: int,
    title: str,
    description: str = "",
    owner_user_id: str = "owner",
    visibility: str = "project",
) -> None:
    canonical_resource_id = f"cart_{ordinal:04d}"
    canonical_view_id = f"cview_{ordinal:04d}"
    timestamp = "2026-07-15T00:00:00+00:00"
    manifest = {
        "schema_version": "artifact_manifest.v1",
        "resource_type": "context_asset",
        "title": title,
        "description": description or title,
        "route_scope": "project_context_assets",
        "canonical_resource_id": canonical_resource_id,
        "canonical_view_id": canonical_view_id,
        "canonical_record_revision": 1,
        "canonical_view_revision": 1,
        "full_content_digest": DIGEST,
        "identity_kind": "canonical_artifact",
        "governed_scope_ref": (
            WORKSPACE_SCOPE if visibility == "project" else f"owner:{owner_user_id}"
        ),
    }
    governed_scope_ref = str(manifest["governed_scope_ref"])
    db.execute(
        """INSERT INTO canonical_artifacts(
               canonical_resource_id, canonical_key, visibility, scope_ref,
               owner_user_id, lifecycle_status, canonical_record_revision,
               full_content_digest, manifest_json, last_change_cursor,
               created_at, updated_at
           ) VALUES(?,?, 'base','',?,'active',1,?,?,0,?,?)""",
        (
            canonical_resource_id,
            f"key-{ordinal:04d}",
            owner_user_id,
            DIGEST,
            json.dumps({"canonical_resource_id": canonical_resource_id}),
            timestamp,
            timestamp,
        ),
    )
    db.execute(
        """INSERT INTO canonical_artifact_views(
               canonical_view_id, canonical_resource_id, route_scope,
               governed_scope_ref, visibility, owner_user_id,
               lifecycle_status, view_revision, manifest_json,
               last_change_cursor, created_at, updated_at
           ) VALUES(?,?,?,?,?,?,'active',1,?,0,?,?)""",
        (
            canonical_view_id,
            canonical_resource_id,
            "project_context_assets",
            governed_scope_ref,
            visibility,
            owner_user_id,
            json.dumps(manifest),
            timestamp,
            timestamp,
        ),
    )
    if visibility == "project":
        source_binding_id = f"source-binding-{ordinal:04d}"
        grant_id = f"grant-{ordinal:04d}"
        db.execute(
            """INSERT INTO canonical_artifact_bindings(
                   source_binding_id, canonical_resource_id,
                   owner_user_id, owner_endpoint_id, local_artifact_id,
                   local_binding_id, local_record_revision, binding_key,
                   full_content_digest, binding_revision, binding_status,
                   endpoint_status, created_at, updated_at
               ) VALUES(?,?,?,?,?,?,?,?,?,1,'active','online',?,?)""",
            (
                source_binding_id,
                canonical_resource_id,
                owner_user_id,
                "endpoint-owner",
                f"local-{ordinal:04d}",
                f"local-binding-{ordinal:04d}",
                1,
                f"binding-key-{ordinal:04d}",
                DIGEST,
                timestamp,
                timestamp,
            ),
        )
        db.execute(
            """INSERT INTO artifact_read_grants(
                   grant_id, canonical_resource_id, canonical_view_id,
                   canonical_view_revision, route_scope, owner_user_id,
                   scope_ref, acl_version, scope_lifecycle_epoch,
                   operations_json, principals_json,
                   canonical_record_revision, full_content_digest,
                   grant_revision, state, command_id,
                   command_payload_hash, created_at, updated_at
               ) VALUES(?,?,?,1,'project_context_assets',?,?,1,1,?,?,1,?,1,
                        'active',?,?,?,?)""",
            (
                grant_id,
                canonical_resource_id,
                canonical_view_id,
                owner_user_id,
                WORKSPACE_SCOPE,
                json.dumps(["summary", "search", "full_text"]),
                json.dumps([owner_user_id]),
                DIGEST,
                f"command-{ordinal:04d}",
                f"hash-{ordinal:04d}",
                timestamp,
                timestamp,
            ),
        )
        db.execute(
            """INSERT INTO artifact_read_grant_bindings(
                   grant_id, source_binding_id, artifact_view_id,
                   expected_artifact_view_revision, owner_endpoint_id,
                   expected_source_binding_revision,
                   expected_local_record_revision,
                   expected_full_content_digest, installation_state,
                   directive_digest, acknowledgement_json, updated_at
               ) VALUES(?,?,?,1,'endpoint-owner',1,1,?,'acknowledged',
                        'directive','{}',?)""",
            (
                grant_id,
                source_binding_id,
                f"aview-{ordinal:04d}",
                DIGEST,
                timestamp,
            ),
        )
    view = db.execute(
        "SELECT * FROM canonical_artifact_views WHERE canonical_view_id=?",
        (canonical_view_id,),
    ).fetchone()
    assert view is not None
    registry._upsert_artifact_search_document(
        db,
        canonical_view_id=canonical_view_id,
        canonical_resource_id=canonical_resource_id,
        partition_keys=registry._artifact_view_partition_keys(db, view),
        view_revision=1,
        manifest=manifest,
        updated_at=timestamp,
    )


def test_artifact_team_scope_excludes_owner_private_views(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    with registry._transaction() as db:
        _seed_indexed_view(
            registry,
            db,
            ordinal=1,
            title="Project visible",
            visibility="project",
        )
        _seed_indexed_view(
            registry,
            db,
            ordinal=2,
            title="Owner private secret",
            visibility="private",
        )

    result = registry.search_resources(
        _principal(),
        scope="team",
        limit=20,
    )

    assert [item["title"] for item in result["resources"]] == [
        "Project visible"
    ]


def test_artifact_steward_is_async_durable_and_updates_exact_view_projection(
    tmp_path: Path,
    monkeypatch,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = _principal(maintainer=True)
    payload = _publish_payload(
        title="Original manifest title",
        local_revision=1,
        artifact_view_revision=1,
    )

    receipt = _submit(registry, "publish-with-steward", payload, actor)
    assert receipt["terminal_status"] == "completed"
    _ack_publish_grant(registry, actor)
    with registry._connect() as db:
        job = db.execute("SELECT * FROM artifact_steward_jobs").fetchone()
        assert job is not None
        assert job["state"] == "pending"
        view = db.execute("SELECT * FROM canonical_artifact_views").fetchone()
        assert view is not None
        original_manifest = json.loads(view["manifest_json"])

    def steward(task, llm_payload):
        assert task == "classify_resource"
        assert llm_payload["engineering_boundaries"][
            "identity_and_acl_are_immutable"
        ] is True
        assert "locator" not in json.dumps(llm_payload, ensure_ascii=False)
        return {
            "schema_version": "central_steward.v2",
            "summary": "GOVERNED_NEEDLE reusable release workflow",
            "tags": ["GOVERNED_TAG_NEEDLE"],
            "intents": ["GOVERNED_INTENT_NEEDLE"],
            "examples": ["GOVERNED_EXAMPLE_NEEDLE"],
            "view_route": "capabilities",
            "reason": "Reusable across projects.",
            "recommend_reason": "GOVERNED_RECOMMEND_NEEDLE",
            "applicability": ["GOVERNED_APPLICABILITY_NEEDLE"],
            "anti_applicability": ["GOVERNED_ANTI_APPLICABILITY_NEEDLE"],
            "risk_flags": ["sensitive_content_detected"],
            "confidence": 0.9,
            "maintenance_actions": [],
            "duplicate_hint": {},
        }

    monkeypatch.setattr(
        "shared_context.central.artifact_registry.central_steward_json",
        steward,
    )
    claimed = registry.claim_steward_jobs("steward-worker")
    assert len(claimed) == 1
    result = registry.process_steward_job(
        claimed[0]["job_id"],
        "steward-worker",
    )

    assert result["state"] == "completed"
    projection = registry.get_steward_projection(
        str(view["canonical_view_id"])
    )
    assert projection is not None
    assert projection["directory_class"] == "capabilities"
    assert projection["summary"].startswith("GOVERNED_NEEDLE")
    visible = registry.get_visible_resource(
        str(view["canonical_resource_id"]),
        actor,
    )
    assert visible is not None
    assert visible["content_index"]["tags"] == ["GOVERNED_TAG_NEEDLE"]
    assert visible["source"]["metadata"]["central_directory_class"] == "capabilities"
    blocked = registry.select_current_read_binding(
        str(view["canonical_view_id"]),
        actor,
        "full_text",
        expected_full_content_digest=DIGEST,
        expected_record_revision=1,
        expected_canonical_view_revision=1,
    )
    assert blocked.allowed is False
    assert blocked.reason.startswith(
        "artifact_read_blocked_by_central_risk"
    )
    governed_queries = (
        "GOVERNED_NEEDLE",
        "GOVERNED_TAG_NEEDLE",
        "GOVERNED_INTENT_NEEDLE",
        "GOVERNED_EXAMPLE_NEEDLE",
        "capabilities",
        "GOVERNED_RECOMMEND_NEEDLE",
        "GOVERNED_APPLICABILITY_NEEDLE",
        "GOVERNED_ANTI_APPLICABILITY_NEEDLE",
        "sensitive_content_detected",
    )
    for governed_query in governed_queries:
        searched = registry.search_resources(actor, query=governed_query)
        assert [item["resource_id"] for item in searched["resources"]] == [
            str(view["canonical_view_id"])
        ], governed_query
    source_recall = registry.search_resources(
        actor,
        query="Original manifest title",
    )
    assert [
        item["resource_id"] for item in source_recall["resources"]
    ] == [str(view["canonical_view_id"])]
    selector = searched["resources"][0]["exact_selector"]
    assert selector == {
        "selector_version": "exact_resource_selector.v1",
        "plane": "artifact",
        "resource_id": str(view["canonical_view_id"]),
        "canonical_resource_id": str(view["canonical_resource_id"]),
        "canonical_view_id": str(view["canonical_view_id"]),
        "canonical_record_revision": 1,
        "canonical_view_revision": 1,
        "content_digest": DIGEST,
        "scope_ref": WORKSPACE_SCOPE,
    }
    with registry._connect() as db:
        durable_manifest = json.loads(
            db.execute(
                "SELECT manifest_json FROM canonical_artifact_views"
            ).fetchone()["manifest_json"]
        )
        assert durable_manifest == original_manifest
        assert db.execute(
            "SELECT COUNT(*) FROM artifact_steward_actions"
        ).fetchone()[0] == 2


def test_control_plane_runs_independent_artifact_steward_llms_concurrently(
    tmp_path: Path,
    monkeypatch,
) -> None:
    control = CentralGovernanceControlPlane(tmp_path / "central")
    actor = _principal(maintainer=True)
    for ordinal in range(4):
        payload = _publish_payload(
            title=f"Concurrent artifact {ordinal}",
            local_revision=1,
            artifact_view_revision=1,
        )
        local_id = f"local-artifact-{ordinal}"
        payload.update(
            {
                "local_artifact_id": local_id,
                "local_binding_id": f"local-binding-{ordinal}",
                "canonical_key": f"concurrent-artifact-{ordinal}",
                "artifact_view_id": artifact_route_view_id(
                    local_id,
                    "project_context_assets",
                    WORKSPACE_SCOPE,
                ),
            }
        )
        receipt = _submit(
            control.artifact_registry,
            f"publish-concurrent-{ordinal}",
            payload,
            actor,
        )
        assert receipt["terminal_status"] == "completed"

    state = {"active": 0, "maximum": 0}
    state_lock = threading.Lock()

    def steward(_task, _payload):
        with state_lock:
            state["active"] += 1
            state["maximum"] = max(
                state["maximum"],
                state["active"],
            )
        time.sleep(0.08)
        with state_lock:
            state["active"] -= 1
        return {
            "schema_version": "central_steward.v2",
            "summary": "Concurrent governed summary",
            "tags": ["concurrent"],
            "intents": ["parallel governance"],
            "examples": [],
            "view_route": "capabilities",
            "reason": "Independent resource.",
            "recommend_reason": "Concurrent classification.",
            "applicability": ["independent resources"],
            "anti_applicability": [],
            "risk_flags": [],
            "confidence": 0.95,
            "maintenance_actions": [],
            "duplicate_hint": {},
        }

    monkeypatch.setattr(
        "shared_context.central.artifact_registry.central_steward_json",
        steward,
    )
    result = control.process_llm_once(
        limit_per_route=4,
        max_concurrency=4,
    )

    assert result["artifact_steward"] == {
        "claimed": 4,
        "completed": 4,
        "retryable": 0,
        "superseded": 0,
    }
    assert state["maximum"] >= 2


def test_generic_and_artifact_steward_share_one_parallel_pool(
    tmp_path: Path,
    monkeypatch,
) -> None:
    control = CentralGovernanceControlPlane(tmp_path / "central")
    actor = _principal(maintainer=True)
    payload = _publish_payload(
        title="Cross-plane concurrency",
        local_revision=1,
        artifact_view_revision=1,
    )
    receipt = _submit(
        control.artifact_registry,
        "publish-cross-plane-concurrency",
        payload,
        actor,
    )
    assert receipt["terminal_status"] == "completed"

    generic_started = threading.Event()
    artifact_started = threading.Event()

    class GenericBroker:
        def process_internal_maintenance_jobs(self, limit: int):
            assert limit > 0
            generic_started.set()
            assert artifact_started.wait(2)
            return {
                "status": "ok",
                "processed": [{"job_id": "generic-job"}],
                "remaining_retryable": 0,
            }

    def steward(_task, _payload):
        artifact_started.set()
        assert generic_started.wait(2)
        return {
            "schema_version": "central_steward.v2",
            "summary": "Cross-plane governed summary",
            "tags": ["parallel"],
            "intents": ["cross plane governance"],
            "examples": [],
            "view_route": "capabilities",
            "reason": "Independent planes can run together.",
            "recommend_reason": "Bounded cross-plane concurrency.",
            "applicability": ["central governance"],
            "anti_applicability": [],
            "risk_flags": [],
            "confidence": 0.95,
            "maintenance_actions": [],
            "duplicate_hint": {},
        }

    control.broker = GenericBroker()  # type: ignore[assignment]
    monkeypatch.setattr(
        "shared_context.central.artifact_registry.central_steward_json",
        steward,
    )

    result = control.process_llm_once(
        limit_per_route=2,
        max_concurrency=2,
    )

    assert result["generic"]["processed"] == [
        {"job_id": "generic-job"}
    ]
    assert result["artifact_steward"] == {
        "claimed": 1,
        "completed": 1,
        "retryable": 0,
        "superseded": 0,
    }


def test_search_recall_is_bounded_and_reports_truncation(
    tmp_path: Path,
    monkeypatch,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    total = ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET + 37
    with registry._transaction() as db:
        for ordinal in range(total):
            _seed_indexed_view(
                registry,
                db,
                ordinal=ordinal,
                title=f"boundedneedle artifact {ordinal}",
            )

    checked_view_ids: list[str] = []
    original_view_visible = registry._view_visible

    def counted_view_visible(db, view, principal):
        checked_view_ids.append(str(view["canonical_view_id"]))
        return original_view_visible(db, view, principal)

    monkeypatch.setattr(registry, "_view_visible", counted_view_visible)
    result = registry.search_resources(
        _principal(),
        query="boundedneedle",
        limit=100,
    )

    assert result["candidate_scan_budget"] == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
    assert result["candidate_scanned"] == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
    assert result["candidate_pool_size"] == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
    assert result["truncated"] is True
    assert result["index_kind"] == ARTIFACT_SEARCH_INDEX_KIND
    assert len(checked_view_ids) == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
    assert len(set(checked_view_ids)) == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
    assert len(result["resources"]) == 100

    checked_view_ids.clear()
    empty_query = registry.search_resources(_principal(), query="", limit=100)
    assert empty_query["candidate_scanned"] == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET
    assert empty_query["truncated"] is True
    assert len(checked_view_ids) == ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET


def test_web_designs_keep_a_separate_slot_before_recall_and_ranking(tmp_path, monkeypatch):
    registry = CentralArtifactRegistry(tmp_path / "central")
    monkeypatch.setattr("shared_context.central.artifact_registry.ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET", 8)
    with registry._transaction() as db:
        for ordinal in range(12):
            _seed_indexed_view(registry, db, ordinal=ordinal, title=f"needle {ordinal:02d}")
        db.execute("UPDATE canonical_artifact_views SET route_scope='design_thinking' WHERE canonical_view_id='cview_0011'")
        db.execute("UPDATE artifact_read_grants SET route_scope='design_thinking' WHERE canonical_view_id='cview_0011'")
    for query in ("", "needle"):
        result = registry.search_resources(
            _principal(), scope="project", query=query, limit=2,
            required_governed_scope_refs=(WORKSPACE_SCOPE,), separate_designs=True,
        )
        assert result["candidate_scanned"] <= 8
        assert result["section_limits"] == {"documents": True, "designs": False}
        assert len(result["resources"]) == 3
        assert result["resources"][-1]["resource_id"] == "cview_0011"
        denied = registry.search_resources(
            _principal(), scope="project", query=query, limit=2,
            required_governed_scope_refs=("unrelated",), separate_designs=True,
        )
        assert not denied["resources"]


def test_search_index_never_bypasses_exact_visibility(tmp_path: Path) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    with registry._transaction() as db:
        _seed_indexed_view(
            registry,
            db,
            ordinal=1,
            title="sharedneedle allowed material",
        )
        _seed_indexed_view(
            registry,
            db,
            ordinal=2,
            title="sharedneedle TOP SECRET MATERIAL",
            owner_user_id="other-user",
            visibility="private",
        )

    result = registry.search_resources(
        _principal("requester", "endpoint-requester"),
        query="sharedneedle",
    )
    serialized = json.dumps(result, ensure_ascii=False)

    assert result["candidate_scanned"] == 1
    assert result["candidate_pool_size"] == 1
    assert [item["title"] for item in result["resources"]] == [
        "sharedneedle allowed material"
    ]
    assert "TOP SECRET MATERIAL" not in serialized


def test_search_index_supports_cjk_substrings_and_bounds_query_terms(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    with registry._transaction() as db:
        _seed_indexed_view(
            registry,
            db,
            ordinal=1,
            title="当前方案设计说明",
        )
        _seed_indexed_view(
            registry,
            db,
            ordinal=2,
            title="当前项目 Agent 规则与开发约束",
        )

    result = registry.search_resources(_principal(), query="方案")
    assert [item["title"] for item in result["resources"]] == [
        "当前方案设计说明"
    ]
    sentence_result = registry.search_resources(
        _principal(),
        query="这个项目开发时要遵守什么规则",
    )
    assert [item["title"] for item in sentence_result["resources"]] == [
        "当前项目 Agent 规则与开发约束"
    ]
    with pytest.raises(
        CentralArtifactConflict,
        match="artifact_search_query_term_limit_exceeded",
    ):
        registry.search_resources(
            _principal(),
            query=" ".join(f"term{index}" for index in range(25)),
        )


def test_long_description_cannot_crowd_title_out_of_bounded_postings(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    with registry._transaction() as db:
        _seed_indexed_view(
            registry,
            db,
            ordinal=1,
            title="priority-title-needle",
            description=" ".join(
                f"descriptionnoise{index}" for index in range(1200)
            ),
        )

    result = registry.search_resources(
        _principal(),
        query="priority-title-needle",
    )
    assert [item["title"] for item in result["resources"]] == [
        "priority-title-needle"
    ]
    with registry._connect() as db:
        searchable_length = db.execute(
            "SELECT LENGTH(searchable_text) FROM artifact_search_documents "
            "WHERE canonical_view_id='cview_0001'"
        ).fetchone()[0]
    assert searchable_length <= 16_384


def test_artifact_terms_are_stored_once_across_permission_partitions(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    with registry._transaction() as db:
        _seed_indexed_view(
            registry,
            db,
            ordinal=1,
            title="Current workflow architecture",
        )
        view = db.execute(
            "SELECT * FROM canonical_artifact_views "
            "WHERE canonical_view_id='cview_0001'"
        ).fetchone()
        assert view is not None
        registry._replace_artifact_search_partitions(
            db,
            canonical_view_id="cview_0001",
            partition_keys=["owner:owner", "scope:workspace-a"],
        )
        partition_count = db.execute(
            "SELECT COUNT(*) FROM artifact_search_partitions "
            "WHERE canonical_view_id='cview_0001'"
        ).fetchone()[0]
        posting_count = db.execute(
            "SELECT COUNT(*) FROM artifact_search_postings "
            "WHERE canonical_view_id='cview_0001'"
        ).fetchone()[0]
        distinct_token_count = db.execute(
            "SELECT COUNT(DISTINCT token) FROM artifact_search_postings "
            "WHERE canonical_view_id='cview_0001'"
        ).fetchone()[0]

    assert partition_count == 2
    assert posting_count == distinct_token_count
    assert posting_count <= 96


def test_search_postings_replace_on_view_update_and_disappear_on_revoke(
    tmp_path: Path,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = _principal(maintainer=True)
    created = _submit(
        registry,
        "publish-obsolete",
        _publish_payload(
            title="obsoletekeyword guide",
            local_revision=1,
            artifact_view_revision=1,
        ),
        actor,
    )
    _ack_publish_grant(registry, actor)
    assert registry.search_resources(actor, query="obsoletekeyword")[
        "resources"
    ]

    updated = _submit(
        registry,
        "publish-fresh",
        _publish_payload(
            title="freshkeyword guide",
            local_revision=2,
            artifact_view_revision=2,
            canonical_resource_id=created["canonical_resource_id"],
            base_record_revision=created["accepted_canonical_record_revision"],
            base_digest=created["accepted_full_content_digest"],
        ),
        actor,
    )
    _ack_publish_grant(
        registry,
        actor,
        canonical_view_id=updated["canonical_view_id"],
    )
    assert registry.search_resources(actor, query="obsoletekeyword")[
        "resources"
    ] == []
    assert [
        item["title"]
        for item in registry.search_resources(actor, query="freshkeyword")[
            "resources"
        ]
    ] == ["freshkeyword guide"]
    with registry._connect() as db:
        indexed_tokens = {
            str(row["token"])
            for row in db.execute(
                """SELECT token FROM artifact_search_postings
                   WHERE canonical_view_id=?""",
                (updated["canonical_view_id"],),
            ).fetchall()
        }
    assert "obsoletekeyword" not in indexed_tokens
    assert "freshkeyword" in indexed_tokens

    unregister = {
        "operation": "unregister_binding",
        "local_artifact_id": "local-artifact",
        "local_binding_id": "local-binding",
        "local_record_revision": 3,
        "full_content_digest": DIGEST,
        "canonical_resource_id": updated["canonical_resource_id"],
        "base_canonical_record_revision": updated[
            "accepted_canonical_record_revision"
        ],
        "base_canonical_content_digest": updated[
            "accepted_full_content_digest"
        ],
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
    }
    _submit(registry, "unregister", unregister, actor)
    revoke = {
        "operation": "revoke_canonical",
        "local_artifact_id": "local-artifact",
        "local_binding_id": "local-binding",
        "local_record_revision": 3,
        "full_content_digest": DIGEST,
        "canonical_resource_id": updated["canonical_resource_id"],
        "base_canonical_record_revision": updated[
            "accepted_canonical_record_revision"
        ],
        "base_canonical_content_digest": updated[
            "accepted_full_content_digest"
        ],
        "principal_user_id": actor.user_id,
        "principal_endpoint_id": actor.endpoint_id,
        "scope_ref": WORKSPACE_SCOPE,
    }
    revoked = _submit(registry, "revoke", revoke, actor)

    assert revoked["terminal_status"] == "completed"
    assert registry.search_resources(actor, query="freshkeyword")[
        "resources"
    ] == []
    with registry._connect() as db:
        document_count = db.execute(
            """SELECT COUNT(*) FROM artifact_search_documents
               WHERE canonical_resource_id=?""",
            (updated["canonical_resource_id"],),
        ).fetchone()[0]
        posting_count = db.execute(
            """SELECT COUNT(*) FROM artifact_search_postings
               WHERE canonical_view_id=?""",
            (updated["canonical_view_id"],),
        ).fetchone()[0]
    assert document_count == 0
    assert posting_count == 0


def test_search_index_and_authoritative_view_roll_back_together(
    tmp_path: Path,
    monkeypatch,
) -> None:
    registry = CentralArtifactRegistry(tmp_path / "central")
    actor = _principal()
    payload = _publish_payload(
        title="rollbackkeyword guide",
        local_revision=1,
        artifact_view_revision=1,
    )
    registry.submit_command(
        "publish-that-rolls-back",
        command_payload_hash(payload),
        "publish_manifest",
        payload,
        actor,
    )

    def fail_after_index_write(*_args, **_kwargs):
        raise RuntimeError("injected-after-index-write")

    monkeypatch.setattr(registry, "_append_change", fail_after_index_write)
    with pytest.raises(RuntimeError, match="injected-after-index-write"):
        registry.process_submitted_command("publish-that-rolls-back", actor)

    with registry._connect() as db:
        authoritative_views = db.execute(
            "SELECT COUNT(*) FROM canonical_artifact_views"
        ).fetchone()[0]
        search_documents = db.execute(
            "SELECT COUNT(*) FROM artifact_search_documents"
        ).fetchone()[0]
        search_postings = db.execute(
            "SELECT COUNT(*) FROM artifact_search_postings"
        ).fetchone()[0]
    assert authoritative_views == 0
    assert search_documents == 0
    assert search_postings == 0
