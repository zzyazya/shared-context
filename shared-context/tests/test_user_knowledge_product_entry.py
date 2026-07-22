from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

import pytest

from helpers import NoArtifactOwnerControl, start_broker, stop_server
from shared_context.central.generated_assets import CentralGeneratedAssetRepository
from shared_context.central.user_control import (
    UserControlConflict,
    UserKnowledgeControlPlane,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
)
from shared_context.contracts.models import LocalPolicies
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.mcp.server import handle_json_rpc, tool_descriptions, tool_registry
from shared_context.plugin.central_client import DisabledTeamClient, HttpTeamBrokerClient
from shared_context.plugin.event_definitions import EVENT_DEFINITIONS
from shared_context.plugin.sidecar import (
    LocalSidecar,
    background_silence_repeat_interval_seconds,
)
from shared_context.plugin.user_distillation.control import USER_ROUTE_SCOPE
from shared_context.plugin.user_distillation.storage import canonical_json
from test_user_handbook import (
    canonical_projection,
    process,
    setup_handbook,
    user_proposal,
)


def method_card(label: str = "初始") -> dict[str, Any]:
    return {
        "title": f"Unity 低缺陷架构方法（{label}）",
        "summary": f"{label}：先调研，再分层实现并逐层验证。",
        "work_domain": "technology",
        "candidate_anchor": "unity low defect architecture",
        "content_body": (
            f"# Unity 低缺陷架构方法（{label}）\n\n"
            f"## 步骤\n{label}阶段先横向与纵向调研，再分层实现。\n\n"
            "## 质量门\n逐层验证依赖、边界和结果。\n\n"
            "## 停止条件\n核心路径和边界验证全部通过。\n\n"
            "## 个人归属依据\nowner 多次按调研、分层实现和逐层验证推进。"
        ),
        "person_specific_delta": (
            "owner 会把横纵向调研、分层实现和逐层验证组合成固定闭环。"
        ),
        "transferable_application_contexts": ["Unity 架构设计"],
        "origin_examples": ["Unity 功能开发"],
        "future_use_questions": ["怎样设计 Unity 架构来减少 Bug？"],
        "problem_types": ["architecture_quality"],
        "question_types": ["apply_method"],
    }


def project_owner_handbook_scope(
    sidecar: LocalSidecar,
    principal: AuthenticatedPrincipal,
) -> None:
    authority = GovernedScopeDirectory(
        ContextPaths(
            sidecar.paths.root / "test-central-scope-authority",
            sidecar.paths.team_root,
        )
    )
    authority.resolve_owner_private_scope(principal)
    authority.resolve_owner_team_handbook_scope(principal)
    snapshot = authority.collect_authorized_governed_scopes(
        principal,
        "read",
    )
    sidecar.scope_directory.replace_central_authorized_snapshot(
        principal,
        snapshot["items"],
        source_catalog_revision=snapshot["catalog_revision"],
    )


def rpc_call(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    response = handle_json_rpc(
        {
            "jsonrpc": "2.0",
            "id": name,
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments},
        },
        tool_registry(),
        tool_descriptions(),
    )
    assert response is not None
    return response["result"]["structuredContent"]


def test_mcp_consumes_exact_local_method_as_structured_answer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    bootstrap = LocalSidecar(home, team)
    identity = bootstrap.state.register_identity("gz1001", team_id="team-a")
    bootstrap.state.save_policies(
        LocalPolicies(
            upload_enabled=False,
            team_broker_enabled=False,
            distill_enabled=False,
        )
    )
    project_owner_handbook_scope(
        bootstrap,
        AuthenticatedPrincipal.from_identity(identity),
    )
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(home))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(team))

    taught = rpc_call(
        "manage_user_knowledge_tool",
        {
            "command_id": "mcp-consume-teach",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "draft_card": method_card("消费测试"),
        },
    )
    assert taught["outcome"] == "completed"
    LocalSidecar(home, team).local_user_handbook.maintenance_rebuild_if_needed(
        identity.user_id
    )

    consumed = rpc_call(
        "consume_user_handbook_tool",
        {
            "owner_user_id": identity.user_id,
            "question_type": "apply_method",
            "text": "他怎样设计 Unity 架构来减少 Bug？",
            "terms": ["Unity", "架构"],
        },
    )

    assert consumed["status"] == "partial"
    assert consumed["answer_schema"] == "user_handbook_apply_method.v1"
    assert consumed["answer"]["steps"] == [
        "消费测试阶段先横向与纵向调研，再分层实现。"
    ]
    assert consumed["answer"]["quality_gates"] == [
        "逐层验证依赖、边界和结果。"
    ]
    assert consumed["raw_card_body_returned"] is False
    assert consumed["selected_card"]["handbook_read_selector"][
        "source"
    ] == "local"


def test_mcp_owner_entry_teach_correct_confirm_when_automatic_distillation_is_off(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    bootstrap = LocalSidecar(home, team)
    identity = bootstrap.state.register_identity("gz1001", team_id="team-a")
    bootstrap.state.save_policies(
        LocalPolicies(
            route_enabled=True,
            upload_enabled=False,
            team_broker_enabled=False,
            distill_enabled=False,
        )
    )
    project_owner_handbook_scope(
        bootstrap,
        AuthenticatedPrincipal.from_identity(identity),
    )
    secret_owner_text = "OWNER_TEXT_MUST_NOT_ENTER_AUDIT"
    review_sentinel = "LOCAL_REVIEW_BODY_SENTINEL_31F2"
    monkeypatch.setenv("SHARED_CONTEXT_HOME", str(home))
    monkeypatch.setenv("SHARED_CONTEXT_TEAM_HOME", str(team))

    taught_card = method_card()
    taught_card["content_body"] += f"\n\n{review_sentinel}"
    taught = rpc_call(
        "manage_user_knowledge_tool",
        {
            "command_id": "mcp-teach",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "structured_patch_or_owner_text": secret_owner_text,
            "draft_card": taught_card,
        },
    )
    assert taught["outcome"] == "completed", taught.get("reason")
    local_id = taught["allocated_local_resource_id"]

    reviewed = rpc_call(
        "manage_user_knowledge_tool",
        {
            "command_id": "mcp-review-before-correct",
            "operation": "review",
            "target_identity_kind": "local_generated_asset",
            "local_resource_id": local_id,
        },
    )
    review = reviewed["review"]
    assert review_sentinel in json.dumps(review, ensure_ascii=False)
    store = bootstrap.user_distillation_store
    durable_review_path = (
        store.receipt_root / "mcp-review-before-correct.json"
    )
    assert review_sentinel not in durable_review_path.read_text(
        encoding="utf-8"
    )
    with sqlite3.connect(store.db_path) as connection:
        review_row = connection.execute(
            "SELECT payload_json, terminal_receipt_json FROM owner_commands "
            "WHERE command_id='mcp-review-before-correct'"
        ).fetchone()
    assert review_row is not None
    assert review_sentinel not in "".join(
        str(value) for value in review_row
    )
    durable_review_status = rpc_call(
        "get_user_knowledge_command_status_tool",
        {"command_id": "mcp-review-before-correct"},
    )
    assert review_sentinel not in json.dumps(
        durable_review_status,
        ensure_ascii=False,
    )
    assert "review" not in durable_review_status
    replayed_review = rpc_call(
        "manage_user_knowledge_tool",
        {
            "command_id": "mcp-review-before-correct",
            "operation": "review",
            "target_identity_kind": "local_generated_asset",
            "local_resource_id": local_id,
        },
    )
    assert review_sentinel in json.dumps(
        replayed_review["review"],
        ensure_ascii=False,
    )
    correction_card = method_card("修订")
    corrected = rpc_call(
        "manage_user_knowledge_tool",
        {
            "command_id": "mcp-correct",
            "operation": "correct",
            "target_identity_kind": "local_generated_asset",
            "local_resource_id": local_id,
            "expected_revision": review["revision"]["local_revision"],
            "expected_content_hash": review["revision"]["local_content_hash"],
            "expected_head_generation": review["heads"]["generation"],
            "expected_lifecycle_epoch": review["control"]["lifecycle_epoch"],
            "draft_card": correction_card,
        },
    )
    assert corrected["outcome"] == "completed"

    confirmed = rpc_call(
        "manage_user_knowledge_tool",
        {
            "command_id": "mcp-confirm",
            "operation": "confirm",
            "target_identity_kind": "local_generated_asset",
            "local_resource_id": local_id,
            "expected_revision": corrected["applied_revision"],
            "expected_content_hash": corrected["applied_content_hash"],
            "expected_head_generation": corrected["applied_head_generation"],
            "expected_lifecycle_epoch": corrected["lifecycle_epoch"],
        },
    )
    assert confirmed["outcome"] == "completed"
    assert confirmed["reason"] == "exact_local_revision_confirmed"

    status = rpc_call(
        "get_user_knowledge_command_status_tool",
        {"command_id": "mcp-teach"},
    )
    assert status["phase"] == "terminal"
    assert "payload" not in status
    assert secret_owner_text not in json.dumps(status, ensure_ascii=False)
    audit_path = home / "logs" / "audit.jsonl"
    assert not audit_path.exists() or secret_owner_text not in audit_path.read_text(encoding="utf-8")


def test_owner_mcp_contract_exposes_all_controls_but_no_identity_override() -> None:
    listed = handle_json_rpc(
        {"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        tool_registry(),
        tool_descriptions(),
    )
    assert listed is not None
    schemas = {item["name"]: item["inputSchema"] for item in listed["result"]["tools"]}
    schema = schemas["manage_user_knowledge_tool"]
    properties = schema["properties"]
    assert properties["operation"]["enum"] == [
        "teach",
        "correct",
        "review",
        "confirm",
        "revoke",
        "delete",
        "delete_evidence",
        "bind_component",
        "grant_component_access",
    ]
    for field in (
        "expected_revision",
        "expected_content_hash",
        "expected_head_generation",
        "expected_lifecycle_epoch",
        "scope_ref",
        "expected_acl_version",
        "expected_scope_lifecycle_epoch",
        "evidence_claim_ids",
        "expected_ledger_revisions",
        "affected_card_controls",
        "card_evidence_mode",
    ):
        assert field in properties
    for forbidden in ("owner_user_id", "endpoint_id", "team_id", "principal", "actor", "requester"):
        assert forbidden not in properties
    affected = properties["affected_card_controls"]["items"]
    assert set(affected["properties"]) == {
        "local_resource_id",
        "exact_local_revision",
        "exact_local_content_hash",
        "expected_local_control_revision",
        "expected_local_head_generation",
        "expected_local_lifecycle_epoch",
        "canonical_control",
    }
    assert set(affected["properties"]["canonical_control"]["properties"]) == {
        "canonical_resource_id",
        "exact_canonical_revision",
        "exact_canonical_content_hash",
        "expected_canonical_head_generation",
        "expected_canonical_lifecycle_epoch",
        "revoked_attestation_refs",
    }


def test_central_review_body_is_ephemeral_and_deleted_exact_content_is_not_revived(
    tmp_path: Path,
) -> None:
    paths, directory, repository, engine, _handbook = setup_handbook(tmp_path)
    credentials = EndpointCredentialRegistry(paths)
    owner = credentials.register(
        endpoint_id="device-review",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="review-secret",
    )
    sentinel = "CENTRAL_REVIEW_BODY_SENTINEL_8C4D"
    created = process(
        engine,
        owner,
        user_proposal(
            directory,
            proposal_id="central-review-privacy",
            owner=owner,
            local_id="local-central-review-privacy",
            resource_type="user_method_playbook",
            title="Review privacy",
            summary="Review bodies are returned only for this request.",
            content=f"# Review privacy\n\n{sentinel}",
            anchor="central review privacy",
            work_domain="technology",
            problem_types=["privacy_control"],
            question_types=["apply_method"],
        ),
    )
    canonical_id = str(created["canonical_resource_id"])
    exact_revision = int(created["accepted_canonical_revision"])
    content_hash = str(created["accepted_canonical_content_hash"])
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=repository,
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
    )
    command = {
        "command_id": "central-review-privacy-command",
        "operation": "review",
        "target_resource_ref": {
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": canonical_id,
        },
        "expected_revision": exact_revision,
        "expected_content_hash": content_hash,
    }

    first = control.submit(owner, command)
    assert sentinel in first["review"]["content"]
    assert first["review_selector"] == {
        "canonical_resource_id": canonical_id,
        "exact_revision": exact_revision,
        "content_hash": content_hash,
        "operation": "full_text",
    }
    durable = control.get_command(owner, command["command_id"])
    assert durable is not None
    assert "review" not in durable
    assert "review" not in control.list_commands(owner)["items"][0]
    with sqlite3.connect(control.db_path) as db:
        terminal_receipt = db.execute(
            """SELECT terminal_receipt_json FROM commands
               WHERE command_id=?""",
            (command["command_id"],),
        ).fetchone()
    assert terminal_receipt is not None
    assert sentinel not in str(terminal_receipt[0])
    with sqlite3.connect(control.db_path) as connection:
        row = connection.execute(
            "SELECT payload_json, terminal_receipt_json FROM commands "
            "WHERE command_id=?",
            (command["command_id"],),
        ).fetchone()
    assert row is not None
    assert sentinel not in "".join(str(value) for value in row)
    replay = control.retry(owner, command["command_id"])
    assert sentinel in replay["review"]["content"]

    heads = repository.get_heads(canonical_id)
    manifest = repository.get_manifest(canonical_id)
    deleting = control.submit(
        owner,
        {
            "command_id": "central-review-privacy-delete",
            "operation": "delete",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": canonical_id,
            },
            "expected_revision": exact_revision,
            "expected_content_hash": content_hash,
            "expected_head_generation": int(heads["generation"]),
            "expected_lifecycle_epoch": int(manifest["lifecycle_epoch"]),
        },
    )
    assert deleting["central_content_purge"] == "completed"
    assert sentinel.encode() not in b"".join(
        path.read_bytes()
        for path in paths.team_root.rglob("*")
        if path.is_file()
    )
    deleted_replay = control.retry(owner, command["command_id"])
    assert deleted_replay == durable
    assert "review" not in deleted_replay


def test_http_owner_command_port_uses_only_bound_transport_principal(tmp_path: Path) -> None:
    team = tmp_path / "team"
    broker = start_broker(team)
    client = HttpTeamBrokerClient(
        f"http://127.0.0.1:{broker.server_port}",
        "broker-token",
    )
    try:
        invalid = client.register_owner_endpoint(
            "device-invalid",
            "audit-owner",
            team_id="team-a",
            token="invalid-owner-secret",
        )
        assert invalid["status"] == "endpoint_registration_failed"
        registered = client.register_owner_endpoint(
            "device-a",
            "gz1001",
            team_id="team-a",
            token="endpoint-secret",
        )
        assert registered["status"] == "ok"
        assert client.register_owner_endpoint(
            "device-a",
            "gz1001",
            team_id="team-a",
            token="endpoint-secret",
        )["status"] == "ok"
        rejected_rotation = HttpTeamBrokerClient(
            f"http://127.0.0.1:{broker.server_port}",
            "broker-token",
        ).register_owner_endpoint(
            "device-a",
            "gz1001",
            team_id="team-a",
            token="different-endpoint-secret",
        )
        assert rejected_rotation["status"] == "endpoint_registration_failed"
        credentials = broker.governance_control_plane.endpoint_credentials
        with pytest.raises(
            PermissionError,
            match="endpoint_credential_invalid",
        ):
            credentials.authenticate("device-a", "different-endpoint-secret")
        assert credentials.authenticate("device-a", "endpoint-secret").user_id == "gz1001"
        endpoint_records = json.loads(
            (team / "users" / "owner-endpoints.json").read_text(encoding="utf-8")
        )["endpoints"]
        assert "ctx_home" not in endpoint_records["device-a"]
        principal = AuthenticatedPrincipal("gz1001", "device-a", "team-a")
        with pytest.raises(
            ValueError,
            match="owner_draft_operation_is_local_only",
        ):
            client.submit_owner_command(
                principal,
                {
                    "command_id": "transport-principal",
                    "operation": "teach",
                    "requested_resource_type": "user_method_playbook",
                },
            )
        with sqlite3.connect(team / "commands" / "user_distillation" / "control.db") as connection:
            stored_count = connection.execute(
                "SELECT COUNT(*) FROM commands WHERE command_id=?",
                ("transport-principal",),
            ).fetchone()[0]
        assert stored_count == 0

        with pytest.raises(ValueError, match="owner_command_body_identity_forbidden"):
            client.submit_owner_command(
                principal,
                {
                    "command_id": "spoofed-body",
                    "operation": "teach",
                    "owner_user_id": "gz9999",
                },
            )
        with pytest.raises(PermissionError, match="authenticated_principal_binding_mismatch"):
            client.submit_owner_command(
                AuthenticatedPrincipal("gz9999", "device-a", "team-a"),
                {"command_id": "wrong-principal", "operation": "teach"},
            )

        deletion = client.submit_owner_command(
            principal,
            {
                "command_id": "transport-delete-evidence",
                "operation": "delete_evidence",
                "evidence_claim_ids": ["claim-a"],
                "expected_ledger_revisions": [1],
                "affected_card_controls": [
                    {
                        "local_resource_id": "local-a",
                        "exact_local_revision": 1,
                        "exact_local_content_hash": sha256_text("local-a"),
                        "expected_local_control_revision": 1,
                        "expected_local_head_generation": 1,
                        "expected_local_lifecycle_epoch": 1,
                    }
                ],
            },
        )
        assert deletion["initiating_endpoint_purge"] == "pending"
        directive = client.pending_owner_purge_directives()["items"][0]
        ack_proof = {
            "command_id": directive["command_id"],
            "endpoint_id": principal.endpoint_id,
            "endpoint_subject_hash": sha256_text(
                f"{principal.user_id}:{principal.endpoint_id}"
            ),
            "directive_digest": directive["directive_digest"],
            "effect_digest": sha256_text("http-local-effect"),
        }
        ack_proof["acknowledgement_digest"] = sha256_text(
            canonical_json(ack_proof)
        )
        acknowledged = client.acknowledge_owner_purge(ack_proof)
        assert acknowledged["outcome"] == "completed"
    finally:
        stop_server(broker)


def test_http_owner_command_retry_reexecutes_retryable_and_enforces_origin_endpoint(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    team = tmp_path / "team"
    broker = start_broker(team)
    base_url = f"http://127.0.0.1:{broker.server_port}"
    owner = AuthenticatedPrincipal("gz1001", "device-a", "team-a")
    owner_client = HttpTeamBrokerClient(base_url, "broker-token")
    try:
        assert owner_client.register_owner_endpoint(
            owner.endpoint_id,
            owner.user_id,
            team_id=owner.team_id,
            token="endpoint-secret-a",
        )["status"] == "ok"

        governance = broker.governance_control_plane
        governance.user_knowledge_strategy.analyzer = (
                lambda payload, _max_completion_tokens: {
                    "decision": "new",
                    "route_classification": "person_knowledge",
                    "candidate_canonical_resource_id": "",
                    "canonical_content": str(
                        dict(payload["proposal"]).get(
                            "proposed_content_body", ""
                        )
                    ),
                    "canonical_projection": canonical_projection(payload),
                    "reason": "test_central_new_http_retry_card",
                }
        )
        created = process(
            governance.proposal_engine,
            owner,
            user_proposal(
                governance.scope_directory,
                proposal_id="http-retry-card",
                owner=owner,
                local_id="local-http-retry-card",
                resource_type="user_method_playbook",
                title="HTTP 重试方法",
                summary="验证中央命令仅在显式 retry 时重新执行。",
                content="# HTTP 重试方法\n\n先保留 durable command，再显式重试。",
                anchor="http owner command retry",
                work_domain="technology",
                problem_types=["reliable_control"],
                question_types=["apply_method"],
            ),
        )
        canonical_id = created["canonical_resource_id"]
        manifest = governance.generated_repository.get_manifest(canonical_id)
        heads = governance.generated_repository.get_heads(canonical_id)
        command = {
            "command_id": "http-retry-confirm",
            "operation": "confirm",
            "target_resource_ref": {
                "identity_kind": "canonical_generated_asset",
                "canonical_resource_id": canonical_id,
            },
            "expected_revision": created["accepted_canonical_revision"],
            "expected_content_hash": created["accepted_canonical_content_hash"],
            "expected_head_generation": heads["generation"],
            "expected_lifecycle_epoch": manifest["lifecycle_epoch"],
        }

        transition_calls: list[str] = []
        original_transition = governance.generated_repository.apply_control_transition

        def flaky_transition(
            principal: AuthenticatedPrincipal,
            transition: dict[str, Any],
        ) -> dict[str, Any]:
            transition_calls.append(str(transition["command_id"]))
            if len(transition_calls) == 1:
                raise OSError("central repository temporarily unavailable")
            return original_transition(principal, transition)

        invalidated_owners: list[str] = []
        original_invalidate = governance.user_handbook.invalidate_owner

        def record_invalidation(owner_user_id: str) -> bool:
            invalidated_owners.append(owner_user_id)
            return original_invalidate(owner_user_id)

        monkeypatch.setattr(
            governance.generated_repository,
            "apply_control_transition",
            flaky_transition,
        )
        monkeypatch.setattr(
            governance.user_handbook,
            "invalidate_owner",
            record_invalidation,
        )

        first = owner_client.submit_owner_command(owner, command)
        assert first["phase"] == "retryable"
        assert len(transition_calls) == 1
        assert invalidated_owners == []

        with pytest.raises(
            PermissionError,
            match="authenticated_principal_binding_mismatch",
        ):
            owner_client.retry_owner_command(
                AuthenticatedPrincipal(owner.user_id, "device-wrong", owner.team_id),
                command["command_id"],
            )
        with pytest.raises(
            PermissionError,
            match="authenticated_principal_binding_mismatch",
        ):
            owner_client.retry_owner_command(
                AuthenticatedPrincipal("gz9999", owner.endpoint_id, owner.team_id),
                command["command_id"],
            )

        other_endpoint = AuthenticatedPrincipal(owner.user_id, "device-b", owner.team_id)
        other_endpoint_client = HttpTeamBrokerClient(base_url, "broker-token")
        assert other_endpoint_client.register_owner_endpoint(
            other_endpoint.endpoint_id,
            other_endpoint.user_id,
            team_id=other_endpoint.team_id,
            token="endpoint-secret-b",
        )["status"] == "ok"
        with pytest.raises(HTTPError) as endpoint_error:
            other_endpoint_client.retry_owner_command(
                other_endpoint,
                command["command_id"],
            )
        assert getattr(endpoint_error.value, "code", None) == 401
        assert len(transition_calls) == 1

        other_owner = AuthenticatedPrincipal("gz1002", "device-c", owner.team_id)
        other_owner_client = HttpTeamBrokerClient(base_url, "broker-token")
        assert other_owner_client.register_owner_endpoint(
            other_owner.endpoint_id,
            other_owner.user_id,
            team_id=other_owner.team_id,
            token="endpoint-secret-c",
        )["status"] == "ok"
        assert other_owner_client.retry_owner_command(
            other_owner,
            command["command_id"],
        ) == {"status": "not_found"}
        assert len(transition_calls) == 1

        completed = owner_client.retry_owner_command(owner, command["command_id"])
        assert completed["outcome"] == "completed"
        assert len(transition_calls) == 2
        assert invalidated_owners == [owner.user_id]

        replayed = owner_client.retry_owner_command(owner, command["command_id"])
        assert replayed == completed
        assert len(transition_calls) == 2
        assert invalidated_owners == [owner.user_id, owner.user_id]
    finally:
        stop_server(broker)


def test_owner_retry_client_body_contains_no_identity_and_disabled_adapter_is_total(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    client = HttpTeamBrokerClient("http://broker.test", "broker-token")
    principal = AuthenticatedPrincipal("gz1001", "device-a", "team-a")
    client.bind_endpoint_principal(
        principal.endpoint_id,
        "endpoint-secret",
        principal.user_id,
        principal.team_id,
    )
    sent: dict[str, Any] = {}

    def capture(url: str, payload: dict[str, Any]) -> dict[str, Any]:
        sent.update({"url": url, "payload": payload})
        return {"status": "captured"}

    monkeypatch.setattr(client, "_authenticated_post", capture)
    assert client.retry_owner_command(principal, "command-a") == {
        "status": "captured"
    }
    assert sent == {
        "url": "http://broker.test/owner-commands/retry",
        "payload": {"command_id": "command-a"},
    }
    assert DisabledTeamClient().retry_owner_command(principal, "command-a") == {
        "status": "central_not_configured",
        "reason": "central_broker_url_required",
    }


def test_central_accepts_only_complete_verifiable_purge_ack_proof(tmp_path: Path) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    principal = credentials.register(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="endpoint-secret",
    )
    directory = GovernedScopeDirectory(paths)
    control = UserKnowledgeControlPlane(
        paths,
        generated_repository=CentralGeneratedAssetRepository(
            paths,
            scope_directory=directory,
        ),
        scope_directory=directory,
        endpoint_credentials=credentials,
        artifact_control=NoArtifactOwnerControl(),
    )
    deleting = control.submit(
        principal,
        {
            "command_id": "proof-delete",
            "operation": "delete_evidence",
            "evidence_claim_ids": ["claim-a"],
            "expected_ledger_revisions": [1],
            "affected_card_controls": [
                {
                    "local_resource_id": "local-a",
                    "exact_local_revision": 1,
                    "exact_local_content_hash": sha256_text("local-a"),
                    "expected_local_control_revision": 1,
                    "expected_local_head_generation": 1,
                    "expected_local_lifecycle_epoch": 1,
                }
            ],
        },
    )
    assert deleting["initiating_endpoint_purge"] == "pending"
    directive = control.pending_purge_directives(principal)[0]
    subject_hash = sha256_text(f"{principal.user_id}:{principal.endpoint_id}")
    effect_digest = sha256_text("verified-local-effects")
    proof = {
        "command_id": directive["command_id"],
        "endpoint_id": principal.endpoint_id,
        "endpoint_subject_hash": subject_hash,
        "directive_digest": directive["directive_digest"],
        "effect_digest": effect_digest,
    }
    proof["acknowledgement_digest"] = sha256_text(canonical_json(proof))

    with pytest.raises(ValueError, match="purge_ack_proof_incomplete"):
        control.acknowledge_endpoint_purge(principal, {})
    with pytest.raises(PermissionError, match="purge_ack_endpoint_mismatch"):
        control.acknowledge_endpoint_purge(
            principal,
            {**proof, "endpoint_id": "device-b"},
        )
    with pytest.raises(PermissionError, match="purge_ack_digest_invalid"):
        control.acknowledge_endpoint_purge(
            principal,
            {**proof, "acknowledgement_digest": sha256_text("forged")},
        )
    mismatched_directive = {**proof, "directive_digest": sha256_text("other-directive")}
    mismatched_directive["acknowledgement_digest"] = sha256_text(
        canonical_json(
            {
                key: mismatched_directive[key]
                for key in (
                    "command_id",
                    "endpoint_id",
                    "endpoint_subject_hash",
                    "directive_digest",
                    "effect_digest",
                )
            }
        )
    )
    with pytest.raises(PermissionError, match="purge_ack_directive_digest_mismatch"):
        control.acknowledge_endpoint_purge(principal, mismatched_directive)

    completed = control.acknowledge_endpoint_purge(principal, proof)
    assert completed["outcome"] == "completed"
    assert control.pending_purge_directives(principal) == []
    assert control.acknowledge_endpoint_purge(principal, proof) == completed

    different_effect = {**proof, "effect_digest": sha256_text("different-effects")}
    different_effect["acknowledgement_digest"] = sha256_text(
        canonical_json(
            {
                key: different_effect[key]
                for key in (
                    "command_id",
                    "endpoint_id",
                    "endpoint_subject_hash",
                    "directive_digest",
                    "effect_digest",
                )
            }
        )
    )
    with pytest.raises(UserControlConflict, match="purge_ack_proof_conflict"):
        control.acknowledge_endpoint_purge(principal, different_effect)


class RetryAckTeam:
    def __init__(self, directive: dict[str, Any]) -> None:
        self.directive = directive
        self.ack_calls = 0

    def register_owner_endpoint(self, *_args: Any, **_kwargs: Any) -> dict[str, Any]:
        return {"status": "ok"}

    def pending_owner_purge_directives(self) -> dict[str, Any]:
        return {"items": [self.directive]}

    def acknowledge_owner_purge(self, acknowledgement: dict[str, Any]) -> dict[str, Any]:
        self.ack_calls += 1
        if self.ack_calls == 1:
            raise OSError("central temporarily unavailable")
        return {
            "command_id": acknowledgement["command_id"],
            "outcome": "completed",
            "acknowledgement_digest": acknowledgement["acknowledgement_digest"],
        }


def test_background_purge_retries_ack_and_is_not_blocked_by_reconcile_throttle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001", team_id="team-a")
    sidecar.state.save_policies(
        LocalPolicies(upload_enabled=False, team_broker_enabled=False, distill_enabled=False)
    )
    project_owner_handbook_scope(
        sidecar,
        AuthenticatedPrincipal.from_identity(identity),
    )
    taught = sidecar.manage_user_knowledge(
        "purge-teach",
        "teach",
        requested_resource_type="user_method_playbook",
        draft_card=method_card(),
    )
    local_id = taught["allocated_local_resource_id"]
    target_refs = [
        {"identity_kind": "local_generated_asset", "local_resource_id": local_id}
    ]
    directive = {
        "command_id": "central-delete",
        "operation": "delete",
        "target_refs": target_refs,
        "directive_digest": sha256_text(
            canonical_json(
                {
                    "command_id": "central-delete",
                    "endpoint_id": identity.local_device_id,
                    "target_refs": target_refs,
                }
            )
        ),
    }
    fake = RetryAckTeam(directive)
    sidecar.team = fake  # type: ignore[assignment]
    monkeypatch.setattr(
        sidecar,
        "run_context_triggers",
        lambda **_kwargs: {
            "status": "ok",
            "results": [{"status": "skipped", "reason": "min_interval_not_elapsed"}],
        },
    )
    monkeypatch.setattr(sidecar.governance_sync, "sync_once", lambda _identity: {"status": "ok"})

    first = sidecar.run_background_maintenance_once()
    assert first["reconcile"]["results"][0]["reason"] == "min_interval_not_elapsed"
    assert first["owner_purge"]["items"][0]["stage"] == "central_ack"
    assert first["owner_purge"]["items"][0]["status"] == "retryable"
    tombstoned = sidecar.local_generated_assets.get_asset(USER_ROUTE_SCOPE, local_id)
    assert tombstoned is not None
    assert tombstoned.manifest["lifecycle_status"] == "deleted_tombstone"

    second = sidecar.run_background_maintenance_once()
    assert second["owner_purge"]["status"] == "ok"
    assert second["owner_purge"]["items"][0]["status"] == "completed"
    assert fake.ack_calls == 2


@pytest.mark.parametrize(
    ("error", "expected_status"),
    [
        (PermissionError("denied"), "authorization_failed"),
        (OSError("offline"), "central_unavailable"),
    ],
)
def test_purge_pull_distinguishes_authorization_from_unavailability(
    tmp_path: Path,
    error: Exception,
    expected_status: str,
) -> None:
    sidecar = LocalSidecar(tmp_path / expected_status / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001", team_id="team-a")

    class FailingTeam:
        def pending_owner_purge_directives(self) -> dict[str, Any]:
            raise error

    sidecar.team = FailingTeam()  # type: ignore[assignment]
    result = sidecar._process_owner_purge_directives(identity)
    assert result["status"] == expected_status
    assert result["items"] == []


def test_background_reconcile_uses_hourly_throttle_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    sidecar.state.register_identity("gz1001", team_id="team-a")
    sidecar.state.enable_workspace(project)
    dispatched: list[dict[str, Any]] = []

    def emit(*_args: Any, **kwargs: Any) -> dict[str, Any]:
        dispatched.append(dict(kwargs.get("payload", {})))
        return {"status": "ok", "routes_executed": 0, "routes_considered": []}

    monkeypatch.setattr(sidecar, "emit_context_event", emit)
    first = sidecar.run_background_maintenance_once()
    second = sidecar.run_background_maintenance_once()

    assert first["reconcile"]["results"][0]["status"] == "ok"
    assert first["reconcile"]["results"][0]["dispatch_result"]["status"] == "ok"
    assert dispatched[0]["forced"] is False
    assert second["reconcile"]["results"][0]["status"] == "skipped"
    assert second["reconcile"]["results"][0]["reason"] == "min_interval_not_elapsed"
    assert second["reconcile"]["results"][0]["min_interval_seconds"] == 3600
    assert len(dispatched) == 1


def test_long_silence_threshold_dedup_hourly_repeat_and_activity_reset(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = tmp_path / "project"
    project.mkdir()
    sidecar = LocalSidecar(tmp_path / "home", tmp_path / "team")
    identity = sidecar.state.register_identity("gz1001", team_id="team-a")
    workspace = sidecar.state.enable_workspace(project)
    assert (
        EVENT_DEFINITIONS.require("agent_window_long_silence_observed").producer
        == "sidecar_window_activity_tracker"
    )
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "600")
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "60")
    assert background_silence_repeat_interval_seconds(600) == 600
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "999999")
    assert background_silence_repeat_interval_seconds(600) == 86400
    monkeypatch.setenv("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "3600")
    base_epoch = 2_000_000_000
    window_id = "window-a"
    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": window_id,
            "window_identity_reliable": True,
            "agent_name": "codex",
            "native_hook_event": "Notification",
            "observed_at": datetime.fromtimestamp(
                base_epoch, timezone.utc
            ).isoformat(),
        },
    )
    emitted: list[dict[str, Any]] = []

    def dispatch(
        _identity: Any,
        _workspace: Any,
        _event_name: str,
        source: str = "",
        payload: dict[str, Any] | None = None,
        **_kwargs: Any,
    ) -> dict[str, Any]:
        assert source == "sidecar_window_activity_tracker"
        emitted.append(dict(payload or {}))
        return {"status": "ok"}

    monkeypatch.setattr(sidecar, "_dispatch_context_event", dispatch)

    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: base_epoch + 599)
    assert sidecar._emit_long_silence_events(identity) == []
    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: base_epoch + 600)
    assert len(sidecar._emit_long_silence_events(identity)) == 1
    assert emitted[-1]["repeat_index"] == 0
    assert emitted[-1]["repeat_interval_seconds"] == 3600
    assert sidecar._emit_long_silence_events(identity) == []

    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: base_epoch + 4199)
    assert sidecar._emit_long_silence_events(identity) == []
    monkeypatch.setattr("shared_context.plugin.sidecar.time.time", lambda: base_epoch + 4200)
    assert len(sidecar._emit_long_silence_events(identity)) == 1
    assert emitted[-1]["repeat_index"] == 1

    new_activity_epoch = base_epoch + 4300
    sidecar._record_window_activity(
        workspace,
        {
            "window_id_hash": window_id,
            "agent_name": "codex",
            "observed_at": datetime.fromtimestamp(
                new_activity_epoch, timezone.utc
            ).isoformat(),
        },
    )
    activity = sidecar.window_activity.get_window(window_id)
    assert activity is not None
    assert activity["workspace_activity"]
    assert all(
        item["last_silence_period_id_hash"] == ""
        for item in activity["workspace_activity"]
    )
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time", lambda: new_activity_epoch + 599
    )
    assert sidecar._emit_long_silence_events(identity) == []
    monkeypatch.setattr(
        "shared_context.plugin.sidecar.time.time", lambda: new_activity_epoch + 600
    )
    assert len(sidecar._emit_long_silence_events(identity)) == 1
    assert emitted[-1]["repeat_index"] == 0
