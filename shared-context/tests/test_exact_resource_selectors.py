from __future__ import annotations

from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.selectors import (
    exact_resource_selector,
    exact_selector_matches_manifest,
    validate_exact_resource_selector,
)
from shared_context.contracts.utils import sha256_text
from shared_context.contracts.utils import to_plain
from shared_context.central.http_server import exact_selected_resource_payload
from shared_context.central.broker import TeamBroker
from shared_context.plugin.sidecar import LocalSidecar


def manifest(*, resource_id: str, metadata: dict, digest: str) -> ResourceManifest:
    return ResourceManifest(
        resource_id=resource_id,
        resource_type="context",
        title="Context",
        owner_user_id="gz1270",
        space="personal",
        visibility="private",
        source=ResourceSource(
            source_type="test",
            last_known_hash=digest,
            metadata=metadata,
        ),
        content_strategy=ContentStrategy(mode="reference_only"),
        access=AccessPolicy(
            discover=["user:gz1270"],
            read=["user:gz1270"],
        ),
        content_index=ContentIndex(summary="summary"),
    )


def test_artifact_selector_pins_view_record_revision_and_digest() -> None:
    digest = sha256_text("artifact")
    resource = manifest(
        resource_id="cview_123",
        digest=digest,
        metadata={
            "identity_kind": "canonical_artifact",
            "canonical_resource_id": "cart_123",
            "canonical_view_id": "cview_123",
            "canonical_record_revision": 3,
            "canonical_view_revision": 4,
            "full_content_digest": digest,
            "governed_scope_ref": "scope_project",
        },
    )

    selector = exact_resource_selector(resource)
    assert selector["plane"] == "artifact"
    assert selector["canonical_record_revision"] == 3
    assert selector["canonical_view_revision"] == 4
    assert exact_selector_matches_manifest(selector, resource)

    advanced = manifest(
        resource_id="cview_123",
        digest=sha256_text("artifact-v2"),
        metadata={
            **resource.source.metadata,
            "canonical_record_revision": 4,
            "full_content_digest": sha256_text("artifact-v2"),
        },
    )
    assert not exact_selector_matches_manifest(selector, advanced)


def test_generated_selector_requires_exact_scope_grant_pair() -> None:
    digest = sha256_text("generated")
    resource = manifest(
        resource_id="generated_123",
        digest=digest,
        metadata={
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": "generated_123",
            "exact_canonical_revision": 2,
            "exact_canonical_content_hash": digest,
            "governed_scope_ref": "scope_project",
            "grant_id": "grant_123",
        },
    )
    selector = exact_resource_selector(resource)
    assert selector["plane"] == "generated"
    assert selector["canonical_revision"] == 2
    assert selector["grant_id"] == "grant_123"

    invalid = {**selector, "grant_id": ""}
    try:
        validate_exact_resource_selector(invalid)
    except ValueError as exc:
        assert str(exc) == "exact_resource_selector_scope_grant_pair_invalid"
    else:
        raise AssertionError("scope/grant mismatch must fail closed")


def test_generic_selector_digest_changes_with_acl_or_manifest_revision() -> None:
    digest = sha256_text("generic")
    resource = manifest(resource_id="generic_123", metadata={}, digest=digest)
    selector = exact_resource_selector(resource)
    assert selector["plane"] == "generic"
    assert exact_selector_matches_manifest(selector, resource)

    resource.access.read.append("user:gz1002")
    assert not exact_selector_matches_manifest(selector, resource)


def test_central_canonical_get_rejects_missing_or_stale_selector() -> None:
    digest = sha256_text("generated")
    resource = manifest(
        resource_id="generated_123",
        digest=digest,
        metadata={
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": "generated_123",
            "exact_canonical_revision": 2,
            "exact_canonical_content_hash": digest,
            "governed_scope_ref": "",
            "grant_id": "",
        },
    )
    selector = exact_resource_selector(resource)

    missing = exact_selected_resource_payload(
        resource.resource_id,
        to_plain(resource),
        None,
        expected_plane="generated",
    )
    assert missing["status"] == "invalid_request"
    assert missing["reason"] == "exact_resource_selector_required"

    advanced = manifest(
        resource_id="generated_123",
        digest=sha256_text("generated-v2"),
        metadata={
            **resource.source.metadata,
            "exact_canonical_revision": 3,
            "exact_canonical_content_hash": sha256_text("generated-v2"),
        },
    )
    stale = exact_selected_resource_payload(
        advanced.resource_id,
        to_plain(advanced),
        selector,
        expected_plane="generated",
    )
    assert stale == {
        "status": "stale",
        "resource_id": "generated_123",
        "reason": "exact_resource_selector_stale",
    }


def test_selectorless_generic_collision_never_falls_back_to_local_shadow(
    tmp_path,
) -> None:
    sidecar = LocalSidecar(tmp_path / "local", tmp_path / "sidecar-team")
    identity = sidecar.state.register_identity("gz1270", team_id="team-a")
    central = TeamBroker(tmp_path / "central-team")
    sidecar.team = central

    local_shadow = manifest(
        resource_id="generic_collision",
        metadata={},
        digest=sha256_text("local-shadow"),
    )
    local_only = manifest(
        resource_id="local_only",
        metadata={},
        digest=sha256_text("local-only"),
    )
    central_resource = manifest(
        resource_id="generic_collision",
        metadata={},
        digest=sha256_text("central-selected"),
    )
    sidecar.state.upsert_resources([local_shadow, local_only])
    assert central.publish_resource(central_resource, identity)["status"] == "ok"

    collision = sidecar.inspect_context_resource("generic_collision")
    packed = sidecar.get_context_pack(["generic_collision"])
    pure_local = sidecar.inspect_context_resource("local_only")

    assert collision == {
        "status": "invalid_request",
        "resource_id": "generic_collision",
        "reason": "exact_resource_selector_required",
    }
    assert packed["loaded_resources"] == []
    assert packed["skipped_resources"] == [
        {
            "resource_id": "generic_collision",
            "status": "invalid_request",
            "reason": "exact_resource_selector_required",
        }
    ]
    assert pure_local["status"] == "ok"
    assert pure_local["resource"]["resource_id"] == "local_only"
