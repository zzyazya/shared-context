from __future__ import annotations

import json
from pathlib import Path

import pytest

from shared_context.contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
)
from shared_context.contracts.selectors import exact_resource_selector
from shared_context.contracts.utils import sha256_text, to_plain
from shared_context.plugin.sidecar import LocalSidecar


CONTENT_DIGEST = sha256_text("canonical design artifact body")
SCOPE_REF = "project:design-projection"


def _canonical_design_artifact() -> ResourceManifest:
    return ResourceManifest(
        resource_id="cview_design_projection",
        resource_type="design_artifact",
        title="Damage Pipeline",
        owner_user_id="gz1001",
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="canonical_artifact",
            owner_endpoint_id="owner-endpoint",
            last_known_hash=CONTENT_DIGEST,
            metadata={
                "identity_kind": "canonical_artifact",
                "canonical_resource_id": "cart_design_projection",
                "canonical_view_id": "cview_design_projection",
                "canonical_record_revision": 3,
                "canonical_view_revision": 5,
                "full_content_digest": CONTENT_DIGEST,
                "governed_scope_ref": SCOPE_REF,
                "design_object_key": "combat.damage-pipeline",
                "canonical_name": "Damage Pipeline",
                "object_aliases": [
                    "伤害结算流水线",
                    "Damage Resolver",
                    "Damage Resolver",
                ],
            },
        ),
        content_strategy=ContentStrategy(
            mode="owner_read_through",
            snapshot_policy="none",
            allowed_load_modes=[
                "summary",
                "search",
                "line_range",
                "full_text",
            ],
        ),
        access=AccessPolicy(
            discover=["user:gz2002"],
            read=["user:gz2002"],
            publish_state="shared",
        ),
        content_index=ContentIndex(
            summary="The authoritative damage pipeline design.",
            tags=["combat", "damage"],
            intents=["current design"],
        ),
        quality=ResourceQuality(confidence=0.95, review_state="reviewed"),
        status="shared",
    )


def _generic_design_shadow() -> ResourceManifest:
    return ResourceManifest(
        resource_id="res_design_projection_shadow",
        resource_type="design_artifact",
        title="Generic Design Shadow",
        owner_user_id="gz1001",
        space="team",
        visibility="team",
        source=ResourceSource(
            source_type="remote_reference",
            last_known_hash=CONTENT_DIGEST,
            metadata={
                "design_object_key": "combat.damage-pipeline",
                "canonical_name": "Damage Pipeline",
                "object_aliases": ["Damage Resolver"],
                "governed_scope_ref": SCOPE_REF,
            },
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            snapshot_policy="summary_only",
            allowed_load_modes=["summary"],
        ),
        access=AccessPolicy(
            discover=["user:gz2002"],
            read=["user:gz2002"],
            publish_state="shared",
        ),
        content_index=ContentIndex(
            summary="A non-authoritative generic design shadow.",
        ),
        quality=ResourceQuality(confidence=0.4, review_state="auto"),
        status="shared",
    )


class _ExactCentralTeam:
    def __init__(
        self,
        resource: ResourceManifest,
        *,
        read_status: str = "readable_now",
    ) -> None:
        self.resource = resource
        self.read_status = read_status

    def get_resource_result(
        self,
        resource_id,
        _identity,
        _workspace=None,
        *,
        exact_selector=None,
    ) -> dict:
        assert resource_id == self.resource.resource_id
        assert exact_selector == exact_resource_selector(self.resource)
        return {
            "status": "ok",
            "resource": to_plain(self.resource),
        }

    def read_through_slice(
        self,
        resource_id,
        _identity,
        *,
        operation,
        exact_selector,
        **_kwargs,
    ) -> dict:
        assert resource_id == self.resource.resource_id
        assert operation == "full_text"
        assert exact_selector == exact_resource_selector(self.resource)
        if self.read_status != "readable_now":
            return {
                "status": self.read_status,
                "resource_id": resource_id,
                "operation": operation,
                "reason": self.read_status,
            }
        content = "# Damage Pipeline\n\nCanonical body."
        total_lines = len(content.splitlines())
        return {
            "status": "readable_now",
            "resource_id": resource_id,
            "operation": operation,
            "content": content,
            "content_hash": CONTENT_DIGEST,
            "loaded_mode": operation,
            "source_boundary": "owner_side_read_through",
            "truncated": False,
            "source_complete": True,
            "content_complete": True,
            "at_source_end": True,
            "start_line": 1,
            "end_line": total_lines,
            "total_lines": total_lines,
            "next_start_line": 0,
            "returned_bytes": len(content.encode("utf-8")),
            "source_total_bytes": len(content.encode("utf-8")),
        }


def _read_exact(
    tmp_path: Path,
    resource: ResourceManifest,
    *,
    read_status: str = "readable_now",
    operation: str = "full_text",
) -> tuple[dict, dict]:
    workspace_root = tmp_path / "project"
    workspace_root.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz2002", team_id="team-a")
    sidecar.state.enable_workspace(
        workspace_root,
        workspace_id="workspace-reader",
    )
    sidecar.team = _ExactCentralTeam(  # type: ignore[assignment]
        resource,
        read_status=read_status,
    )
    selector = exact_resource_selector(resource)
    result = sidecar.read_context_resource(
        resource.resource_id,
        operation=operation,
        workspace_path=str(workspace_root),
        exact_selector=selector,
        issue_composer_handle=False,
    )
    return result, selector


def test_exact_central_artifact_read_projects_governed_design_identity(
    tmp_path: Path,
) -> None:
    resource = _canonical_design_artifact()
    result, selector = _read_exact(tmp_path, resource)

    identity_material = {
        "canonical_object_key": "combat.damage-pipeline",
        "canonical_name": "Damage Pipeline",
        "governed_aliases": ["Damage Resolver", "伤害结算流水线"],
        "governed_scope_ref": SCOPE_REF,
    }
    assert result["status"] == "readable_now"
    assert result["design_identity_projection"] == {
        "schema": "design_identity_projection.v1",
        "authority_basis": "exact_selected_governed_manifest",
        "resource_id": resource.resource_id,
        "resource_kind": "design_artifact",
        **identity_material,
        "identity_digest": sha256_text(
            json.dumps(
                identity_material,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
        "exact_selector_digest": sha256_text(
            json.dumps(
                selector,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
    }


@pytest.mark.parametrize("read_status", ["needs_permission", "owner_offline"])
def test_failed_exact_central_artifact_read_never_projects_design_identity(
    tmp_path: Path,
    read_status: str,
) -> None:
    result, _selector = _read_exact(
        tmp_path,
        _canonical_design_artifact(),
        read_status=read_status,
    )

    assert result["status"] == read_status
    assert "design_identity_projection" not in result


def test_exact_generic_design_shadow_never_projects_governed_identity(
    tmp_path: Path,
) -> None:
    result, selector = _read_exact(
        tmp_path,
        _generic_design_shadow(),
        operation="summary",
    )

    assert selector["plane"] == "generic"
    assert result["status"] == "summary_only"
    assert "design_identity_projection" not in result
