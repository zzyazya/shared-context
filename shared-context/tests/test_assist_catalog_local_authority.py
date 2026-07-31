from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import sqlite3
from types import SimpleNamespace
from typing import Any

import pytest

from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.adapters.catalog_composer_local_authority import (
    COMPOSER_SOURCE_AUTHORITY_SCHEMA,
    ComposerSourceAuthorityConflict,
    ComposerSourceAuthorityError,
    SQLiteComposerSourceAuthority,
    SealedSourceAttribution,
)
from shared_context.plugin.assist_runtime.adapters.catalog_composer_sources import (
    SEALED_AUTHORITY_READ_SCHEMA,
    SealedAuthoritySourceReader,
    SidecarPrincipalContext,
)
from shared_context.plugin.assist_runtime.composer import (
    AllowedRange,
    AuthorizedSourceHandle,
    ResolveContext,
    SourceResolutionError,
    content_digest,
)
from shared_context.plugin.assist_runtime.composer.contracts import canonical_json


NOW = "2026-07-29T10:00:00+00:00"
CURRENT_EPOCH = 1_785_319_200
WORKSPACE_ID = "workspace_authority"
PROJECT_ID = "project_authority"
ORIGIN_WINDOW = sha256_text("window-authority")
PROJECTION_DIGEST = sha256_text("projection-authority")


class _State:
    def __init__(self, root: Path) -> None:
        self.identity = SimpleNamespace(
            user_id="user_authority",
            team_id="team_authority",
            local_device_id="endpoint_authority",
        )
        self.workspace = SimpleNamespace(
            workspace_id=WORKSPACE_ID,
            root_path=str(root),
            enabled=True,
        )

    def get_identity(self) -> Any:
        return self.identity

    def find_workspace(self, workspace_id: str | None = None, **_: Any) -> Any:
        return self.workspace if workspace_id == WORKSPACE_ID else None


class _Sidecar:
    def __init__(self, root: Path) -> None:
        self.state = _State(root)


def _principal(sidecar: _Sidecar) -> str:
    return SidecarPrincipalContext.load(sidecar).fingerprint


def _attribution(
    *,
    route_scope: str = "current_turn",
    authority_class: str = "maintainer_explicit",
) -> SealedSourceAttribution:
    return SealedSourceAttribution(
        actor_attribution_basis="authenticated_user_message",
        actor_user_id="user_authority",
        authority_class=authority_class,
        route_scope=route_scope,
        observed_at=NOW,
    )


def _authority(
    tmp_path: Path,
    epoch: list[int] | None = None,
    *,
    max_content_bytes: int = 1_048_576,
) -> SQLiteComposerSourceAuthority:
    current = epoch if epoch is not None else [CURRENT_EPOCH]
    return SQLiteComposerSourceAuthority(
        tmp_path / "composer-source-authority.sqlite3",
        clock=lambda: NOW,
        epoch_clock=lambda: current[0],
        max_content_bytes=max_content_bytes,
    )


def _issue_current(
    authority: SQLiteComposerSourceAuthority,
    principal: str,
    *,
    request_id: str = "issue_current_authority",
    content: Any = None,
    attribution: SealedSourceAttribution | None = None,
    expires_at_epoch: int = CURRENT_EPOCH + 300,
) -> AuthorizedSourceHandle:
    bounded = (
        {"work_facts": [{"title": "Authorized feature"}]}
        if content is None
        else content
    )
    return authority.issue_current_turn_anchor(
        request_id=request_id,
        content=bounded,
        principal_fingerprint=principal,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        request_ref="host-request-authority",
        anchor_ref="host-anchor-authority",
        host_event_nonce="host-nonce-authority",
        turn_generation=4,
        authorization_basis="host_attested_user_input",
        attribution=attribution or _attribution(),
        expires_at_epoch=expires_at_epoch,
    )


def _context(principal: str, *, workspace_id: str = WORKSPACE_ID) -> ResolveContext:
    return ResolveContext(
        principal,
        workspace_id,
        PROJECT_ID,
        "compose_request_authority",
    )


def _issue_external(
    authority: SQLiteComposerSourceAuthority,
    principal: str,
    *,
    expires_at_epoch: int = CURRENT_EPOCH + 300,
) -> AuthorizedSourceHandle:
    selector = {"resource_id": "central-resource-authority", "revision": 3}
    fence = {
        "selector_schema": "exact_resource_selector.v1",
        "exact_selector": selector,
        "exact_selector_digest": sha256_text(canonical_json(selector)),
        "route_scope": "design_thinking",
        "governed_scope_ref": "scope-project-authority",
        "acl_version": 2,
        "lifecycle_epoch": 3,
        "grant_id": "grant-central-authority",
        "grant_revision": 4,
        "resource_id": "central-resource-authority",
        "resource_revision": 3,
    }
    return authority.issue_external_handle(
        handle_kind="central_exact_resource",
        principal_fingerprint=principal,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        authorization_basis="central_exact_read_grant",
        actor_attribution_basis="formal_resource_author",
        version_fence=fence,
        source_digest=sha256_text("central-authority-content"),
        allowed_ranges=(AllowedRange("full", "full", 0, 0),),
        expires_at_epoch=expires_at_epoch,
    )


def test_current_turn_issue_is_sealed_wal_authority_callback(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path)
    content = {"work_facts": [{"title": "Authorized feature"}]}
    handle = _issue_current(authority, principal, content=content)

    assert handle.handle_kind == "current_turn_anchor"
    assert handle.authorization_basis == "host_attested_user_input"
    assert handle.content_digest == content_digest(content)
    assert handle.allowed_ranges[0].range_kind == "full"
    assert "Authorized feature" not in str(handle.to_dict())

    result = SealedAuthoritySourceReader(
        sidecar, authority.resolve_current_turn_anchor
    )(handle, _context(principal))
    assert result.content == content
    assert result.source_content_digest == handle.content_digest
    assert result.actual_version_fence == handle.version_fence
    assert result.authority_class == "maintainer_explicit"

    with sqlite3.connect(authority.database_path) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert db.execute(
            "SELECT value FROM schema_meta WHERE key='schema_version'"
        ).fetchone()[0] == COMPOSER_SOURCE_AUTHORITY_SCHEMA
        assert db.execute("SELECT COUNT(*) FROM sealed_sources").fetchone()[0] == 1


def test_issue_request_is_concurrently_idempotent_and_conflict_closed(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path)

    with ThreadPoolExecutor(max_workers=8) as pool:
        handles = list(
            pool.map(
                lambda _: _issue_current(authority, principal),
                range(16),
            )
        )
    assert len({handle.handle_id for handle in handles}) == 1
    assert all(handle.to_dict() == handles[0].to_dict() for handle in handles)
    with sqlite3.connect(authority.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM sealed_sources").fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM authority_issue_receipts"
        ).fetchone()[0] == 1

    with pytest.raises(
        ComposerSourceAuthorityConflict,
        match="request_payload_conflict",
    ):
        _issue_current(
            authority,
            principal,
            content={"work_facts": [{"title": "Conflicting payload"}]},
        )
    with pytest.raises(
        ComposerSourceAuthorityConflict,
        match="request_payload_conflict",
    ):
        _issue_current(
            authority,
            principal,
            attribution=_attribution(authority_class="supporting_only"),
        )


def test_expired_request_replay_requires_a_new_request_id(
    tmp_path: Path,
) -> None:
    epoch = [CURRENT_EPOCH]
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path, epoch)
    handle = _issue_current(authority, principal)

    epoch[0] = CURRENT_EPOCH + 301
    with pytest.raises(
        ComposerSourceAuthorityError,
        match="request_replay_stale_new_request_required",
    ):
        _issue_current(authority, principal)
    with pytest.raises(SourceResolutionError, match="expired") as error:
        authority.resolve_current_turn_anchor(handle, _context(principal))
    assert error.value.category == "stale"


@pytest.mark.parametrize(
    ("mutation", "reason", "category"),
    [
        (
            lambda value: value.update(
                {"content_digest": sha256_text("tampered-content")}
            ),
            "digest_mismatch",
            "digest_mismatch",
        ),
        (
            lambda value: value["version_fence"].update(
                {"host_event_nonce": "other-nonce"}
            ),
            "fence_mismatch",
            "stale",
        ),
        (
            lambda value: value.update(
                {
                    "allowed_ranges": [
                        {
                            "range_kind": "anchor",
                            "range_ref": "host-anchor-authority",
                            "start": 1,
                            "end": 2,
                        }
                    ]
                }
            ),
            "range_mismatch",
            "permission_denied",
        ),
    ],
)
def test_resolve_revalidates_digest_fence_and_range(
    tmp_path: Path,
    mutation: Any,
    reason: str,
    category: str,
) -> None:
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path)
    handle = _issue_current(authority, principal)
    value = handle.to_dict()
    mutation(value)
    tampered = AuthorizedSourceHandle.from_dict(value)

    with pytest.raises(SourceResolutionError, match=reason) as error:
        authority.resolve_current_turn_anchor(tampered, _context(principal))
    assert error.value.category == category


def test_resolve_revalidates_principal_workspace_and_project(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path)
    handle = _issue_current(authority, principal)

    other_principal = sha256_text("other-principal")
    with pytest.raises(SourceResolutionError, match="principal_mismatch"):
        authority.resolve_current_turn_anchor(
            handle, _context(other_principal)
        )
    with pytest.raises(SourceResolutionError, match="workspace_mismatch"):
        authority.resolve_current_turn_anchor(
            handle, _context(principal, workspace_id="workspace_other")
        )
    other_project = ResolveContext(
        principal,
        WORKSPACE_ID,
        "project_other",
        "compose_project_other",
    )
    with pytest.raises(SourceResolutionError, match="project_mismatch"):
        authority.resolve_current_turn_anchor(handle, other_project)


def test_conversation_slice_uses_exact_projection_fence_and_cursor_range(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path)
    fence = {
        "source_ref_id": "conversation-source-authority",
        "source_generation": 3,
        "cursor_from": 12,
        "cursor_to": 18,
        "origin_window_id_hash": ORIGIN_WINDOW,
        "projection_digest": PROJECTION_DIGEST,
    }
    content = {
        "source_ref_id": fence["source_ref_id"],
        "source_generation": fence["source_generation"],
        "projection_digest": PROJECTION_DIGEST,
        "text": "User-authored exact projection.",
        "coverage": {"workspace_id": WORKSPACE_ID},
    }
    handle = authority.issue_conversation_slice(
        request_id="issue_conversation_authority",
        content=content,
        principal_fingerprint=principal,
        workspace_id=WORKSPACE_ID,
        project_id=PROJECT_ID,
        version_fence=fence,
        attribution=_attribution(route_scope="conversation_runtime"),
        expires_at_epoch=CURRENT_EPOCH + 900,
    )

    assert handle.handle_kind == "conversation_slice"
    assert handle.authorization_basis == "conversation_projection_grant"
    assert handle.allowed_ranges[0].to_dict() == {
        "range_kind": "cursor",
        "range_ref": PROJECTION_DIGEST,
        "start": 12,
        "end": 18,
    }
    envelope = authority.resolve_conversation_slice(
        handle, _context(principal)
    )
    assert envelope["read_schema"] == SEALED_AUTHORITY_READ_SCHEMA
    assert envelope["content"] == content
    assert envelope["actual_version_fence"] == fence
    assert "locator" not in envelope
    assert "path" not in envelope


def test_issue_rejects_projection_mismatch_locator_and_unbounded_content(
    tmp_path: Path,
) -> None:
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path, max_content_bytes=128)
    fence = {
        "source_ref_id": "conversation-source-authority",
        "source_generation": 3,
        "cursor_from": 12,
        "cursor_to": 18,
        "origin_window_id_hash": ORIGIN_WINDOW,
        "projection_digest": PROJECTION_DIGEST,
    }
    common = {
        "principal_fingerprint": principal,
        "workspace_id": WORKSPACE_ID,
        "project_id": PROJECT_ID,
        "version_fence": fence,
        "attribution": _attribution(route_scope="conversation_runtime"),
        "expires_at_epoch": CURRENT_EPOCH + 900,
    }
    with pytest.raises(
        ComposerSourceAuthorityError, match="projection_fence_mismatch"
    ):
        authority.issue_conversation_slice(
            request_id="conversation_projection_mismatch",
            content={"projection_digest": sha256_text("other")},
            **common,
        )
    with pytest.raises(ComposerSourceAuthorityError, match="locator_forbidden"):
        authority.issue_conversation_slice(
            request_id="conversation_locator_forbidden",
            content={"nested": {"raw_path": "D:\\private\\chat.json"}},
            **common,
        )
    with pytest.raises(ComposerSourceAuthorityError, match="content_too_large"):
        authority.issue_conversation_slice(
            request_id="conversation_content_too_large",
            content={"text": "x" * 512},
            **common,
        )
    unsafe_fence = {**fence, "source_ref_id": "D:\\private\\chat.json"}
    with pytest.raises(ComposerSourceAuthorityError, match="opaque_required"):
        authority.issue_conversation_slice(
            request_id="conversation_source_ref_path",
            content={"text": "bounded"},
            **{**common, "version_fence": unsafe_fence},
        )


def test_schema_is_clean_cutover_only(tmp_path: Path) -> None:
    database_path = tmp_path / "legacy-authority.sqlite3"
    with sqlite3.connect(database_path) as db:
        db.execute("CREATE TABLE legacy_sources(id TEXT PRIMARY KEY)")
        db.commit()

    with pytest.raises(RuntimeError, match="schema_reset_required"):
        SQLiteComposerSourceAuthority(database_path)


def test_external_handle_is_semantically_idempotent_and_tamper_closed(
    tmp_path: Path,
) -> None:
    epoch = [CURRENT_EPOCH]
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path, epoch)
    first = _issue_external(authority, principal)
    second = _issue_external(
        authority,
        principal,
        expires_at_epoch=CURRENT_EPOCH + 600,
    )
    assert second.to_dict() == first.to_dict()
    with sqlite3.connect(authority.database_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM external_handle_seals"
        ).fetchone()[0] == 1

    mutations = []
    changed_id = first.to_dict()
    changed_id["handle_id"] = "source_handle_forged"
    mutations.append(changed_id)
    changed_range = first.to_dict()
    changed_range["allowed_ranges"] = [
        {
            "range_kind": "line_range",
            "range_ref": "lines:1-2",
            "start": 1,
            "end": 2,
        }
    ]
    mutations.append(changed_range)
    changed_attribution = first.to_dict()
    changed_attribution["actor_attribution_basis"] = (
        "unattributed_supporting"
    )
    mutations.append(changed_attribution)
    for value in mutations:
        forged = AuthorizedSourceHandle.from_dict(value)
        with pytest.raises(SourceResolutionError) as error:
            authority.verify_central_exact_resource(
                forged, _context(principal)
            )
        assert error.value.category == "invalid_handle"

    epoch[0] = CURRENT_EPOCH + 601
    with pytest.raises(SourceResolutionError, match="expired") as expired:
        authority.verify_central_exact_resource(first, _context(principal))
    assert expired.value.category == "stale"


def test_semantic_source_dedup_and_bounded_prune_delete_receipts_first(
    tmp_path: Path,
) -> None:
    epoch = [CURRENT_EPOCH]
    sidecar = _Sidecar(tmp_path)
    principal = _principal(sidecar)
    authority = _authority(tmp_path, epoch)
    first = _issue_current(
        authority, principal, request_id="semantic_source_first"
    )
    second = _issue_current(
        authority, principal, request_id="semantic_source_second"
    )
    assert second.to_dict() == first.to_dict()
    external = _issue_external(authority, principal)
    assert external.handle_id != first.handle_id
    with sqlite3.connect(authority.database_path) as db:
        assert db.execute("SELECT COUNT(*) FROM sealed_sources").fetchone()[0] == 1
        assert db.execute(
            "SELECT COUNT(*) FROM authority_issue_receipts"
        ).fetchone()[0] == 2

    epoch[0] = CURRENT_EPOCH + 1_000
    first_batch = authority.prune_expired(limit=1)
    assert first_batch == {
        "collection_receipts_deleted": 0,
        "source_receipts_deleted": 2,
        "sealed_sources_deleted": 1,
        "external_seals_deleted": 0,
    }
    with sqlite3.connect(authority.database_path) as db:
        assert db.execute(
            "SELECT COUNT(*) FROM authority_issue_receipts"
        ).fetchone()[0] == 0
        assert db.execute("SELECT COUNT(*) FROM sealed_sources").fetchone()[0] == 0
        assert db.execute(
            "SELECT COUNT(*) FROM external_handle_seals"
        ).fetchone()[0] == 1
    second_batch = authority.prune_expired(limit=1)
    assert second_batch["external_seals_deleted"] == 1
