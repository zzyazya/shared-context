from __future__ import annotations

import json
from pathlib import Path

import pytest

from shared_context.central.artifact_registry import (
    ARTIFACT_SEARCH_CANDIDATE_SCAN_BUDGET,
    ARTIFACT_SEARCH_INDEX_KIND,
    AuthenticatedArtifactPrincipal,
    CentralArtifactConflict,
    CentralArtifactRegistry,
    command_payload_hash,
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
    registry._upsert_artifact_search_document(
        db,
        canonical_view_id=canonical_view_id,
        canonical_resource_id=canonical_resource_id,
        partition_keys=[
            (
                f"scope:{governed_scope_ref}"
                if visibility == "project"
                else f"owner:{owner_user_id}"
            )
        ],
        view_revision=1,
        manifest=manifest,
        updated_at=timestamp,
    )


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

    result = registry.search_resources(_principal(), query="方案")
    assert [item["title"] for item in result["resources"]] == [
        "当前方案设计说明"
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
