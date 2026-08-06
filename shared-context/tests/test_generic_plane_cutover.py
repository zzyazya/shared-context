from __future__ import annotations

from pathlib import Path

import pytest

from shared_context.central.broker import TeamBroker
from shared_context.cli import build_parser
from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceSource,
)
from shared_context.contracts.utils import to_plain
from shared_context.mcp.server import tool_schemas
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.source_reader import LocalSourceReader


GENERATED_PUBLISH_REASON = "generated_asset_proposal_required"
GENERATED_REVOKE_REASON = "generated_asset_owner_control_required"


def generated_projection(
    resource_id: str,
    owner: Identity,
    *,
    source_type: str = "generated_route_asset",
    metadata: dict[str, str] | None = None,
) -> ResourceManifest:
    return ResourceManifest(
        resource_id=resource_id,
        resource_type="design_evolution",
        title="Design generated projection",
        owner_user_id=owner.user_id,
        space="personal",
        visibility="private",
        source=ResourceSource(
            source_type=source_type,
            owner_endpoint_id=owner.local_device_id,
            metadata=dict(metadata or {}),
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            allowed_load_modes=["summary"],
        ),
        access=AccessPolicy(
            discover=[f"user:{owner.user_id}"],
            read=[f"user:{owner.user_id}"],
            publish_state="private",
        ),
        content_index=ContentIndex(summary="Read-only generated summary"),
        status="private",
    )


def test_legacy_file_manifest_commands_and_writers_are_removed(capsys) -> None:
    parser = build_parser()

    for argv in (["artifact", "notes.md"], ["discover-personal"]):
        with pytest.raises(SystemExit) as exc:
            parser.parse_args(argv)
        assert exc.value.code == 2

    assert not hasattr(LocalSourceReader, "discover_workspace_assets")
    assert not hasattr(LocalSourceReader, "discover_personal_assets")
    assert not hasattr(LocalSourceReader, "manifest_for_file")
    assert not hasattr(LocalPolicies(), "personal_asset_discovery_enabled")
    assert (
        "personal_asset_discovery_enabled"
        not in tool_schemas()["set_personal_permissions_tool"]["properties"]
    )
    capsys.readouterr()


def test_cli_progressive_read_commands_accept_exact_selector_json(
    capsys,
) -> None:
    parser = build_parser()
    selector = (
        '{"selector_version":"exact_resource_selector.v1",'
        '"plane":"generic","resource_id":"res_exact",'
        '"manifest_digest":"sha256:' + "a" * 64 + '",'
        '"content_digest":"sha256:' + "b" * 64 + '"}'
    )

    inspected = parser.parse_args(
        ["inspect", "res_exact", "--exact-selector", selector]
    )
    packed = parser.parse_args(
        [
            "pack",
            "res_exact",
            "--exact-selector",
            selector,
        ]
    )

    assert inspected.exact_selector["resource_id"] == "res_exact"
    assert packed.exact_selectors == [inspected.exact_selector]
    with pytest.raises(SystemExit) as exc:
        parser.parse_args(
            ["read-resource", "res_exact", "--exact-selector", "[]"]
        )
    assert exc.value.code == 2
    capsys.readouterr()


def test_design_generated_projection_is_read_only_in_local_generic_catalog(
    tmp_path: Path,
) -> None:
    class GenericPlaneMustNotRun:
        def publish_resource(self, *_args, **_kwargs):
            raise AssertionError("generated asset must use Generated Proposal")

        def revoke_resource(self, *_args, **_kwargs):
            raise AssertionError("generated asset must use owner control")

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    owner = sidecar.state.register_identity("gz1001", team_id="weiguang")
    projection = generated_projection(
        "local_design_card",
        owner,
        metadata={
            "manifest_kind": "generated_route_asset",
            "identity_kind": "local_generated_asset",
            "route_scope": "design_thinking",
        },
    )
    sidecar.state.upsert_resource(projection)
    before = to_plain(sidecar.state.find_resource(projection.resource_id))
    sidecar.team = GenericPlaneMustNotRun()  # type: ignore[assignment]

    published = sidecar.submit_context_resource(
        projection.resource_id,
        confirmed_by_user=True,
    )
    direct_publish = sidecar._publish_manifest_only_resource(projection, owner)
    revoked = sidecar.revoke_context_resource(projection.resource_id)

    assert published == {
        "status": "rejected",
        "resource_id": projection.resource_id,
        "reason": GENERATED_PUBLISH_REASON,
    }
    assert revoked == {
        "status": "rejected",
        "resource_id": projection.resource_id,
        "reason": GENERATED_REVOKE_REASON,
    }
    assert direct_publish == published
    assert to_plain(sidecar.state.find_resource(projection.resource_id)) == before


def test_legacy_generic_file_projection_has_no_publish_revoke_or_read_path(
    tmp_path: Path,
) -> None:
    class GenericPlaneMustNotRun:
        def publish_resource(self, *_args, **_kwargs):
            raise AssertionError("legacy file manifest must use Artifact Registry")

        def revoke_resource(self, *_args, **_kwargs):
            raise AssertionError("legacy file manifest must use Artifact Registry")

    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    owner = sidecar.state.register_identity("gz1001", team_id="weiguang")
    legacy = generated_projection(
        "res_legacy_local_file",
        owner,
        source_type="local_file",
    )
    sidecar.state.upsert_resource(legacy)
    sidecar.team = GenericPlaneMustNotRun()  # type: ignore[assignment]

    published = sidecar.submit_context_resource(
        legacy.resource_id,
        confirmed_by_user=True,
    )
    revoked = sidecar.revoke_context_resource(legacy.resource_id)
    read = sidecar.read_context_resource(
        legacy.resource_id,
        operation="full_text",
    )

    expected = {
        "status": "rejected",
        "resource_id": legacy.resource_id,
        "reason": "artifact_registry_command_required",
    }
    assert published == expected
    assert revoked == expected
    assert read["status"] == "needs_permission"
    assert read["reason"] == "artifact_registry_command_required"
    assert "design_identity_projection" not in read


@pytest.mark.parametrize(
    ("source_type", "metadata"),
    [
        ("generated_route_asset", {}),
        ("generic_projection", {"manifest_kind": "generated_route_asset"}),
        ("generic_projection", {"identity_kind": "local_generated_asset"}),
        ("generic_projection", {"identity_kind": "canonical_generated_asset"}),
    ],
)
def test_team_broker_generic_ingress_rejects_every_generated_identity_shape(
    tmp_path: Path,
    monkeypatch,
    source_type: str,
    metadata: dict[str, str],
) -> None:
    broker = TeamBroker(tmp_path / "team")
    owner = Identity("gz1001", "endpoint-owner", team_id="weiguang")
    resource = generated_projection(
        f"generated_{len(metadata)}_{source_type}",
        owner,
        source_type=source_type,
        metadata=metadata,
    )

    rejected = broker.publish_resource(resource, owner)

    assert rejected == {
        "status": "rejected",
        "resource_id": resource.resource_id,
        "reason": GENERATED_PUBLISH_REASON,
    }
    assert broker.find_resource(resource.resource_id) is None

    broker.registry.upsert_resource(resource, owner)
    revoked = broker.revoke_resource(resource.resource_id, owner)
    assert revoked == {
        "status": "forbidden",
        "resource_id": resource.resource_id,
        "reason": GENERATED_REVOKE_REASON,
    }
    assert broker.find_resource(resource.resource_id).status != "revoked"
