from __future__ import annotations

from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Mapping

import pytest

from shared_context.contracts.artifact_access import artifact_read_grant_id
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from shared_context.contracts.models import (
    LocalPolicies,
    ProjectMaintainer,
    ProjectRecord,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text, stable_id
from shared_context.plugin.generated_assets import (
    GeneratedAssetConflictError,
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    LocalGeneratedAssetRepository,
)
from shared_context.plugin.artifact_registry import (
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactRouteView,
    LocalArtifactRegistry,
    stable_full_file_version,
)
from shared_context.contracts.user_components import (
    bind_canonical_component,
    canonical_component_contract_hash,
    replace_method_component_section,
)
from shared_context.plugin.user_distillation.engine import (
    canonical_safe_method_component_refs,
)
from shared_context.plugin.user_distillation import UserKnowledgeCommandService
from shared_context.plugin.user_distillation.control import (
    CANONICAL_TARGET_KIND,
    LOCAL_TARGET_KIND,
    USER_ROUTE_SCOPE,
    reserved_explicit_owner_calls_per_day,
)
from shared_context.plugin.user_distillation.models import (
    KnowledgeCardDraft,
    OwnerKnowledgeCommand,
)
from shared_context.plugin.user_distillation.llm import UserDistillationLLM
from shared_context.plugin.user_distillation.storage import (
    UserDistillationConflict,
    UserDistillationStore,
    canonical_json,
)


FIXED_TIME = "2026-07-14T10:00:00+08:00"


def principal(user_id: str = "gz1270", endpoint_id: str = "endpoint-a") -> AuthenticatedPrincipal:
    return AuthenticatedPrincipal(user_id=user_id, endpoint_id=endpoint_id, team_id="team-a")


class RecordingCentralPort:
    def __init__(self) -> None:
        self.calls: list[tuple[AuthenticatedPrincipal, dict[str, Any]]] = []

    def submit_owner_command(
        self,
        authenticated: AuthenticatedPrincipal,
        intent: Mapping[str, Any],
    ) -> dict[str, Any]:
        value = dict(intent)
        self.calls.append((authenticated, value))
        return {
            "command_id": value["command_id"],
            "outcome": "completed",
            "reason": "central_stub_completed",
        }

    def retry_owner_command(
        self,
        authenticated: AuthenticatedPrincipal,
        command_id: str,
    ) -> dict[str, Any]:
        matched = next(
            value
            for principal_value, value in reversed(self.calls)
            if principal_value == authenticated
            and value.get("command_id") == command_id
        )
        return {
            "command_id": matched["command_id"],
            "outcome": "completed",
            "reason": "central_stub_completed",
        }

    def owner_deletion_status(self, command_id: str) -> dict[str, Any]:
        return {"status": "not_found", "command_id_requested": command_id}


class ScriptedCentralPort:
    def __init__(self, handler) -> None:
        self.handler = handler
        self.intents: dict[str, dict[str, Any]] = {}
        self.submit_count = 0
        self.retry_count = 0
        self.deletion_statuses: dict[str, dict[str, Any]] = {}

    def submit_owner_command(
        self,
        authenticated: AuthenticatedPrincipal,
        intent: Mapping[str, Any],
    ) -> dict[str, Any]:
        value = deepcopy(dict(intent))
        self.intents[str(value["command_id"])] = value
        self.submit_count += 1
        return self.handler(authenticated, value, False)

    def retry_owner_command(
        self,
        authenticated: AuthenticatedPrincipal,
        command_id: str,
    ) -> dict[str, Any]:
        self.retry_count += 1
        return self.handler(
            authenticated,
            deepcopy(self.intents[command_id]),
            True,
        )

    def owner_deletion_status(self, command_id: str) -> dict[str, Any]:
        return deepcopy(
            self.deletion_statuses.get(command_id, {"status": "not_found"})
        )


def harness(
    root: Path,
    *,
    policies: LocalPolicies | None = None,
    central_port: Any | None = None,
    llm: UserDistillationLLM | None = None,
) -> SimpleNamespace:
    paths = ContextPaths(root / "local", root / "team")
    repository = LocalGeneratedAssetRepository(paths)
    outbox = GeneratedProposalOutbox(
        paths,
        USER_ROUTE_SCOPE,
        repository=repository,
    )
    directory = GovernedScopeDirectory(paths)
    store = UserDistillationStore(paths)
    artifact_registry = LocalArtifactRegistry(paths.root)
    active_policies = policies or LocalPolicies(
        upload_enabled=False,
        team_broker_enabled=False,
        distill_enabled=False,
    )
    service = UserKnowledgeCommandService(
        paths,
        repository=repository,
        proposal_outbox=outbox,
        artifact_registry=artifact_registry,
        scope_directory=directory,
        policy_provider=lambda: active_policies,
        central_port=central_port,
        store=store,
        llm=llm,
    )
    return SimpleNamespace(
        paths=paths,
        repository=repository,
        outbox=outbox,
        directory=directory,
        store=store,
        artifact_registry=artifact_registry,
        policies=active_policies,
        service=service,
    )


def card_input(anchor: str, label: str = "初始") -> dict[str, Any]:
    return {
        "title": f"Unity 低缺陷架构方法（{label}）",
        "summary": f"{label}：通过分层和质量门降低缺陷。",
        "person_specific_delta": (
            "该用户习惯先调研，再分层实现，并用逐层质量门验证结果。"
        ),
        "work_domain": "technology",
        "candidate_anchor": anchor,
        "content_body": (
            f"# Unity 低缺陷架构方法（{label}）\n\n"
            f"## 步骤\n{label}阶段先调研，再分层实现。\n\n"
            "## 质量门\n逐层验证依赖和结果。\n\n"
            "## 停止条件\n核心路径通过质量门后停止扩展。\n\n"
            "## 个人归属依据\n这是该用户反复采用的调研、分层与验证顺序。"
        ),
        "future_use_questions": ["怎样设计 Unity 架构来减少 Bug？"],
        "domain_tags": ["unity", "architecture", "quality"],
        "transferable_application_contexts": ["Unity 架构设计与缺陷预防"],
        "origin_examples": ["先调研，再分层实现，最后逐层验证"],
        "problem_types": ["architecture_quality"],
        "question_types": ["apply_method"],
    }


def teach(
    target: SimpleNamespace,
    authenticated: AuthenticatedPrincipal,
    command_id: str,
    *,
    anchor: str,
    label: str = "初始",
    spoof_identity: bool = False,
) -> dict[str, Any]:
    intent: dict[str, Any] = {
        "command_id": command_id,
        "operation": "teach",
        "requested_resource_type": "user_method_playbook",
        "draft_card": card_input(anchor, label),
        "created_at": FIXED_TIME,
    }
    if spoof_identity:
        intent.update(
            {
                "owner_user_id": "spoofed-owner",
                "endpoint_id": "spoofed-endpoint",
                "team_id": "spoofed-team",
            }
        )
    return target.service.submit(authenticated, intent)


def test_owner_command_rejects_removed_top_level_card_alias(
    tmp_path: Path,
) -> None:
    central = RecordingCentralPort()
    target = harness(tmp_path, central_port=central)
    command_id = "teach-old-card-alias"
    with pytest.raises(
        ValueError,
        match="owner_knowledge_intent_unknown_fields:card",
    ):
        target.service.submit(
            principal(),
            {
                "command_id": command_id,
                "operation": "teach",
                "requested_resource_type": "user_method_playbook",
                "card": card_input("removed-top-level-card"),
                "created_at": FIXED_TIME,
            },
        )
    assert target.store.get_owner_command(command_id) is None
    assert target.repository.list_assets(USER_ROUTE_SCOPE) == []
    assert target.outbox.list_pending() == []
    assert list(target.store.command_outbox.glob(f"{command_id}-*.json")) == []
    assert not (target.store.command_status_root / f"{command_id}.json").exists()
    assert not (target.store.receipt_root / f"{command_id}.json").exists()
    assert central.calls == []


def local_ref(local_id: str) -> dict[str, str]:
    return {"identity_kind": LOCAL_TARGET_KIND, "local_resource_id": local_id}


def canonical_ref(canonical_id: str = "canonical-a") -> dict[str, str]:
    return {"identity_kind": CANONICAL_TARGET_KIND, "canonical_resource_id": canonical_id}


def exact_local_intent(
    target: SimpleNamespace,
    local_id: str,
    command_id: str,
    operation: str,
) -> dict[str, Any]:
    revision = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    assert revision is not None
    heads = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)
    control = target.store.get_card_control(local_id)
    assert control is not None
    return {
        "command_id": command_id,
        "operation": operation,
        "target_resource_ref": local_ref(local_id),
        "expected_revision": revision.local_revision,
        "expected_content_hash": revision.local_content_hash,
        "expected_head_generation": heads.generation,
        "expected_lifecycle_epoch": int(control["lifecycle_epoch"]),
        "created_at": FIXED_TIME,
    }


def test_principal_overrides_body_identity_and_teach_is_durable_and_idempotent(tmp_path: Path) -> None:
    target = harness(tmp_path / "identity")
    authenticated = principal()
    intent = {
        "command_id": "teach-principal",
        "operation": "teach",
        "requested_resource_type": "user_method_playbook",
        "draft_card": card_input("unity low defect architecture"),
        "owner_user_id": "spoofed-owner",
        "endpoint_id": "spoofed-endpoint",
        "team_id": "spoofed-team",
        "created_at": FIXED_TIME,
    }
    receipt = target.service.submit(authenticated, intent)
    assert receipt["outcome"] == "completed"
    local_id = receipt["allocated_local_resource_id"]
    asset = target.repository.get_asset(USER_ROUTE_SCOPE, local_id)
    assert asset is not None
    assert asset.owner_user_id == authenticated.user_id
    stored = target.store.get_owner_command("teach-principal")
    assert stored is not None
    assert stored["payload"]["owner_user_id"] == authenticated.user_id
    assert stored["payload"]["endpoint_id"] == authenticated.endpoint_id

    replay = target.service.submit(
        authenticated,
        {**intent, "owner_user_id": "another-spoof", "endpoint_id": "another-device"},
    )
    assert replay == receipt
    assert len(target.repository.list_assets(USER_ROUTE_SCOPE)) == 1
    assert len(target.repository.list_local_revisions(USER_ROUTE_SCOPE, local_id)) == 1

    receipt_path = target.store.receipt_root / "teach-principal.json"
    receipt_path.unlink()
    target.store.json_store.write_json(
        target.store.command_status_root / "teach-principal.json",
        {"command_id": "teach-principal", "phase": "stale"},
    )
    restarted = harness(tmp_path / "identity")
    assert restarted.service.submit(authenticated, intent) == receipt
    assert restarted.store.json_store.read_json(receipt_path, None) == receipt
    assert not (restarted.store.command_status_root / "teach-principal.json").exists()
    assert list(restarted.store.command_outbox.glob("teach-principal-*.json")) == []
    with pytest.raises(UserDistillationConflict, match="owner_command_id_conflict"):
        restarted.service.submit(principal("gz1271", "other-endpoint"), intent)


def test_policy_matrix_and_canonical_forwarding_use_separate_principal(tmp_path: Path) -> None:
    port = RecordingCentralPort()
    disabled = harness(
        tmp_path / "route-off",
        policies=LocalPolicies(
            route_enabled=False,
            upload_enabled=False,
            team_broker_enabled=False,
            distill_enabled=False,
        ),
        central_port=port,
    )
    authenticated = principal()
    blocked = teach(disabled, authenticated, "blocked-teach", anchor="blocked anchor")
    assert blocked["outcome"] == "rejected"
    assert blocked["reason"] == "route_disabled_for_expansive_owner_operation"

    with pytest.raises(ValueError, match="invalid_owner_command_operation"):
        disabled.service.submit(
            authenticated,
            {
                "command_id": "removed-share",
                "operation": "share",
                "target_resource_ref": canonical_ref(),
                "created_at": FIXED_TIME,
            },
        )

    allowed_commands = [
        {
            "command_id": "allowed-review",
            "operation": "review",
            "target_resource_ref": canonical_ref(),
        },
        {
            "command_id": "allowed-revoke",
            "operation": "revoke",
            "target_resource_ref": canonical_ref(),
            "expected_revision": 1,
            "expected_content_hash": sha256_text("canonical"),
            "expected_head_generation": 1,
            "expected_lifecycle_epoch": 1,
        },
        {
            "command_id": "allowed-delete",
            "operation": "delete",
            "target_resource_ref": canonical_ref(),
            "expected_revision": 1,
            "expected_content_hash": sha256_text("canonical"),
            "expected_head_generation": 1,
            "expected_lifecycle_epoch": 1,
        },
    ]
    for value in allowed_commands:
        result = disabled.service.submit(authenticated, {**value, "created_at": FIXED_TIME})
        assert result["outcome"] == "completed"

    assert [call[1]["operation"] for call in port.calls] == ["review", "revoke", "delete"]
    assert all(call[0] == authenticated for call in port.calls)
    assert all("owner_user_id" not in call[1] and "endpoint_id" not in call[1] for call in port.calls)

    distill_off = harness(tmp_path / "distill-off")
    assert teach(distill_off, authenticated, "explicit-teach", anchor="explicit anchor")["outcome"] == "completed"

    with pytest.raises(ValueError, match="invalid_owner_command_operation"):
        disabled.service.submit(
            authenticated,
            {
                "command_id": "removed-unshare",
                "operation": "unshare",
                "target_resource_ref": canonical_ref(),
                "created_at": FIXED_TIME,
            },
        )


@pytest.mark.parametrize(
    ("case_id", "operation", "mutate", "error"),
    [
        (
            "bind-missing-strategy",
            "bind_component",
            lambda value: value.pop("content_strategy"),
            "component_control_field_required:content_strategy",
        ),
        (
            "bind-grant-field",
            "bind_component",
            lambda value: value.update({"access_action": "grant"}),
            "component_control_field_invalid:access_action",
        ),
        (
            "grant-missing-action",
            "grant_component_access",
            lambda value: value.pop("access_action"),
            "component_access_action_required",
        ),
        (
            "grant-missing-operations",
            "grant_component_access",
            lambda value: value.pop("read_operations"),
            "component_control_field_required:read_operations",
        ),
        (
            "grant-invalid-expansion",
            "grant_component_access",
            lambda value: value.update(
                {"read_operations": ["summary", "admin"]}
            ),
            "component_access_operations_invalid",
        ),
        (
            "withdraw-grant-field",
            "withdraw",
            lambda value: value.update({"read_operations": ["full_text"]}),
            "component_control_field_invalid:read_operations",
        ),
    ],
)
def test_component_control_invalid_shapes_have_zero_local_side_effects(
    tmp_path: Path,
    case_id: str,
    operation: str,
    mutate,
    error: str,
) -> None:
    port = RecordingCentralPort()
    target = harness(tmp_path / case_id, central_port=port)
    authenticated = principal()
    common = {
        "component_ref_id": "component-a",
        "canonical_artifact_resource_id": "canonical-artifact-a",
        "canonical_artifact_view_id": "canonical-view-a",
        "canonical_artifact_view_revision": 1,
        "route_scope": USER_ROUTE_SCOPE,
        "governed_scope_ref": "scope-owner-a",
        "expected_canonical_artifact_record_revision": 1,
        "expected_full_content_digest": sha256_text("artifact-a"),
    }
    if operation == "bind_component":
        component_control = {
            **common,
            "expected_component_contract_hash": sha256_text("contract-a"),
            "content_strategy": "owner_read_through",
        }
        command_operation = operation
    elif operation == "withdraw":
        component_control = {
            **common,
            "access_action": "withdraw",
            "expected_grant_id": "grant-a",
            "expected_grant_revision": 1,
        }
        command_operation = "grant_component_access"
    else:
        component_control = {
            **common,
            "local_artifact_id": "local-artifact-a",
            "local_binding_id": "local-binding-a",
            "expected_local_artifact_record_revision": 1,
            "access_action": "grant",
            "read_operations": ["summary"],
            "expected_grant_id": "",
            "expected_grant_revision": 0,
        }
        command_operation = operation
    mutate(component_control)
    intent = {
        "command_id": f"invalid-{case_id}",
        "operation": command_operation,
        "target_resource_ref": canonical_ref("canonical-playbook"),
        "expected_revision": 1,
        "expected_content_hash": sha256_text("playbook"),
        "expected_head_generation": 1,
        "expected_lifecycle_epoch": 1,
        "scope_ref": "scope-project-a",
        "expected_acl_version": 1,
        "expected_scope_lifecycle_epoch": 1,
        "component_control": component_control,
        "created_at": FIXED_TIME,
    }

    with pytest.raises(ValueError, match=error):
        target.service.submit(authenticated, intent)
    assert target.store.get_owner_command(intent["command_id"]) is None
    assert target.artifact_registry.list_commands() == []
    assert target.repository.list_assets(USER_ROUTE_SCOPE) == []
    assert port.calls == []


def test_upload_enabled_teach_queues_owner_team_fixed_revision_proposal(tmp_path: Path) -> None:
    target = harness(
        tmp_path / "proposal",
        policies=LocalPolicies(upload_enabled=True, team_broker_enabled=True, distill_enabled=False),
    )
    authenticated = principal()
    receipt = teach(target, authenticated, "teach-upload", anchor="upload method anchor", spoof_identity=True)
    assert receipt["outcome"] == "completed"
    pending = target.outbox.list_pending()
    assert len(pending) == 1
    proposal = pending[0]
    assert proposal.owner_user_id == authenticated.user_id
    assert proposal.origin_endpoint_id == authenticated.endpoint_id
    assert proposal.governance_run_id
    owner_scope = target.directory.resolve_owner_team_handbook_scope(authenticated)
    assert proposal.route_payload["acl_partition"] == {
        "kind": "project",
        "scope_ref": owner_scope.scope_ref,
        "acl_version": owner_scope.acl_version,
        "lifecycle_epoch": owner_scope.lifecycle_epoch,
        "access_principals": [],
    }
    scope_application = proposal.route_payload["manifest"][
        "governed_scope_applications"
    ][0]
    scope_attestation = proposal.route_payload[
        "scope_application_attestations"
    ][0]
    assert scope_application["scope_ref"] == owner_scope.scope_ref
    assert scope_application["transfer_basis"] == "route_team_publication"
    assert scope_attestation["scope_ref"] == owner_scope.scope_ref
    assert scope_attestation["expected_acl_version"] == owner_scope.acl_version
    assert scope_attestation["observed_scope_lifecycle_epoch"] == (
        owner_scope.lifecycle_epoch
    )
    revision = target.repository.read_local_revision(
        USER_ROUTE_SCOPE,
        proposal.local_resource_id,
        proposal.local_revision,
        proposal.local_content_hash,
    )
    assert revision is not None
    assert revision.content == proposal.proposed_content_body


def test_correct_owner_text_uses_schema_draft_llm_and_preserves_identity(tmp_path: Path) -> None:
    llm_calls: list[tuple[str, dict[str, Any], int]] = []

    def draft_llm(
        task: str,
        payload: dict[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        llm_calls.append((task, payload, max_completion_tokens))
        draft = card_input("stable method identity", "LLM 修订")
        draft["content_body"] = (
            "# Unity 低缺陷架构方法（LLM 修订）\n\n"
            "## 步骤\n新的方法会先做横向与纵向调研，再进入分层验证。\n\n"
            "## 质量门\n逐层验证依赖和结果。\n\n"
            "## 停止条件\n核心路径通过质量门后停止扩展。\n\n"
            "## 个人归属依据\n这是该用户稳定采用的调研与验证顺序。"
        )
        return {
            "draft_card": {
                "resource_type": "user_method_playbook",
                **draft,
            }
        }

    target = harness(
        tmp_path / "correct",
        llm=UserDistillationLLM(draft_llm),
    )
    authenticated = principal()
    taught = teach(target, authenticated, "teach-correct", anchor="stable method identity")
    local_id = taught["allocated_local_resource_id"]
    first = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    assert first is not None
    original_identity = target.repository.get_asset(USER_ROUTE_SCOPE, local_id).manifest["candidate_identity"]

    correction = exact_local_intent(target, local_id, "correct-owner-text", "correct")
    correction["structured_patch_or_owner_text"] = "新的方法会先做横向与纵向调研，再进入分层验证。"
    corrected = target.service.submit(authenticated, correction)
    assert corrected["outcome"] == "completed"
    second = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    assert second is not None and second.local_revision == 2
    assert "横向与纵向调研" in second.content
    assert target.repository.get_asset(USER_ROUTE_SCOPE, local_id).manifest["candidate_identity"] == original_identity
    assert len(llm_calls) == 1
    assert llm_calls[0][0] == "explicit_owner_knowledge_draft.v1"
    assert llm_calls[0][1]["owner_text"] == correction["structured_patch_or_owner_text"]
    assert llm_calls[0][1]["base_card"]["candidate_identity"] == original_identity
    assert llm_calls[0][2] == 4_000
    reservations = target.store.list_explicit_owner_calls("correct-owner-text")
    assert len(reservations) == 1
    assert reservations[0]["state"] == "succeeded"

    stale = dict(correction)
    stale["command_id"] = "stale-correct"
    assert target.service.submit(authenticated, stale)["outcome"] == "review_required"
    assert len(llm_calls) == 1
    assert len(target.repository.list_local_revisions(USER_ROUTE_SCOPE, local_id)) == 2

    identity_change = exact_local_intent(target, local_id, "change-identity", "correct")
    identity_change["draft_card"] = {"candidate_identity": "sense-forged"}
    rejected = target.service.submit(authenticated, identity_change)
    assert rejected["outcome"] == "rejected"
    assert rejected["reason"] == "correct_cannot_change_candidate_identity"
    assert len(target.repository.list_local_revisions(USER_ROUTE_SCOPE, local_id)) == 2


def test_owner_text_teach_uses_validated_llm_draft_and_structured_teach_does_not(
    tmp_path: Path,
) -> None:
    calls: list[dict[str, Any]] = []

    def draft_llm(
        task: str,
        payload: dict[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert task == "explicit_owner_knowledge_draft.v1"
        assert max_completion_tokens == 4_000
        calls.append(payload)
        return {
            "draft_card": {
                "resource_type": "user_method_playbook",
                **card_input("owner explained architecture", "自然语言"),
            }
        }

    target = harness(tmp_path / "teach-owner-text", llm=UserDistillationLLM(draft_llm))
    authenticated = principal()
    owner_text = "我做 Unity 架构时会先横纵调研，再分层并设置质量门。"
    result = target.service.submit(
        authenticated,
        {
            "command_id": "owner-text-teach",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "structured_patch_or_owner_text": owner_text,
            "created_at": FIXED_TIME,
        },
    )
    assert result["outcome"] == "completed"
    assert len(calls) == 1
    assert calls[0]["owner_text"] == owner_text
    assert calls[0]["operation_id"].startswith("explicit-owner-call_")
    assert target.store.list_explicit_owner_calls("owner-text-teach")[0]["state"] == "succeeded"

    structured = teach(
        target,
        authenticated,
        "structured-teach-no-llm",
        anchor="structured exact method",
    )
    assert structured["outcome"] == "completed"
    assert len(calls) == 1
    assert target.store.list_explicit_owner_calls("structured-teach-no-llm") == []


def test_owner_text_unavailable_or_invalid_stays_durable_pending_draft(
    tmp_path: Path,
) -> None:
    authenticated = principal()
    unavailable = harness(tmp_path / "unavailable")
    owner_text = "这段正文必须保留，等 LLM 恢复后再生成完整方法卡。"
    pending = unavailable.service.submit(
        authenticated,
        {
            "command_id": "pending-owner-text",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "structured_patch_or_owner_text": owner_text,
            "created_at": FIXED_TIME,
        },
    )
    assert pending["phase"] == "pending_draft"
    assert pending["reason"] == "explicit_owner_draft_llm_unavailable"
    assert pending["owner_text_retained"] is True
    assert "outcome" not in pending
    stored = unavailable.store.get_owner_command("pending-owner-text")
    assert owner_text in stored["payload"]["structured_patch_or_owner_text"]
    assert unavailable.repository.list_assets(USER_ROUTE_SCOPE) == []
    unavailable_reservation = unavailable.store.list_explicit_owner_calls(
        "pending-owner-text"
    )[0]
    assert unavailable_reservation["state"] == "unknown"
    assert (
        unavailable_reservation["actual_output_tokens"]
        == unavailable_reservation["reserved_output_tokens"]
    )
    for audit_path in (
        unavailable.paths.logs / "audit.jsonl",
        unavailable.paths.logs / "user-distillation-events.jsonl",
    ):
        assert not audit_path.exists() or owner_text not in audit_path.read_text(encoding="utf-8")

    invalid = harness(
        tmp_path / "invalid",
        llm=UserDistillationLLM(
            lambda _task, _payload, _max_completion_tokens: {
                "draft_card": {
                    "resource_type": "user_method_playbook",
                    "title": "不完整卡",
                }
            }
        ),
    )
    invalid_result = invalid.service.submit(
        authenticated,
        {
            "command_id": "invalid-owner-draft",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "structured_patch_or_owner_text": "请把这个方法整理成完整卡片。",
            "created_at": FIXED_TIME,
        },
    )
    assert invalid_result["phase"] == "pending_draft"
    assert invalid_result["reason"] == "explicit_owner_draft_schema_invalid"
    assert invalid.repository.list_assets(USER_ROUTE_SCOPE) == []
    assert invalid.store.list_explicit_owner_calls("invalid-owner-draft")[0]["state"] == "failed"


def test_explicit_owner_budget_is_eight_and_independent_from_automatic_history(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LLM_BUDGET_ENABLED", "true")
    provider_calls: list[str] = []

    def draft_provider(
        _task: str,
        payload: dict[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert max_completion_tokens == 4_000
        provider_calls.append(str(payload["command_id"]))
        return {
            "draft_card": {
                "resource_type": "user_method_playbook",
                **card_input(
                    f"anchor {payload['command_id']}",
                    payload["command_id"],
                ),
            }
        }

    target = harness(
        tmp_path / "explicit-budget",
        llm=UserDistillationLLM(draft_provider),
    )
    authenticated = principal()
    assert reserved_explicit_owner_calls_per_day() == 8

    # Exhaust the independent automatic-history lane first.
    for index in range(3):
        reservation_id = f"automatic-{index}"
        target.store.reserve_budget(
            authenticated.user_id,
            "automatic_history",
            reservation_id,
            f"automatic-cycle-{index}",
            10,
            10,
            max_calls_per_day=3,
            max_input_tokens_per_day=100,
            max_output_tokens_per_day=100,
            max_calls_per_cycle=1,
            max_input_tokens_per_cycle=10,
            max_output_tokens_per_cycle=10,
        )
        target.store.settle_budget(reservation_id, 10, 10)

    for index in range(8):
        result = target.service.submit(
            authenticated,
            {
                "command_id": f"explicit-{index}",
                "operation": "teach",
                "requested_resource_type": "user_method_playbook",
                "structured_patch_or_owner_text": f"第 {index} 个显式方法。",
                "created_at": FIXED_TIME,
            },
        )
        assert result["outcome"] == "completed"
    exhausted = target.service.submit(
        authenticated,
        {
            "command_id": "explicit-over-limit",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "structured_patch_or_owner_text": "第九个显式方法。",
            "created_at": FIXED_TIME,
        },
    )
    assert exhausted["phase"] == "pending_draft"
    assert exhausted["reason"] == "explicit_owner_draft_budget_exhausted"
    assert len(provider_calls) == 8
    assert len(target.store.list_explicit_owner_calls()) == 8
    assert all(
        item["reserved_input_tokens"] > 0
        and item["reserved_output_tokens"] == 4_000
        and item["actual_input_tokens"] > 0
        and item["actual_output_tokens"] > 0
        for item in target.store.list_explicit_owner_calls()
    )


@pytest.mark.parametrize(
    ("limit_name", "limit_value"),
    [
        (
            "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_DAILY_INPUT_TOKENS",
            "1",
        ),
        (
            "SHARED_CONTEXT_USER_DISTILLATION_EXPLICIT_OWNER_DAILY_OUTPUT_TOKENS",
            "3999",
        ),
    ],
)
def test_explicit_owner_token_budget_exhaustion_never_calls_provider(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    limit_name: str,
    limit_value: str,
) -> None:
    monkeypatch.setenv("SHARED_CONTEXT_LLM_BUDGET_ENABLED", "true")
    provider_calls = 0

    def provider(
        _task: str,
        _payload: dict[str, Any],
        _max_completion_tokens: int,
    ) -> dict[str, Any]:
        nonlocal provider_calls
        provider_calls += 1
        raise AssertionError("provider must not run after preflight budget rejection")

    monkeypatch.setenv(limit_name, limit_value)
    target = harness(
        tmp_path / limit_name,
        llm=UserDistillationLLM(provider),
    )
    result = target.service.submit(
        principal(),
        {
            "command_id": "explicit-token-budget-exhausted",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "structured_patch_or_owner_text": "请整理这个工作方法。",
            "created_at": FIXED_TIME,
        },
    )

    assert result["phase"] == "pending_draft"
    assert result["reason"] == "explicit_owner_draft_budget_exhausted"
    assert provider_calls == 0
    assert target.store.list_explicit_owner_calls() == []


def test_owner_draft_crash_replay_reuses_effect_and_single_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def draft_llm(
        _task: str,
        payload: dict[str, Any],
        max_completion_tokens: int,
    ) -> dict[str, Any]:
        assert max_completion_tokens == 4_000
        calls.append(payload["operation_id"])
        return {
            "draft_card": {
                "resource_type": "user_method_playbook",
                **card_input("crash replay method", "重放"),
            }
        }

    target = harness(tmp_path / "crash-replay", llm=UserDistillationLLM(draft_llm))
    authenticated = principal()
    original_settle = target.store.settle_explicit_owner_call
    failed_once = False

    def fail_after_effect(
        reservation_id: str,
        state: str,
        actual_input_tokens: int,
        actual_output_tokens: int,
        failure_reason: str = "",
    ) -> None:
        nonlocal failed_once
        if state == "succeeded" and not failed_once:
            failed_once = True
            raise OSError("crash_after_draft_effect")
        original_settle(
            reservation_id,
            state,
            actual_input_tokens,
            actual_output_tokens,
            failure_reason,
        )

    monkeypatch.setattr(target.store, "settle_explicit_owner_call", fail_after_effect)
    intent = {
        "command_id": "owner-draft-crash",
        "operation": "teach",
        "requested_resource_type": "user_method_playbook",
        "structured_patch_or_owner_text": "请整理这个可复用方法。",
        "created_at": FIXED_TIME,
    }
    interrupted = target.service.submit(authenticated, intent)
    assert interrupted["phase"] == "retryable"
    assert len(calls) == 1
    assert target.store.list_explicit_owner_calls("owner-draft-crash")[0]["state"] == "inflight"

    monkeypatch.setattr(target.store, "settle_explicit_owner_call", original_settle)
    completed = target.service.retry(authenticated, "owner-draft-crash")
    assert completed["outcome"] == "completed"
    assert len(calls) == 1
    reservations = target.store.list_explicit_owner_calls("owner-draft-crash")
    assert len(reservations) == 1
    assert reservations[0]["state"] == "succeeded"


def test_bind_component_publishes_route1_only_artifact_then_updates_canonical_and_local_playbook(
    tmp_path: Path,
) -> None:
    authenticated = principal()
    component_ref_id = "component-learning-plan"
    component_slot = {
        "component_ref_id": component_ref_id,
        "step_key": "plan",
        "component_slot_key": "learning-plan",
        "component_role": "学习计划模板",
        "component_kind": "template",
        "requiredness": "required",
        "purpose": "形成可执行学习计划",
        "input_contract": "技术主题",
        "output_contract": "学习计划",
        "quality_contract": "覆盖实践与复盘",
        "substitution_contract": "可替换为满足同一契约的模板",
    }
    central_state: dict[str, Any] = {}

    def central_handler(
        _principal: AuthenticatedPrincipal,
        intent: dict[str, Any],
        _retrying: bool,
    ) -> dict[str, Any]:
        control = dict(intent["component_control"])
        assert "local_artifact_id" not in control
        assert "local_binding_id" not in control
        bound = bind_canonical_component(
            central_state["canonical_components"],
            component_ref_id=component_ref_id,
            expected_contract_hash=control[
                "expected_component_contract_hash"
            ],
            canonical_artifact_resource_id=control[
                "canonical_artifact_resource_id"
            ],
            canonical_artifact_view_id=control[
                "canonical_artifact_view_id"
            ],
            canonical_artifact_view_revision=control[
                "canonical_artifact_view_revision"
            ],
            route_scope=control["route_scope"],
            governed_scope_ref=control["governed_scope_ref"],
            expected_canonical_artifact_record_revision=control[
                "expected_canonical_artifact_record_revision"
            ],
            expected_full_content_digest=control[
                "expected_full_content_digest"
            ],
            content_strategy=control["content_strategy"],
        )
        content = replace_method_component_section(
            central_state["base_content"],
            bound,
        )
        content_hash = sha256_text(content)
        generated = {
            "proposal_id": "component-bind-proposal",
            "proposal_payload_hash": sha256_text("component-bind-proposal"),
            "route_scope": USER_ROUTE_SCOPE,
            "owner_user_id": "gz1270",
            "origin_endpoint_id": "endpoint-a",
                "local_resource_id": central_state["local_resource_id"],
            "local_revision": 2,
            "local_content_hash": content_hash,
            "outcome": "completed",
            "engine_action": "create_revision",
            "route_decision_code": "owner_component_bind",
            "binding_action": "bound",
            "canonical_resource_id": "canonical-playbook",
            "accepted_canonical_revision": 2,
            "accepted_canonical_content_hash": content_hash,
            "input_base_revision": 1,
            "input_base_content_hash": intent["expected_content_hash"],
            "actual_committed_parent": 1,
            "reason": "owner_bound_exact_method_component",
            "receipt_cursor": 2,
            "completed_at": FIXED_TIME,
        }
        artifact_control = {
            "operation": "bind_component",
            "canonical_resource_id": "canonical-playbook",
            "component_ref_id": component_ref_id,
            "canonical_artifact_resource_id": control[
                "canonical_artifact_resource_id"
            ],
            "expected_canonical_artifact_record_revision": control[
                "expected_canonical_artifact_record_revision"
            ],
            "expected_full_content_digest": control[
                "expected_full_content_digest"
            ],
            "applied_revision": 2,
            "applied_content_hash": content_hash,
            "change_feed_cursor": 2,
            "generated_receipt": generated,
        }
        return {
            "command_id": intent["command_id"],
            "outcome": "completed",
            "reason": "artifact_control_applied",
            "artifact_receipt": artifact_control,
            "applied_revision": 2,
            "applied_content_hash": content_hash,
        }

    port = ScriptedCentralPort(central_handler)
    target = harness(
        tmp_path / "component-bind",
        policies=LocalPolicies(
            upload_enabled=True,
            team_broker_enabled=True,
            workspace_index_enabled=True,
            artifact_index_enabled=True,
            owner_read_through_enabled=True,
            distill_enabled=False,
        ),
        central_port=port,
    )
    draft = card_input("component binding method")
    draft["method_components"] = [component_slot]
    taught = target.service.submit(
        authenticated,
        {
            "command_id": "teach-component-playbook",
            "operation": "teach",
            "requested_resource_type": "user_method_playbook",
            "draft_card": draft,
            "created_at": FIXED_TIME,
        },
    )
    local_playbook_id = taught["allocated_local_resource_id"]
    playbook_head = target.repository.read_local_head(
        USER_ROUTE_SCOPE,
        local_playbook_id,
    )
    assert playbook_head is not None
    target.repository.apply_receipt_binding(
        local_playbook_id,
        GeneratedProposalReceipt(
            proposal_id="initial-playbook-proposal",
            proposal_payload_hash=sha256_text("initial-playbook-proposal"),
            route_scope=USER_ROUTE_SCOPE,
            outcome="completed",
            engine_action="create_revision",
            route_decision_code="new",
            binding_action="created",
            owner_user_id=authenticated.user_id,
            origin_endpoint_id=authenticated.endpoint_id,
            local_resource_id=local_playbook_id,
            local_revision=playbook_head.local_revision,
            local_content_hash=playbook_head.local_content_hash,
            canonical_resource_id="canonical-playbook",
            accepted_canonical_revision=1,
            accepted_canonical_content_hash=playbook_head.local_content_hash,
            receipt_cursor=1,
            completed_at=FIXED_TIME,
        ),
    )
    playbook_asset = target.repository.get_asset(
        USER_ROUTE_SCOPE,
        local_playbook_id,
    )
    assert playbook_asset is not None
    canonical_components = canonical_safe_method_component_refs(
        playbook_asset.manifest["method_components"]
    )
    central_state.update(
        {
            "canonical_components": canonical_components,
            "base_content": playbook_head.content,
            "local_resource_id": local_playbook_id,
        }
    )
    component_path = tmp_path / "learning-plan.md"
    component_path.write_text("# Learning Plan\n", encoding="utf-8")
    artifact_handle = target.artifact_registry.resolve_or_register(
        ArtifactObservation(
            ArtifactPrincipal(authenticated.user_id, authenticated.endpoint_id),
            "workspace_file",
            "repo:component-test",
            str(component_path),
            "learning-plan.md",
        ),
        stable_full_file_version(component_path),
        ArtifactRouteClaim(
            "project_context_assets",
            "project_reference",
            {},
        ),
    )
    bind_intent = {
        "command_id": "bind-route1-only-component",
        "operation": "bind_component",
        "target_resource_ref": canonical_ref("canonical-playbook"),
        "expected_revision": 1,
        "expected_content_hash": playbook_head.local_content_hash,
        "expected_head_generation": 1,
        "expected_lifecycle_epoch": 1,
        "component_control": {
            "component_ref_id": component_ref_id,
            "expected_component_contract_hash": (
                canonical_component_contract_hash(canonical_components[0])
            ),
            "local_artifact_id": artifact_handle.local_artifact_id,
            "local_binding_id": artifact_handle.binding_id,
            "expected_local_artifact_record_revision": (
                artifact_handle.record_revision
            ),
            "expected_full_content_digest": (
                artifact_handle.full_content_digest
            ),
            "content_strategy": "owner_read_through",
        },
        "created_at": FIXED_TIME,
    }
    pending = target.service.submit(authenticated, bind_intent)
    assert pending["phase"] == "queued"
    assert pending["reason"] == "component_artifact_manifest_pending"
    assert port.submit_count == 0
    artifact_commands = target.artifact_registry.list_commands()
    publish = next(
        item
        for item in artifact_commands
        if item["operation"] == "publish_manifest"
        and item["local_artifact_id"] == artifact_handle.local_artifact_id
    )
    assert set(publish["payload"]["manifest"]["route_claims"]) == {
        USER_ROUTE_SCOPE,
    }
    serialized_publish = canonical_json(publish["payload"])
    assert str(component_path.resolve()) not in serialized_publish
    assert "locator" not in serialized_publish
    target.artifact_registry.apply_terminal_receipt(
        {
            "command_id": publish["command_id"],
            "command_payload_hash": publish["command_payload_hash"],
            "terminal_status": "completed",
            "action": "create",
            "canonical_resource_id": "canonical-component",
            "canonical_view_id": "canonical-user-component-view",
            "accepted_canonical_view_revision": 1,
            "artifact_view_id": publish["payload"]["artifact_view_id"],
            "accepted_artifact_view_revision": publish["payload"][
                "artifact_view_revision"
            ],
            "route_scope": USER_ROUTE_SCOPE,
            "view_scope_ref": publish["payload"]["view_scope_ref"],
            "accepted_canonical_record_revision": 1,
            "accepted_full_content_digest": artifact_handle.full_content_digest,
            "source_binding_id": "source-binding-component",
            "binding_revision": 1,
            "read_grant_id": "agrant-route1-only-component",
            "read_grant_revision": 1,
            "read_grant_scope_ref": publish["payload"]["view_scope_ref"],
            "local_artifact_id": artifact_handle.local_artifact_id,
            "local_binding_id": artifact_handle.binding_id,
            "accepted_local_record_revision": artifact_handle.record_revision + 1,
            "binding_action": "created",
            "change_cursor": 1,
            "completed_at": FIXED_TIME,
        }
    )
    reconciled = target.service.reconcile_pending(authenticated)
    assert reconciled["resumed_count"] == 1
    completed = target.store.get_owner_command(
        "bind-route1-only-component"
    )["receipt"]
    assert completed["outcome"] == "completed"
    assert completed["local_playbook_mirrors"]["updated_count"] == 1
    assert port.submit_count == 1
    central_intent = port.intents["bind-route1-only-component"]
    assert central_intent["component_control"][
        "canonical_artifact_resource_id"
    ] == "canonical-component"
    local_head_after = target.repository.read_local_head(
        USER_ROUTE_SCOPE,
        local_playbook_id,
    )
    assert local_head_after is not None
    assert local_head_after.local_revision == 2
    assert local_head_after.local_content_hash == completed[
        "applied_content_hash"
    ]
    assert "canonical-component" not in local_head_after.content
    assert artifact_handle.full_content_digest not in local_head_after.content
    mirrored_asset = target.repository.get_asset(
        USER_ROUTE_SCOPE,
        local_playbook_id,
    )
    assert mirrored_asset is not None
    assert mirrored_asset.manifest["problem_types"] == [
        "architecture_quality"
    ]
    assert mirrored_asset.manifest["question_types"] == ["apply_method"]
    assert mirrored_asset.manifest["claim_basis"] == (
        "explicit_owner_statement"
    )
    artifact_record = target.artifact_registry.get_record(
        artifact_handle.local_artifact_id
    )
    assert artifact_record is not None
    user_claim = artifact_record["route_claims"][USER_ROUTE_SCOPE]
    assert user_claim["claim_type"] == "method_component_ref"
    assert "component_ref_id" not in user_claim["metadata"]
    assert target.service.submit(authenticated, bind_intent) == completed
    assert len(
        target.repository.list_local_revisions(
            USER_ROUTE_SCOPE,
            local_playbook_id,
        )
    ) == 2


def test_component_grant_is_prepared_then_activated_and_withdraws_central_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    authenticated = principal()
    target_ref = canonical_ref("canonical-playbook")
    state: dict[str, Any] = {"grant_submitted": False, "withdraw_central": False}

    def central_handler(
        _principal: AuthenticatedPrincipal,
        intent: dict[str, Any],
        retrying: bool,
    ) -> dict[str, Any]:
        control = dict(intent["component_control"])
        action = str(control["access_action"])
        if action == "grant" and not retrying:
            proof = dict(control["initiating_endpoint_installation"])
            assert proof["installation_state"] == "prepared"
            assert proof["installation_proof_digest"].startswith("sha256:")
            state["grant_submitted"] = True
            return {
                "command_id": intent["command_id"],
                "phase": "queued",
                "reason": "central_grant_queued",
            }
        grant_id = (
            str(control.get("expected_grant_id", ""))
            if action == "withdraw"
            else str(control["initiating_endpoint_installation"]["grant_id"])
        )
        grant_revision = (
            int(control.get("expected_grant_revision", 0) or 0) + 1
            if action == "withdraw"
            else int(
                control["initiating_endpoint_installation"][
                    "grant_revision"
                ]
            )
        )
        if action == "withdraw":
            state["withdraw_central"] = True
        nested = {
            "command_id": "nested-artifact-command",
            "command_payload_hash": sha256_text(
                f"{action}:{grant_id}:{grant_revision}"
            ),
            "terminal_status": "completed",
            "action": (
                "grant_read_access"
                if action == "grant"
                else "withdraw_read_access"
            ),
            "canonical_resource_id": "canonical-component",
            "accepted_canonical_record_revision": 1,
            "accepted_full_content_digest": state["artifact_digest"],
            "grant_id": grant_id,
            "grant_revision": grant_revision,
            "scope_ref": state["scope_ref"],
            "change_cursor": grant_revision,
            "completed_at": FIXED_TIME,
        }
        artifact_control = {
            "operation": "grant_component_access",
            "access_action": action,
            "component_ref_id": "component-learning-plan",
            "artifact_receipt": nested,
            "grant_id": grant_id,
            "grant_revision": grant_revision,
            "change_feed_cursor": grant_revision,
        }
        return {
            "command_id": intent["command_id"],
            "outcome": "completed",
            "reason": "artifact_control_applied",
            "artifact_receipt": artifact_control,
            "grant_id": grant_id,
            "grant_revision": grant_revision,
            "change_feed_cursor": grant_revision,
        }

    port = ScriptedCentralPort(central_handler)
    target = harness(
        tmp_path / "component-grant",
        policies=LocalPolicies(
            upload_enabled=True,
            team_broker_enabled=True,
            workspace_index_enabled=True,
            artifact_index_enabled=True,
            owner_read_through_enabled=True,
            distill_enabled=False,
        ),
        central_port=port,
    )
    project = ProjectRecord(
        project_id="project-a",
        display_name="Project A",
        workspace_ids=["workspace-a"],
        maintainers=[ProjectMaintainer(user_id=authenticated.user_id)],
        member_user_ids=[authenticated.user_id],
        created_by=authenticated.user_id,
        governance_state="public",
        access_principals=[f"team:{authenticated.team_id}"],
    )
    project_scope = GovernedScopeProjector(
        target.directory
    ).project_project_record(project)
    state["scope_ref"] = project_scope.scope_ref
    component_path = tmp_path / "component-grant.md"
    component_path.write_text("# Component\n", encoding="utf-8")
    artifact_handle = target.artifact_registry.resolve_or_register(
        ArtifactObservation(
            ArtifactPrincipal(authenticated.user_id, authenticated.endpoint_id),
            "workspace_file",
            "repo:grant-test",
            str(component_path),
            "component-grant.md",
        ),
        stable_full_file_version(component_path),
        ArtifactRouteClaim(
            USER_ROUTE_SCOPE,
            "method_component_ref",
            {"content_strategy": "owner_read_through"},
        ),
    )
    owner_scope = target.directory.resolve_owner_private_scope(authenticated)
    route_view = target.artifact_registry.upsert_route_view(
        artifact_handle,
        ArtifactRouteView(
            USER_ROUTE_SCOPE,
            owner_scope.scope_ref,
            {
                "resource_id": artifact_handle.local_artifact_id,
                "resource_type": "template",
                "title": "Method component",
                "route_claims": {
                    USER_ROUTE_SCOPE: {"claim_type": "method_component_ref"}
                },
                "source": {
                    "metadata": {
                        "identity_kind": "local_artifact",
                        "local_artifact_id": artifact_handle.local_artifact_id,
                    }
                },
                "access": {
                    "discover": [f"user:{authenticated.user_id}"],
                    "read": [f"user:{authenticated.user_id}"],
                },
            },
        ),
    )
    publish = target.artifact_registry.enqueue_command(
        artifact_handle,
        "publish_manifest",
        ArtifactPrincipal(authenticated.user_id, authenticated.endpoint_id),
        {
            "bytes_hashed": component_path.stat().st_size,
            "file_size": component_path.stat().st_size,
            "visibility": "private",
            "scope_ref": "",
            "canonical_key": "component-grant-test",
            "manifest": {
                "resource_type": "template",
                "title": "Method component",
                "route_claims": {
                    USER_ROUTE_SCOPE: {"claim_type": "method_component_ref"}
                },
                "does_not_include_raw_text": True,
            },
            "read_operations": ["summary", "search", "line_range", "full_text"],
            "read_principals": [authenticated.user_id],
            "read_scopes": [owner_scope.scope_ref],
            "acl_version": owner_scope.acl_version,
            "scope_lifecycle_epoch": owner_scope.lifecycle_epoch,
            "artifact_view_id": route_view["artifact_view_id"],
            "artifact_view_revision": route_view["view_revision"],
            "route_scope": USER_ROUTE_SCOPE,
            "view_scope_ref": owner_scope.scope_ref,
        },
    )
    target.artifact_registry.apply_terminal_receipt(
        {
            "command_id": publish.command_id,
            "command_payload_hash": publish.command_payload_hash,
            "terminal_status": "completed",
            "action": "create",
            "canonical_resource_id": "canonical-component",
            "canonical_view_id": "canonical-user-component-view",
            "accepted_canonical_view_revision": 1,
            "artifact_view_id": target.artifact_registry.get_command(
                publish.command_id
            )["payload"]["artifact_view_id"],
            "accepted_artifact_view_revision": route_view["view_revision"],
            "route_scope": USER_ROUTE_SCOPE,
            "view_scope_ref": owner_scope.scope_ref,
            "accepted_canonical_record_revision": 1,
            "accepted_full_content_digest": artifact_handle.full_content_digest,
            "source_binding_id": "source-binding-component",
            "binding_revision": 1,
            "read_grant_id": "agrant-component-owner",
            "read_grant_revision": 1,
            "read_grant_scope_ref": owner_scope.scope_ref,
            "local_artifact_id": artifact_handle.local_artifact_id,
            "local_binding_id": artifact_handle.binding_id,
            "accepted_local_record_revision": artifact_handle.record_revision,
            "binding_action": "created",
            "change_cursor": 1,
            "completed_at": FIXED_TIME,
        }
    )
    state["artifact_digest"] = artifact_handle.full_content_digest
    grant_id = artifact_read_grant_id(
        authenticated.user_id,
        "canonical-component",
        "canonical-user-component-view",
        project_scope.scope_ref,
    )
    component_control = {
        "component_ref_id": "component-learning-plan",
        "canonical_artifact_resource_id": "canonical-component",
        "canonical_artifact_view_id": "canonical-user-component-view",
        "canonical_artifact_view_revision": 1,
        "route_scope": USER_ROUTE_SCOPE,
        "governed_scope_ref": owner_scope.scope_ref,
        "local_artifact_id": artifact_handle.local_artifact_id,
        "local_binding_id": artifact_handle.binding_id,
        "expected_local_artifact_record_revision": artifact_handle.record_revision,
        "expected_canonical_artifact_record_revision": 1,
        "expected_full_content_digest": artifact_handle.full_content_digest,
        "access_action": "grant",
        "read_operations": ["summary", "full_text"],
        "expected_grant_id": "",
        "expected_grant_revision": 0,
    }
    grant_intent = {
        "command_id": "grant-component-project-a",
        "operation": "grant_component_access",
        "target_resource_ref": target_ref,
        "expected_revision": 2,
        "expected_content_hash": sha256_text("bound-playbook"),
        "expected_head_generation": 2,
        "expected_lifecycle_epoch": 1,
        "scope_ref": project_scope.scope_ref,
        "expected_acl_version": project_scope.acl_version,
        "expected_scope_lifecycle_epoch": project_scope.lifecycle_epoch,
        "component_control": component_control,
        "created_at": FIXED_TIME,
    }
    pending = target.service.submit(authenticated, grant_intent)
    assert pending["phase"] == "queued"
    assert state["grant_submitted"] is True
    before_central_completion = target.artifact_registry.authorize_read(
        artifact_handle.local_artifact_id,
        "full_text",
        project_scope.scope_ref,
        project_scope.acl_version,
        project_scope.lifecycle_epoch,
        grant_id,
        1,
        canonical_resource_id="canonical-component",
        canonical_view_id="canonical-user-component-view",
        canonical_view_revision=1,
        artifact_view_id=route_view["artifact_view_id"],
        artifact_view_revision=route_view["view_revision"],
        route_scope=USER_ROUTE_SCOPE,
        governed_scope_ref=owner_scope.scope_ref,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    assert before_central_completion.allowed is False
    granted = target.service.retry(authenticated, grant_intent["command_id"])
    assert granted["outcome"] == "completed"
    assert granted["local_scope_grant"]["installation_state"] == "active"
    after_central_completion = target.artifact_registry.authorize_read(
        artifact_handle.local_artifact_id,
        "full_text",
        project_scope.scope_ref,
        project_scope.acl_version,
        project_scope.lifecycle_epoch,
        grant_id,
        1,
        canonical_resource_id="canonical-component",
        canonical_view_id="canonical-user-component-view",
        canonical_view_revision=1,
        artifact_view_id=route_view["artifact_view_id"],
        artifact_view_revision=route_view["view_revision"],
        route_scope=USER_ROUTE_SCOPE,
        governed_scope_ref=owner_scope.scope_ref,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    assert after_central_completion.allowed is True
    assert port.submit_count == 1
    assert port.retry_count == 1

    target.policies.share_enabled = False
    share_disabled_grant = target.service.submit(
        authenticated,
        {
            **grant_intent,
            "command_id": "grant-component-while-share-disabled",
        },
    )
    assert share_disabled_grant["outcome"] == "rejected"
    assert share_disabled_grant["reason"] == "share_disabled"
    assert port.submit_count == 1

    target.policies.share_enabled = True
    target.policies.route_enabled = False
    route_disabled_grant = target.service.submit(
        authenticated,
        {
            **grant_intent,
            "command_id": "grant-component-while-route-disabled",
        },
    )
    assert route_disabled_grant["outcome"] == "rejected"
    assert (
        route_disabled_grant["reason"]
        == "route_disabled_for_expansive_owner_operation"
    )
    assert port.submit_count == 1

    # Turning both switches off must never strand an existing permission: the
    # contraction still runs central-first and removes the local projection.
    target.policies.share_enabled = False

    original_withdraw = target.artifact_registry.withdraw_scope_read_grant

    def assert_central_first(**kwargs: Any) -> dict[str, Any]:
        assert state["withdraw_central"] is True
        return original_withdraw(**kwargs)

    monkeypatch.setattr(
        target.artifact_registry,
        "withdraw_scope_read_grant",
        assert_central_first,
    )
    withdrawn = target.service.submit(
        authenticated,
        {
            **grant_intent,
            "command_id": "withdraw-component-project-a",
            "component_control": {
                **{
                    key: value
                    for key, value in component_control.items()
                    if key != "read_operations"
                },
                "access_action": "withdraw",
                "expected_grant_id": grant_id,
                "expected_grant_revision": 1,
            },
        },
    )
    assert withdrawn["outcome"] == "completed"
    assert withdrawn["local_scope_grant"]["installation_state"] == "withdrawn"
    denied = target.artifact_registry.authorize_read(
        artifact_handle.local_artifact_id,
        "full_text",
        project_scope.scope_ref,
        project_scope.acl_version,
        project_scope.lifecycle_epoch,
        grant_id,
        2,
        canonical_resource_id="canonical-component",
        canonical_view_id="canonical-user-component-view",
        canonical_view_revision=1,
        artifact_view_id=route_view["artifact_view_id"],
        artifact_view_revision=route_view["view_revision"],
        route_scope=USER_ROUTE_SCOPE,
        governed_scope_ref=owner_scope.scope_ref,
        workspace_index_enabled=True,
        artifact_index_enabled=True,
        owner_read_through_enabled=True,
    )
    assert denied.allowed is False

def test_reconcile_enqueues_exact_local_only_revision_after_upload_is_enabled(
    tmp_path: Path,
) -> None:
    target = harness(
        tmp_path / "local-only-upload",
        policies=LocalPolicies(
            upload_enabled=False,
            team_broker_enabled=False,
            distill_enabled=False,
        ),
    )
    authenticated = principal()
    taught = teach(
        target,
        authenticated,
        "teach-local-only-upload",
        anchor="local only upload method",
    )
    local_id = taught["allocated_local_resource_id"]
    head = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    assert head is not None
    assert target.store.get_card_control(local_id)["binding_status"] == "local_only"

    confirmed = target.service.submit(
        authenticated,
        exact_local_intent(
            target,
            local_id,
            "confirm-local-only-upload",
            "confirm",
        ),
    )
    assert confirmed["outcome"] == "completed"
    assert target.store.get_card_control(local_id)[
        "confirmation_state"
    ] == "owner_confirmed"

    target.policies.upload_enabled = True
    target.policies.team_broker_enabled = True
    reconciled = target.service.reconcile_pending(authenticated)

    assert reconciled["local_only_upload_count"] == 1
    queued = reconciled["local_only_uploads"][0]
    assert queued["local_resource_id"] == local_id
    assert queued["local_revision"] == head.local_revision
    assert queued["local_content_hash"] == head.local_content_hash
    control = target.store.get_card_control(local_id)
    assert control["binding_status"] == "pending"
    assert control["confirmation_state"] == "owner_confirmed"
    proposal = target.outbox.get(queued["proposal_id"])
    assert proposal is not None
    assert proposal.local_resource_id == local_id
    assert proposal.local_revision == head.local_revision
    assert proposal.local_content_hash == head.local_content_hash
    assert proposal.route_payload["manifest"]["confirmation_state"] == "inferred"

    replay = target.service.reconcile_pending(authenticated)
    assert replay["local_only_upload_count"] == 0
    assert len(list(target.outbox.outbox_root.glob("*.json"))) == 1


def test_reconcile_never_uploads_quality_blocked_legacy_revision(tmp_path, monkeypatch):
    target = harness(tmp_path / "held", policies=LocalPolicies(upload_enabled=False))
    authenticated = principal()
    taught = teach(target, authenticated, "local-held", anchor="legacy narrow example")
    local_id = taught["allocated_local_resource_id"]
    original = target.repository.read_local_head

    def blocked_revision(route, resource_id):
        revision = original(route, resource_id)
        revision.route_payload.pop("owner_action", None)
        revision.route_payload["manifest"]["central_publication_gate"] = {
            "version": "user_card_central_publication_gate.v1",
            "eligible": False, "reason": "judgment_needs_independent_episode",
        }
        return revision

    monkeypatch.setattr(target.repository, "read_local_head", blocked_revision)
    target.policies.upload_enabled = True
    target.policies.team_broker_enabled = True
    assert target.service.reconcile_pending(authenticated)["local_only_upload_count"] == 0
    assert target.store.get_card_control(local_id)["binding_status"] == "quality_hold"
    assert target.service.reconcile_pending(authenticated)["local_only_upload_count"] == 0
    assert not target.outbox.list_pending()


def test_component_bind_generated_receipt_has_no_missing_field_defaults(
    tmp_path: Path,
) -> None:
    target = harness(tmp_path / "component-bind-closed-receipt")
    authenticated = principal()
    base_hash = sha256_text("base")
    applied_hash = sha256_text("applied")
    command = OwnerKnowledgeCommand(
        command_id="component-bind-closed-receipt",
        command_payload_hash=sha256_text("command"),
        operation="bind_component",
        owner_user_id=authenticated.user_id,
        endpoint_id=authenticated.endpoint_id,
        target_resource_ref={
            "identity_kind": "canonical_generated_asset",
            "canonical_resource_id": "canonical-playbook",
        },
        expected_revision=1,
        expected_content_hash=base_hash,
    )
    malformed = {
        "artifact_receipt": {
            "applied_revision": 2,
            "applied_content_hash": applied_hash,
            "change_feed_cursor": 2,
            "generated_receipt": {
                "proposal_id": "proposal",
                "proposal_payload_hash": sha256_text("proposal"),
                "route_scope": USER_ROUTE_SCOPE,
                "outcome": "completed",
                "accepted_canonical_revision": 2,
                "accepted_canonical_content_hash": applied_hash,
            },
        }
    }

    with pytest.raises(
        ValueError,
        match="component_bind_generated_receipt_fields_invalid",
    ):
        target.service._apply_local_playbook_component_binding(
            command,
            authenticated,
            {},
            malformed,
        )
    assert target.repository.list_assets(USER_ROUTE_SCOPE) == []


def test_confirm_records_every_exact_revision_and_never_regresses_confirmed_head(
    tmp_path: Path,
) -> None:
    target = harness(tmp_path / "confirm")
    authenticated = principal()
    taught = teach(target, authenticated, "teach-confirm", anchor="confirm method")
    local_id = taught["allocated_local_resource_id"]
    first = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    assert first is not None
    correction = exact_local_intent(target, local_id, "correct-before-confirm", "correct")
    correction["draft_card"] = card_input("confirm method", "修订")
    assert target.service.submit(authenticated, correction)["outcome"] == "completed"
    second = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    assert second is not None and second.local_revision == 2
    before = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)

    historical_confirm = {
        "command_id": "confirm-revision-one",
        "operation": "confirm",
        "target_resource_ref": local_ref(local_id),
        "expected_revision": first.local_revision,
        "expected_content_hash": first.local_content_hash,
        "expected_head_generation": before.generation,
        "expected_lifecycle_epoch": 1,
        "created_at": FIXED_TIME,
    }
    confirmed_one = target.service.submit(authenticated, historical_confirm)
    assert confirmed_one["outcome"] == "completed"
    assert confirmed_one["revision_confirmation_state"] == "owner_confirmed"
    assert confirmed_one["confirmation_state"] == "inferred"
    after_one = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)
    assert after_one.generation == before.generation + 1
    assert after_one.latest_local_confirmed is not None
    assert after_one.latest_local_confirmed.revision == first.local_revision
    assert target.store.get_card_control(local_id)["confirmation_state"] == "inferred"
    assert target.repository.get_asset(USER_ROUTE_SCOPE, local_id).manifest["confirmation_state"] == "inferred"
    repository_one = target.repository.get_local_revision_confirmation(
        USER_ROUTE_SCOPE,
        local_id,
        first.local_revision,
        first.local_content_hash,
    )
    assert repository_one is not None
    assert repository_one["first_command_id"] == "confirm-revision-one"
    assert target.store.get_card_revision_confirmation(
        local_id,
        first.local_revision,
    )["confirmation_state"] == "owner_confirmed"

    # Command replay and a distinct command for the same revision are both
    # idempotent facts; neither spends a new head generation.
    assert target.service.submit(authenticated, historical_confirm) == confirmed_one
    confirm_one_again = {
        **historical_confirm,
        "command_id": "confirm-revision-one-again",
        "expected_head_generation": after_one.generation,
    }
    repeated_one = target.service.submit(authenticated, confirm_one_again)
    assert repeated_one["outcome"] == "completed"
    after_repeat = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)
    assert after_repeat.generation == after_one.generation
    assert after_repeat.latest_local_confirmed.revision == first.local_revision

    confirm = exact_local_intent(target, local_id, "confirm-current", "confirm")
    completed = target.service.submit(authenticated, confirm)
    assert completed["outcome"] == "completed"
    heads = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)
    assert heads.latest_local_confirmed is not None
    assert heads.latest_local_confirmed.revision == second.local_revision
    assert target.store.get_card_control(local_id)["confirmation_state"] == "owner_confirmed"
    assert target.repository.get_asset(USER_ROUTE_SCOPE, local_id).manifest[
        "confirmation_state"
    ] == "owner_confirmed"

    # Confirming revision 1 after revision 2 is already the head records no
    # rollback and never changes the current-card confirmation state.
    old_after_new = target.service.submit(
        authenticated,
        {
            **historical_confirm,
            "command_id": "confirm-old-after-new",
            "expected_head_generation": heads.generation,
        },
    )
    assert old_after_new["outcome"] == "completed"
    final_heads = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)
    assert final_heads.generation == heads.generation
    assert final_heads.latest_local_confirmed.revision == second.local_revision
    assert target.store.get_card_control(local_id)["confirmation_state"] == "owner_confirmed"
    confirmations = target.store.list_card_revision_confirmations(local_id)
    assert [item["local_revision"] for item in confirmations] == [1, 2]


def test_confirm_crash_after_effect_replays_manifest_and_terminal_receipt(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "confirm-effect-replay"
    target = harness(root)
    authenticated = principal()
    taught = teach(
        target,
        authenticated,
        "teach-confirm-effect-replay",
        anchor="confirm effect replay method",
    )
    local_id = taught["allocated_local_resource_id"]
    command = exact_local_intent(
        target,
        local_id,
        "confirm-effect-replay",
        "confirm",
    )
    expected_generation = command["expected_head_generation"]

    def crash_before_manifest(*_args: Any, **_kwargs: Any) -> None:
        committed = target.store.get_owner_command_effect(
            command["command_id"],
            "confirm_local_card",
        )
        assert committed is not None
        assert committed["command_payload_hash"] == target.store.get_owner_command(
            command["command_id"]
        )["payload_hash"]
        raise OSError("injected_crash_before_confirm_manifest")

    monkeypatch.setattr(target.repository, "update_manifest", crash_before_manifest)
    interrupted = target.service.submit(authenticated, command)

    assert interrupted["phase"] == "retryable"
    assert "injected_crash_before_confirm_manifest" in interrupted["reason"]
    committed = target.store.get_owner_command_effect(
        command["command_id"],
        "confirm_local_card",
    )
    assert committed is not None
    assert committed["result"]["applied_head_generation"] == expected_generation + 1
    assert target.repository.get_heads(USER_ROUTE_SCOPE, local_id).generation == (
        expected_generation + 1
    )
    assert target.store.get_card_control(local_id)["head_generation"] == (
        expected_generation + 1
    )
    assert target.repository.get_asset(USER_ROUTE_SCOPE, local_id).manifest[
        "confirmation_state"
    ] == "inferred"
    assert target.store.get_owner_command(command["command_id"]).get("receipt") is None

    restarted = harness(root)
    completed = restarted.service.retry(authenticated, command["command_id"])

    assert completed["outcome"] == "completed"
    assert completed["reason"] == "exact_local_revision_confirmed"
    assert completed["applied_head_generation"] == expected_generation + 1
    assert restarted.repository.get_heads(USER_ROUTE_SCOPE, local_id).generation == (
        expected_generation + 1
    )
    assert restarted.repository.get_asset(USER_ROUTE_SCOPE, local_id).manifest[
        "confirmation_state"
    ] == "owner_confirmed"
    assert restarted.store.get_owner_command(command["command_id"])["receipt"] == completed
    assert restarted.service.retry(authenticated, command["command_id"]) == completed


def attach_claim_to_card(target: SimpleNamespace, local_id: str, claim_id: str) -> None:
    asset = target.repository.get_asset(USER_ROUTE_SCOPE, local_id)
    revision = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    control = target.store.get_card_control(local_id)
    assert asset is not None and revision is not None and control is not None
    evidence_refs = list(dict.fromkeys([*asset.manifest["evidence_refs"], claim_id]))
    card = KnowledgeCardDraft(
        local_resource_id=local_id,
        owner_user_id=asset.owner_user_id,
        resource_type=asset.resource_type,
        title=asset.manifest["title"],
        summary=asset.manifest["summary"],
        work_domain=asset.manifest["work_domain"],
        candidate_anchor=asset.manifest["candidate_anchor"],
        candidate_identity=asset.manifest["candidate_identity"],
        content_body=revision.content,
        scope_applications=asset.manifest["scope_applications"],
        evidence_refs=evidence_refs,
        transferable_application_contexts=asset.manifest[
            "transferable_application_contexts"
        ],
        origin_examples=asset.manifest["origin_examples"],
        person_specific_delta=asset.manifest["person_specific_delta"],
        domain_tags=asset.manifest["domain_tags"],
        problem_types=asset.manifest["problem_types"],
        question_types=asset.manifest["question_types"],
        future_use_questions=asset.manifest["future_use_questions"],
        method_components=asset.manifest.get("method_components", []),
        confirmation_state=asset.manifest["confirmation_state"],
        maintenance_state=asset.manifest["maintenance_state"],
        lifecycle_status=asset.manifest["lifecycle_status"],
    )
    target.store.record_card_control(
        card,
        revision.local_revision,
        revision.local_content_hash,
        canonical_resource_id=str(control["canonical_resource_id"]),
        accepted_canonical_revision=int(control["accepted_canonical_revision"]),
        accepted_canonical_content_hash=str(control["accepted_canonical_content_hash"]),
        binding_status=str(control["binding_status"]),
    )


def affected_control_contract(target: SimpleNamespace, local_id: str) -> dict[str, Any]:
    control = target.store.get_card_control(local_id)
    assert control is not None
    return {
        "local_resource_id": local_id,
        "exact_local_revision": int(control["local_revision"]),
        "exact_local_content_hash": str(control["local_content_hash"]),
        "expected_local_control_revision": int(control["control_revision"]),
        "expected_local_head_generation": int(control["head_generation"]),
        "expected_local_lifecycle_epoch": int(control["lifecycle_epoch"]),
    }


def test_delete_evidence_is_multi_card_atomic_cas_and_recomputes_remaining_evidence(tmp_path: Path) -> None:
    terminal_commands: set[str] = set()

    def central_handler(
        _authenticated: AuthenticatedPrincipal,
        intent: dict[str, Any],
        retrying: bool,
    ) -> dict[str, Any]:
        command_id = str(intent["command_id"])
        if command_id == "delete-evidence-central-conflict":
            return {
                "command_id": command_id,
                "outcome": "review_required",
                "reason": "delete_evidence_canonical_head_generation_conflict",
            }
        if retrying and command_id in terminal_commands:
            return {
                "command_id": command_id,
                "outcome": "completed",
                "reason": "central_and_initiating_endpoint_purge_completed",
            }
        return {
            "command_id": command_id,
            "operation": "delete_evidence",
            "phase": "deleting",
            "central_control": "committed",
            "initiating_endpoint_purge": "pending",
        }

    central_port = ScriptedCentralPort(central_handler)
    target = harness(tmp_path / "evidence", central_port=central_port)
    authenticated = principal()
    first_receipt = teach(target, authenticated, "teach-evidence-a", anchor="method evidence a", label="A")
    second_receipt = teach(target, authenticated, "teach-evidence-b", anchor="method evidence b", label="B")
    first_id = first_receipt["allocated_local_resource_id"]
    second_id = second_receipt["allocated_local_resource_id"]
    first_control = target.store.get_card_control(first_id)
    assert first_control is not None
    first_claim = target.store.list_evidence(
        authenticated.user_id,
        target.store.evidence_subject_ref(
            owner_user_id=authenticated.user_id,
            subject_kind="candidate_anchor",
            semantic_value=first_control["candidate_anchor"],
        ),
        first_control["resource_type"],
        include_discarded=True,
    )[0]
    attach_claim_to_card(target, second_id, first_claim.claim_id)
    controls = [affected_control_contract(target, first_id), affected_control_contract(target, second_id)]
    evidence_control = target.store.get_evidence_control(authenticated.user_id, first_claim.claim_id)
    assert evidence_control is not None

    stale_controls = deepcopy(controls)
    stale_controls[1]["expected_local_control_revision"] += 1
    stale = target.service.submit(
        authenticated,
        {
            "command_id": "delete-evidence-stale",
            "operation": "delete_evidence",
            "evidence_claim_ids": [first_claim.claim_id],
            "expected_ledger_revisions": [int(evidence_control["ledger_revision"])],
            "affected_card_controls": stale_controls,
            "created_at": FIXED_TIME,
        },
    )
    assert stale["outcome"] == "review_required"
    assert target.store.get_evidence_control(authenticated.user_id, first_claim.claim_id)["payload"]["safe_summary"]
    assert len(target.store.affected_card_controls(authenticated.user_id, [first_claim.claim_id])) == 2
    assert central_port.submit_count == 0

    central_conflict = target.service.submit(
        authenticated,
        {
            "command_id": "delete-evidence-central-conflict",
            "operation": "delete_evidence",
            "evidence_claim_ids": [first_claim.claim_id],
            "expected_ledger_revisions": [
                int(evidence_control["ledger_revision"])
            ],
            "affected_card_controls": controls,
            "created_at": FIXED_TIME,
        },
    )
    assert central_conflict["outcome"] == "review_required"
    assert target.store.get_evidence_control(
        authenticated.user_id,
        first_claim.claim_id,
    )["payload"]["safe_summary"]

    deleting = target.service.submit(
        authenticated,
        {
            "command_id": "delete-evidence-valid",
            "operation": "delete_evidence",
            "evidence_claim_ids": [first_claim.claim_id],
            "expected_ledger_revisions": [int(evidence_control["ledger_revision"])],
            "affected_card_controls": controls,
            "created_at": FIXED_TIME,
        },
    )
    assert deleting["phase"] == "deleting"
    assert target.store.get_evidence_control(
        authenticated.user_id,
        first_claim.claim_id,
    )["payload"]["safe_summary"]

    target_refs = [
        {
            "identity_kind": "evidence_claim",
            "evidence_claim_id": first_claim.claim_id,
        }
    ]
    directive_digest = sha256_text(
        canonical_json(
            {
                "command_id": "delete-evidence-valid",
                "endpoint_id": authenticated.endpoint_id,
                "target_refs": target_refs,
            }
        )
    )
    ack = target.service.execute_purge_directive(
        authenticated,
        {
            "command_id": "delete-evidence-valid",
            "operation": "delete_evidence",
            "target_refs": target_refs,
            "directive_digest": directive_digest,
        },
    )
    assert target.service.verify_purge_ack(ack)
    terminal_commands.add("delete-evidence-valid")
    central_port.deletion_statuses["delete-evidence-valid"] = {
        "command_id": "delete-evidence-valid",
        "operation": "delete_evidence",
        "central_control": "committed",
        "initiating_endpoint_purge": "completed",
    }
    completed = target.service.retry(
        authenticated,
        "delete-evidence-valid",
    )
    assert completed["outcome"] == "completed"
    assert target.store.deletion_status("delete-evidence-valid")[
        "initiating_endpoint_purge"
    ] == "completed"
    deletion = completed["deletion"]
    assert deletion["affected_local_resource_ids"] == sorted([first_id, second_id])
    assert deletion["card_maintenance_states"][first_id] == "needs_refresh"
    assert deletion["card_maintenance_states"][second_id] == "clean"
    deleted_evidence = target.store.get_evidence_control(authenticated.user_id, first_claim.claim_id)
    assert deleted_evidence["payload"]["safe_summary"] == ""
    assert deleted_evidence["payload"]["claim_basis"] == ""
    assert deleted_evidence["payload"]["candidate_anchor"].startswith("deleted_anchor_")
    assert target.store.get_card_control(first_id)["maintenance_state"] == "needs_refresh"
    assert target.store.get_card_control(second_id)["maintenance_state"] == "clean"
    assert target.repository.get_asset(USER_ROUTE_SCOPE, first_id).manifest["maintenance_state"] == "needs_refresh"
    assert target.repository.get_asset(USER_ROUTE_SCOPE, second_id).manifest["maintenance_state"] == "clean"


def test_local_delete_tombstones_before_purge_and_late_writes_cannot_revive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = harness(
        tmp_path / "delete",
        policies=LocalPolicies(upload_enabled=True, team_broker_enabled=True, distill_enabled=False),
    )
    authenticated = principal()
    taught = teach(target, authenticated, "teach-delete", anchor="delete method")
    local_id = taught["allocated_local_resource_id"]
    pending = target.outbox.list_pending()
    assert len(pending) == 1
    proposal_id = pending[0].proposal_id
    control = target.store.get_card_control(local_id)
    claim = target.store.list_evidence(
        authenticated.user_id,
        target.store.evidence_subject_ref(
            owner_user_id=authenticated.user_id,
            subject_kind="candidate_anchor",
            semantic_value=control["candidate_anchor"],
        ),
        control["resource_type"],
        include_discarded=True,
    )[0]
    command = exact_local_intent(target, local_id, "delete-local", "delete")
    command["card_evidence_mode"] = "delete_unreferenced"
    stale_delete = {**command, "command_id": "delete-local-stale", "expected_content_hash": sha256_text("stale")}
    assert target.service.submit(authenticated, stale_delete)["outcome"] == "review_required"
    assert target.repository.get_tombstone(USER_ROUTE_SCOPE, local_id) is None
    assert target.repository.read_local_head(USER_ROUTE_SCOPE, local_id) is not None
    original_purge = target.repository.purge_tombstoned_asset
    original_complete = target.store.complete_owner_command
    failures = 0
    completion_failures = 0

    def fail_first_purge(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal failures
        failures += 1
        if failures == 1:
            raise GeneratedAssetConflictError("injected_purge_failure")
        return original_purge(*args, **kwargs)

    monkeypatch.setattr(target.repository, "purge_tombstoned_asset", fail_first_purge)

    def fail_first_completion(command_id: str, value: dict[str, Any]) -> dict[str, Any]:
        nonlocal completion_failures
        if command_id == "delete-local":
            completion_failures += 1
            if completion_failures == 1:
                raise OSError("injected_receipt_mirror_failure")
        return original_complete(command_id, value)

    monkeypatch.setattr(target.store, "complete_owner_command", fail_first_completion)
    pending_delete = target.service.submit(authenticated, command)
    assert pending_delete["phase"] == "deleting"
    assert target.repository.get_tombstone(USER_ROUTE_SCOPE, local_id)["state"] == "committed"
    redacted_retry = target.service.retry(authenticated, "delete-local")
    assert redacted_retry["phase"] == "deleting"
    assert target.store.get_owner_command("delete-local")["payload"]["semantic_payload_deleted"] is True
    receipt = target.service.retry(authenticated, "delete-local")
    assert receipt["outcome"] == "completed"
    assert receipt["reason"] == "local_card_tombstoned_and_purged"
    tombstone = target.repository.get_tombstone(USER_ROUTE_SCOPE, local_id)
    assert tombstone is not None
    assert tombstone["state"] == "committed"
    assert tombstone["purge_state"] == "completed"
    assert target.repository.read_local_revision(
        USER_ROUTE_SCOPE,
        local_id,
        command["expected_revision"],
        command["expected_content_hash"],
    ) is None
    assert target.outbox.list_pending() == []
    assert target.outbox.get_receipt(proposal_id).reason == "local_resource_deleted"
    assert target.outbox.purge_local_resource_payloads(local_id) == receipt["proposal_purge"]
    assert target.store.get_owner_command("teach-delete")["payload"]["semantic_payload_deleted"] is True
    redacted = target.store.get_evidence_control(authenticated.user_id, claim.claim_id)["payload"]
    assert redacted["safe_summary"] == ""
    assert redacted["candidate_anchor"].startswith("deleted_anchor_")
    assert redacted["coverage"] == {}

    with pytest.raises(GeneratedAssetConflictError, match="deleted_tombstone"):
        target.repository.append_local_revision(
            USER_ROUTE_SCOPE,
            local_id,
            "# revived\n",
            processing_unit_id="late-unit",
        )
    with pytest.raises(GeneratedAssetConflictError, match="deleted_tombstone"):
        target.repository.create_asset(
            USER_ROUTE_SCOPE,
            "user_method_playbook",
            authenticated.user_id,
            local_resource_id=local_id,
        )
    with pytest.raises(GeneratedAssetConflictError, match="deleted_tombstone"):
        target.repository.apply_receipt_binding(
            local_id,
            GeneratedProposalReceipt(
                proposal_id="late-proposal",
                proposal_payload_hash=sha256_text("late"),
                route_scope=USER_ROUTE_SCOPE,
                outcome="completed",
                engine_action="bind_existing",
                route_decision_code="late",
                binding_action="bound",
                canonical_resource_id="canonical-late",
                accepted_canonical_revision=1,
                accepted_canonical_content_hash=sha256_text("late-body"),
            ),
        )
    assert target.service.submit(authenticated, command) == receipt


def test_purge_directive_recovers_between_repository_and_card_tombstone_and_ack_is_verifiable(tmp_path: Path) -> None:
    target = harness(tmp_path / "directive")
    authenticated = principal()
    taught = teach(target, authenticated, "teach-directive", anchor="directive method")
    local_id = taught["allocated_local_resource_id"]
    revision = target.repository.read_local_head(USER_ROUTE_SCOPE, local_id)
    heads = target.repository.get_heads(USER_ROUTE_SCOPE, local_id)
    control = target.store.get_card_control(local_id)
    assert revision is not None and control is not None
    targets = [local_ref(local_id)]
    command_id = "central-purge-command"
    directive_digest = sha256_text(
        canonical_json(
            {
                "command_id": command_id,
                "endpoint_id": authenticated.endpoint_id,
                "target_refs": targets,
            }
        )
    )
    directive_command_id = stable_id("purge-directive", f"{command_id}:{local_id}")
    target.repository.tombstone_asset(
        USER_ROUTE_SCOPE,
        local_id,
        owner_user_id=authenticated.user_id,
        exact_revision=revision.local_revision,
        exact_content_hash=revision.local_content_hash,
        expected_generation=heads.generation,
        expected_lifecycle_epoch=int(control["lifecycle_epoch"]),
        command_id=directive_command_id,
        command_payload_hash=directive_digest,
    )
    assert target.store.get_card_control(local_id)["lifecycle_status"] == "active"

    directive = {
        "command_id": command_id,
        "target_refs": targets,
        "directive_digest": directive_digest,
    }
    ack = target.service.execute_purge_directive(authenticated, directive)
    assert target.service.verify_purge_ack(ack) is True
    assert target.store.get_card_control(local_id)["lifecycle_status"] == "deleted_tombstone"
    assert target.repository.read_local_revision(
        USER_ROUTE_SCOPE,
        local_id,
        revision.local_revision,
        revision.local_content_hash,
    ) is None
    assert target.service.execute_purge_directive(authenticated, directive) == ack

    tampered = deepcopy(ack)
    tampered["effect_results"].append({"forged": True})
    assert target.service.verify_purge_ack(tampered) is False
    target.store.json_store.write_json(target.service.ack_root / f"{command_id}.json", tampered)
    with pytest.raises(UserDistillationConflict, match="purge_ack_integrity_conflict"):
        target.service.execute_purge_directive(authenticated, directive)
    invalid = dict(directive)
    invalid["directive_digest"] = sha256_text("tampered")
    with pytest.raises(PermissionError, match="purge_directive_digest_invalid"):
        target.service.execute_purge_directive(authenticated, invalid)


def test_evidence_purge_rejects_cross_owner_and_reports_absent_without_false_delete(tmp_path: Path) -> None:
    target = harness(tmp_path / "purge-owner")
    owner = principal()
    taught = teach(target, owner, "teach-purge-owner", anchor="purge owner method")
    control = target.store.get_card_control(taught["allocated_local_resource_id"])
    claim = target.store.list_evidence(
        owner.user_id,
        target.store.evidence_subject_ref(
            owner_user_id=owner.user_id,
            subject_kind="candidate_anchor",
            semantic_value=control["candidate_anchor"],
        ),
        control["resource_type"],
        include_discarded=True,
    )[0]
    evidence_targets = [
        {"identity_kind": "evidence_claim", "evidence_claim_id": claim.claim_id}
    ]
    directive_id = "evidence-purge-directive"
    directive_digest = sha256_text(
        canonical_json(
            {
                "command_id": directive_id,
                "endpoint_id": owner.endpoint_id,
                "target_refs": evidence_targets,
            }
        )
    )
    ack = target.service.execute_purge_directive(
        owner,
        {
            "command_id": directive_id,
            "target_refs": evidence_targets,
            "directive_digest": directive_digest,
        },
    )
    assert target.service.verify_purge_ack(ack)
    assert target.repository.get_asset(
        USER_ROUTE_SCOPE,
        taught["allocated_local_resource_id"],
    ).manifest["maintenance_state"] == "needs_refresh"
    with pytest.raises(PermissionError, match="owner_mismatch"):
        target.store.purge_evidence_from_directive(
            command_id="wrong-owner-directive",
            directive_digest=sha256_text("wrong-owner"),
            owner_user_id="other-owner",
            claim_ids=[claim.claim_id],
        )

    absent = target.store.purge_evidence_from_directive(
        command_id="absent-directive",
        directive_digest=sha256_text("absent"),
        owner_user_id=owner.user_id,
        claim_ids=["claim-not-present"],
    )
    assert absent["deleted_claim_ids"] == []
    assert absent["absent_claim_ids"] == ["claim-not-present"]
