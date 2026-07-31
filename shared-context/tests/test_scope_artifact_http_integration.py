from __future__ import annotations

import json
import threading
import time
from pathlib import Path

from helpers import (
    make_project,
    start_broker,
    stop_server,
    write_runtime_config,
)
from test_user_handbook import (
    canonical_projection,
    control,
    process,
    user_proposal,
)

from shared_context.contracts.governance import AuthenticatedPrincipal
from shared_context.contracts.models import ContextEvent
from shared_context.plugin.extraction.engine import ProjectContextAssetExtractionEngine
from shared_context.plugin.http_server import make_sidecar_server
from shared_context.plugin.plugin_llm import LocalExtractionHints
from shared_context.plugin.sidecar import LocalSidecar, context_pack_load_state
from shared_context.plugin.user_distillation.adapters import (
    UserArtifactRegistryAdapter,
)


def deterministic_hints(**_kwargs) -> LocalExtractionHints:
    return LocalExtractionHints(
        summary="这个项目开发时要遵守共享上下文集成规则。",
        tags=["project-rule", "integration-token"],
        intents=[
            "这个项目开发时要遵守什么规则",
            "follow shared project rules",
        ],
        examples=["How should this project be changed?"],
        project_context_role="project_rule",
        project_binding_evidence=["root AGENTS.md"],
    )


def sync_until_bound(
    sidecar: LocalSidecar,
    local_artifact_id: str,
    broker_server,
) -> dict:
    identity = sidecar.state.require_identity()
    last_sync: dict = {}
    for _ in range(30):
        last_sync = sidecar.governance_sync.sync_once(identity)
        broker_server.governance_control_plane.process_fast_once(limit=100)
        record = sidecar.local_artifact_registry.get_record(local_artifact_id)
        canonical = dict(record.get("canonical_binding", {})) if record else {}
        if record and canonical.get("canonical_resource_id"):
            pending = sidecar.local_artifact_registry.list_commands(
                statuses=["queued", "leased", "retryable", "review_required"]
            )
            if not pending:
                return record
        time.sleep(0.2)
    raise AssertionError(
        f"artifact_did_not_reach_terminal_binding:{last_sync}:"
        f"{sidecar.local_artifact_registry.list_commands()}"
    )


def test_real_http_scope_artifact_search_read_and_handbook_component(
    tmp_path: Path,
    monkeypatch,
) -> None:
    def central_user_decision(
        payload,
        _timeout=None,
        *,
        max_completion_tokens,
    ):
        assert max_completion_tokens > 0
        return {
            "decision": "new",
            "route_classification": "person_knowledge",
            "candidate_canonical_resource_id": "",
            "canonical_content": payload["proposal"]["proposed_content_body"],
            "canonical_projection": canonical_projection(payload),
            "reason": "closed test steward decision",
        }

    monkeypatch.setattr(
        "shared_context.central.user_knowledge.central_user_knowledge_json",
        central_user_decision,
    )
    monkeypatch.setattr(
        "shared_context.plugin.extraction.materials.build_local_extraction_hints",
        deterministic_hints,
    )
    central_team = tmp_path / "central-team"
    owner_team = tmp_path / "owner-local-team"
    member_team = tmp_path / "member-local-team"
    owner_home = tmp_path / "owner-home"
    member_home = tmp_path / "member-home"
    broker_server = start_broker(central_team)
    # The test invokes Central maintenance explicitly at deterministic
    # boundaries.  Disable only the server-owned pollers so they cannot claim
    # the same proposal between submit() and the test's explicit claim().
    broker_server.maintenance_stop_event.set()
    broker_url = f"http://127.0.0.1:{broker_server.server_port}"
    owner_http = make_sidecar_server(
        "127.0.0.1",
        0,
        owner_home,
        owner_team,
        token="owner-endpoint-token",
    )
    # This integration drives Route 1 and governance sync explicitly.  Keep
    # the real HTTP transport, but stop the server-owned maintenance workers
    # before a second Sidecar opens the same durable route gate.  Production
    # coalescing remains covered by the route-opportunity tests.
    owner_http.maintenance_stop_event.set()
    owner_thread = threading.Thread(target=owner_http.serve_forever, daemon=True)
    owner_thread.start()
    write_runtime_config(
        owner_home,
        broker_url,
        owner_url=f"http://127.0.0.1:{owner_http.server_port}",
        owner_token="owner-endpoint-token",
    )
    write_runtime_config(
        member_home,
        broker_url,
    )
    owner_project = make_project(tmp_path, "owner-project")
    member_project = make_project(tmp_path, "member-project")
    owner = LocalSidecar(owner_home, owner_team)
    member = LocalSidecar(member_home, member_team)
    try:
        owner_identity = owner.state.register_identity("gz1001", team_id="team-a")
        member_identity = member.state.register_identity("gz1002", team_id="team-a")
        owner_workspace = owner.state.enable_workspace(
            owner_project,
            workspace_id="shared-workspace",
        )
        member.state.enable_workspace(
            member_project,
            workspace_id="shared-workspace",
        )
        assert owner._register_owner_endpoint(owner_identity)["status"] == "ok"
        assert member._register_owner_endpoint(member_identity)["status"] == "ok"
        assert owner.create_public_project_view(
            str(owner_project),
            project_id="project-alpha",
            confirmed_by_user=True,
        )["status"] == "ok"

        route1 = ProjectContextAssetExtractionEngine(
            owner.state,
            scope_directory=owner.scope_directory,
        )
        first = route1.run_event(
            ContextEvent(
                owner_identity.user_id,
                "index_workspace",
                "integration-test",
                workspace_path=str(owner_project),
            ),
            owner_identity,
            owner_workspace,
            owner.state.get_policies(),
        )
        assert first["artifact_command_ids"]
        local_artifact_id = next(
            artifact_id
            for artifact_id in first["local_artifact_ids"]
            if any(
                binding.get("binding_display") == "AGENTS.md"
                for binding in owner.local_artifact_registry.get_record(artifact_id)[
                    "bindings"
                ]
            )
        )
        first_record = sync_until_bound(
            owner,
            local_artifact_id,
            broker_server,
        )
        canonical_id = str(first_record["canonical_binding"]["canonical_resource_id"])

        member.governance_sync.sync_scopes(member_identity)
        hidden = member.recommend_context_resources(
            query="这个项目开发时要遵守什么规则？",
            workspace_path=str(member_project),
        )
        assert canonical_id not in {
            str(item.get("resource_id", "")) for item in hidden["resources"]
        }

        members = owner.set_project_members("project-alpha", [member_identity.user_id])
        assert members["status"] == "ok"
        member.governance_sync.sync_scopes(member_identity)
        second = route1.run_event(
            ContextEvent(
                owner_identity.user_id,
                "index_workspace",
                "integration-test",
                workspace_path=str(owner_project),
            ),
            owner_identity,
            owner_workspace,
            owner.state.get_policies(),
        )
        assert second["artifact_command_ids"]
        final_record = sync_until_bound(
            owner,
            local_artifact_id,
            broker_server,
        )
        canonical_revision = int(
            final_record["canonical_binding"]["canonical_record_revision"]
        )
        full_digest = str(final_record["source_version"]["full_content_digest"])

        visible = member.recommend_context_resources(
            query="这个项目开发时要遵守什么规则？",
            workspace_path=str(member_project),
        )
        visible_view = next(
            item
            for item in visible["resources"]
            if str(
                dict(dict(item.get("source", {})).get("metadata", {})).get(
                    "canonical_resource_id", ""
                )
            )
            == canonical_id
        )
        canonical_view_id = str(visible_view["resource_id"])
        assert canonical_view_id.startswith("cview_")
        canonical_view_metadata = dict(
            dict(visible_view.get("source", {})).get("metadata", {})
        )
        canonical_view_revision = int(
            canonical_view_metadata["canonical_view_revision"]
        )
        route_scope = str(canonical_view_metadata["route_scope"])
        governed_scope_ref = str(
            canonical_view_metadata["governed_scope_ref"]
        )
        pack = member.get_context_pack(
            [canonical_view_id],
            task="Verify canonical Artifact read-through",
            workspace_path=str(member_project),
            exact_selectors=[dict(visible_view["exact_selector"])],
        )
        assert pack["loaded_resources"], pack["skipped_resources"]
        assert pack["loaded_resources"][0]["resource_id"] == canonical_view_id
        assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in pack["pack"]
        load_state = context_pack_load_state(pack)
        assert load_state["load_status"] == "loaded_remote"
        assert load_state["remote_content_loaded"] is True
        assert load_state["local_read_required"] is False

        # Route 1 and User share the same physical/canonical Artifact base, but
        # User must publish its own owner-private exact view.  A method card is
        # never allowed to inherit the project view's ACL.
        policies = owner.state.get_policies()
        policies.distill_enabled = True
        owner.state.save_policies(policies)
        user_artifacts = UserArtifactRegistryAdapter(
            owner.local_artifact_registry,
            owner.state,
            owner.scope_directory,
        )
        observed_components = user_artifacts.observe_referenced_components(
            owner_identity,
            owner_workspace,
            "integration-method-component",
            [{"relative_path": "AGENTS.md"}],
        )
        assert observed_components
        user_record_before_publish = owner.local_artifact_registry.get_record(
            local_artifact_id
        )
        assert user_record_before_publish is not None
        attached = user_artifacts.attach_route_claim(
            principal=AuthenticatedPrincipal.from_identity(owner_identity),
            local_artifact_id=local_artifact_id,
            route_scope="user_distillation",
            claim={
                "claim_type": "method_component_ref",
                "component_ref_id": "component-http-integration",
                "content_strategy": "owner_read_through",
            },
            expected_record_revision=int(
                user_record_before_publish["record_revision"]
            ),
            processing_unit_id="integration-method-component",
        )
        assert attached["artifact_command_id"]
        user_record = sync_until_bound(
            owner,
            local_artifact_id,
            broker_server,
        )
        user_view = owner.local_artifact_registry.resolve_route_view(
            local_artifact_id,
            "user_distillation",
        )
        assert user_view is not None
        user_binding = owner.local_artifact_registry.get_canonical_view_binding(
            user_view["artifact_view_id"]
        )
        assert user_binding is not None
        assert user_binding["canonical_resource_id"] == canonical_id
        assert user_binding["route_scope"] == "user_distillation"
        canonical_revision = int(user_binding["canonical_record_revision"])
        canonical_view_id = str(user_binding["canonical_view_id"])
        canonical_view_revision = int(user_binding["canonical_view_revision"])
        route_scope = str(user_binding["route_scope"])
        governed_scope_ref = str(user_binding["view_scope_ref"])
        full_digest = str(user_record["source_version"]["full_content_digest"])

        seed = broker_server.governance_control_plane
        owner_principal = seed.endpoint_credentials.principal_for_registered_endpoint(
            owner_identity.local_device_id
        )
        project_scope = seed.scope_directory.resolve_workspace_project_scope(
            owner_principal,
            owner_workspace.workspace_id,
        )
        components = [
            {
                "component_ref_id": "component-project-rules",
                "step_key": "apply-rules",
                "component_slot_key": "project-rules",
                "component_role": "project_rule_reference",
                "component_kind": "markdown",
                "requiredness": "required",
                "purpose": "Apply the exact shared project rules.",
                "input_contract": "Current project task",
                "output_contract": "Compliant task execution",
                "quality_contract": "Uses the exact governed component",
                "substitution_contract": "Stop and request access",
                "expected_canonical_artifact_record_revision": canonical_revision,
                "expected_full_content_digest": full_digest,
                "content_strategy": "owner_read_through",
                "component_target": {
                    "kind": "canonical_artifact_view",
                    "canonical_artifact_resource_id": canonical_id,
                    "canonical_artifact_view_id": canonical_view_id,
                    "canonical_view_revision": canonical_view_revision,
                    "route_scope": route_scope,
                    "governed_scope_ref": governed_scope_ref,
                },
            }
        ]
        created = process(
            seed.proposal_engine,
            owner_principal,
            user_proposal(
                seed.scope_directory,
                proposal_id="http-component-playbook",
                owner=owner_principal,
                local_id="local-component-playbook",
                resource_type="user_method_playbook",
                title="Shared project method",
                summary="Apply the project rules component.",
                content="# Shared project method\n\nHANDBOOK_COMPONENT_HTTP_TOKEN",
                anchor="shared project method",
                work_domain="technology",
                problem_types=["project_rule_application"],
                question_types=["apply_method"],
                components=components,
            ),
        )
        playbook_id = str(created["canonical_resource_id"])
        playbook_revision = int(created["accepted_canonical_revision"])
        control(
            seed.generated_repository,
            owner_principal,
            playbook_id,
            "confirm",
            exact_revision=playbook_revision,
        )
        active_playbook_grants = [
            dict(item)
            for item in seed.generated_repository.get_heads(
                playbook_id
            ).get("latest_shared", {}).values()
            if isinstance(item, dict)
            and item.get("state") == "active"
            and int(item.get("canonical_revision", 0) or 0)
            == playbook_revision
        ]
        # Route 3 publishes directly into the exact owner-team Handbook
        # partition.  Confirmation must preserve that single current grant;
        # issuing the removed owner-private -> share transition would create
        # a second, conflicting authority path.
        assert len(active_playbook_grants) == 1
        grant_id = str(active_playbook_grants[0]["grant_id"])
        revision_metadata = seed.generated_repository.get_revision_metadata(
            playbook_id,
            playbook_revision,
        )
        playbook_hash = str(revision_metadata["canonical_content_hash"])

        user_record = owner.local_artifact_registry.get_record(
            local_artifact_id
        )
        assert user_record is not None
        active_binding = next(
            item
            for item in user_record["bindings"]
            if item["binding_status"] == "active"
        )
        component_grant = owner.user_knowledge_commands.submit(
            AuthenticatedPrincipal.from_identity(owner_identity),
            {
                "command_id": "http-grant-playbook-component",
                "operation": "grant_component_access",
                "target_resource_ref": {
                    "identity_kind": "canonical_generated_asset",
                    "canonical_resource_id": playbook_id,
                },
                "expected_revision": playbook_revision,
                "expected_content_hash": playbook_hash,
                "scope_ref": project_scope.scope_ref,
                "expected_acl_version": project_scope.acl_version,
                "expected_scope_lifecycle_epoch": (
                    project_scope.lifecycle_epoch
                ),
                "component_control": {
                    "component_ref_id": "component-project-rules",
                    "canonical_artifact_resource_id": canonical_id,
                    "canonical_artifact_view_id": canonical_view_id,
                    "canonical_artifact_view_revision": (
                        canonical_view_revision
                    ),
                    "route_scope": route_scope,
                    "governed_scope_ref": governed_scope_ref,
                    "local_artifact_id": local_artifact_id,
                    "local_binding_id": active_binding["binding_id"],
                    "expected_local_artifact_record_revision": int(
                        user_record["record_revision"]
                    ),
                    "expected_canonical_artifact_record_revision": (
                        canonical_revision
                    ),
                    "expected_full_content_digest": full_digest,
                        "access_action": "grant",
                        "read_operations": ["summary", "full_text"],
                        "expected_grant_id": "",
                        "expected_grant_revision": 0,
                        "basis_playbook_grant_id": grant_id,
                },
            },
        )
        assert component_grant["outcome"] == "completed", component_grant
        maintained = seed.process_once(limit_per_route=4)
        assert maintained["user_handbook_index"]["status"] in {
            "rebuilt",
            "current",
        }

        search = member.search_user_handbook(
            owner_principal.user_id,
            text="HANDBOOK_COMPONENT_HTTP_TOKEN",
            resource_types=["user_method_playbook"],
            terms=["shared project method"],
            component_roles=["project_rule_reference"],
        )
        assert search["status"] == "ok", json.dumps(
            search, ensure_ascii=False, sort_keys=True
        )
        handbook_selector = dict(
            search["results"][0]["handbook_read_selector"]
        )
        resolved = member.resolve_user_handbook_step_components(
            handbook_selector,
            step_key="apply-rules",
            operation="full_text",
            line_count=500,
        )
        resolved_component = resolved["components"][0]
        assert resolved_component["availability_state"] == "available", (
            resolved_component.get("source_boundary", "")
        )
        assert resolved["components"][0]["content_loaded"] is True
        assert "UNIQUE_FULL_BODY_SHOULD_LOAD_ONLY_IN_PACK" in resolved["components"][0]["content"]

        member_principal = seed.endpoint_credentials.principal_for_registered_endpoint(
            member_identity.local_device_id
        )
        assert seed.component_resolver is not None
        local_only = seed.component_resolver.resolve(
            member_principal,
            {**components[0], "content_strategy": "local_only"},
            operation="full_text",
        )
        stale = seed.component_resolver.resolve(
            member_principal,
            {
                **components[0],
                "expected_canonical_artifact_record_revision": canonical_revision + 1,
            },
            operation="full_text",
        )
        seed.component_resolver.broker.set_owner_endpoint_status(
            owner_identity.local_device_id,
            "offline",
        )
        offline = seed.component_resolver.resolve(
            member_principal,
            components[0],
            operation="availability",
        )
        seed.component_resolver.broker.set_owner_endpoint_status(
            owner_identity.local_device_id,
            "online",
        )
        assert local_only["availability_state"] == "permission_required"
        assert local_only["source_boundary"] == "local_only"
        assert stale["availability_state"] == "stale"
        assert offline["availability_state"] == "owner_offline"
    finally:
        owner_http.shutdown()
        owner_http.server_close()
        stop_server(broker_server)
