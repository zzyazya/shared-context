from __future__ import annotations

from copy import deepcopy
import json
import sqlite3
from pathlib import Path
from urllib.error import HTTPError

import pytest

from helpers import (
    issue_test_endpoint_enrollment,
    start_broker,
    stop_server,
    write_runtime_config,
)

from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeProjector,
)
from shared_context.contracts.models import ProjectMaintainer, ProjectRecord
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.generated_assets.proposals import proposal_payload_hash
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.user_distillation.llm import UserDistillationLLM


OWNER_SENTINEL_A = "RAW_CANONICAL_CORRECTION_A_61D9"
OWNER_SENTINEL_B = "RAW_CANONICAL_CORRECTION_B_4C27"
PROJECT_SENTINEL = "RAW_PROJECT_CANONICAL_CORRECTION_792B"
MALICIOUS_SENTINEL = "RAW_CENTRAL_OWNER_COMMAND_88EA"


def method_card(label: str) -> dict:
    return {
        "title": f"Unity 低缺陷方法（{label}）",
        "summary": f"{label}：先调研，再验证，最后经过质量门。",
        "work_domain": "technology",
        "candidate_anchor": "unity low defect workflow",
        "content_body": (
            f"# Unity 低缺陷方法（{label}）\n\n"
            "## 步骤\n\n1. 横向调研。\n2. 纵向验证。\n\n"
            "## 质量门\n\n- 核心路径与自动化测试全部通过。\n"
        ),
        "future_use_questions": ["怎样设计 Unity 功能来降低缺陷？"],
        "domain_tags": ["unity", "quality"],
        "problem_types": ["unity_feature_quality"],
        "question_types": ["apply_method"],
    }


def central_tree_hits(root: Path, values: list[str]) -> list[str]:
    encoded = {value: value.encode("utf-8") for value in values}
    result: list[str] = []
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        payload = path.read_bytes()
        result.extend(
            f"{path.relative_to(root)}:{value}"
            for value, needle in encoded.items()
            if needle in payload
        )
    return result


def exact_canonical_control(broker, canonical_id: str) -> dict:
    repository = broker.governance_control_plane.generated_repository
    manifest = repository.get_manifest(canonical_id)
    heads = repository.get_heads(canonical_id)
    latest = dict(heads["latest_owner"])
    return {
        "canonical_resource_id": canonical_id,
        "expected_revision": int(latest["canonical_revision"]),
        "expected_content_hash": str(latest["canonical_content_hash"]),
        "expected_head_generation": int(heads["generation"]),
        "expected_lifecycle_epoch": int(manifest["lifecycle_epoch"]),
    }


def canonical_correct_project_record(*, include_colleague: bool = False) -> ProjectRecord:
    return ProjectRecord(
        project_id="canonical-correct-project",
        display_name="Canonical Correct Project",
        workspace_ids=["canonical-correct-workspace"],
        maintainers=[ProjectMaintainer(user_id="gz1001")],
        member_user_ids=(
            ["gz1001", "gz2002"] if include_colleague else ["gz1001"]
        ),
        created_by="gz1001",
        visibility="private",
    )


def project_scoped_seed_proposal(
    *,
    principal: AuthenticatedPrincipal,
    scope,
    proposal_id: str,
) -> dict:
    card = method_card("项目范围初始")
    content = str(card["content_body"])
    coverage_digest = sha256_text("canonical-correct-project-coverage")
    value = {
        "proposal_id": proposal_id,
        "route_scope": "user_distillation",
        "local_resource_id": "local-project-card-pc-a",
        "local_revision": 1,
        "local_content_hash": sha256_text(content),
        "proposed_content_body": content,
        "resource_type": "user_method_playbook",
        "owner_user_id": principal.user_id,
        "origin_endpoint_id": principal.endpoint_id,
        "canonical_resource_id": "",
        "base_canonical_revision": 0,
        "base_canonical_content_hash": "",
        "route_payload": {
            "schema_version": "user_knowledge_change.v1",
            "acl_partition": {
                "kind": "owner_private",
                "owner_user_id": principal.user_id,
            },
            "manifest": {
                "title": card["title"],
                "summary": card["summary"],
                "work_domain": card["work_domain"],
                "candidate_anchor": card["candidate_anchor"],
                "governed_scope_applications": [
                    {
                        "scope_ref": scope.scope_ref,
                        "scope_role": "primary",
                        "transfer_basis": "current_work_application",
                        "safety_generalization_hash": "",
                    }
                ],
                "domain_tags": card["domain_tags"],
                "problem_types": card["problem_types"],
                "question_types": card["question_types"],
                "future_use_questions": card["future_use_questions"],
                "claim_basis": "observed_pattern",
                "confirmation_state": "inferred",
                "maintenance_state": "clean",
            },
            "candidate_match_keys": {
                "anchor": card["candidate_anchor"],
                "domain": card["work_domain"],
                "problem_types": card["problem_types"],
            },
            "change_kind": "create",
            "claim_basis": "observed_pattern",
            "owner_action": "none",
            "scope_application_attestations": [
                {
                    "scope_ref": scope.scope_ref,
                    "scope_role": "primary",
                    "transfer_basis": "current_work_application",
                    "safety_generalization_hash": "",
                    "expected_acl_version": scope.acl_version,
                    "observed_scope_lifecycle_epoch": scope.lifecycle_epoch,
                    "coverage_digest": coverage_digest,
                    "evidence_count": 2,
                    "evidence_mode": "demonstrated_workflow",
                }
            ],
            "coverage_digest": coverage_digest,
            "evidence_count": 2,
            "evidence_mode": "demonstrated_workflow",
            "relation_refs": [],
            "method_component_refs": [],
        },
        "source_fingerprints": [coverage_digest],
        "governance_run_id": proposal_id,
        "submitted_at": "2026-07-14T10:00:00+08:00",
    }
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    return value


def seed_project_scoped_canonical(
    broker,
    sidecar_a: LocalSidecar,
    *,
    proposal_id: str,
) -> tuple[str, object]:
    project_scope = broker.governance_control_plane.scope_projector.project_project_record(
        canonical_correct_project_record()
    )
    identity = sidecar_a.state.require_identity()
    principal = broker.governance_control_plane.endpoint_credentials.authenticate(
        identity.local_device_id,
        sidecar_a.owner_endpoint_token,
    )
    value = project_scoped_seed_proposal(
        principal=principal,
        scope=project_scope,
        proposal_id=proposal_id,
    )
    engine = broker.governance_control_plane.proposal_engine
    assert engine.submit(principal, value)["status"] == "proposal_submitted"
    claimed = engine.claim("user_distillation", "project-seed-worker", limit=1)
    assert len(claimed) == 1
    receipt = engine.process(
        principal,
        proposal_id,
        route_scope="user_distillation",
        lease_token=claimed[0]["status"]["lease_token"],
    )
    assert receipt["outcome"] == "completed"
    return str(receipt["canonical_resource_id"]), project_scope


def local_user_business_state(sidecar: LocalSidecar) -> dict[str, int]:
    identity = sidecar.state.require_identity()
    assets = sidecar.local_generated_assets.list_assets("user_distillation")
    return {
        "evidence": len(
            sidecar.user_distillation_store.list_evidence(identity.user_id)
        ),
        "generated_assets": len(assets),
        "generated_revisions": sum(
            len(
                sidecar.local_generated_assets.list_local_revisions(
                    "user_distillation",
                    asset.local_resource_id,
                )
            )
            for asset in assets
        ),
        "card_controls": len(
            sidecar.user_distillation_store.list_card_controls(identity.user_id)
        ),
        "proposals": len(
            sidecar.generated_outboxes["user_distillation"].list_pending()
        ),
    }


def sync_generated(sidecar: LocalSidecar, broker) -> None:
    identity = sidecar.state.require_identity()
    submitted = sidecar.governance_sync.sync_once(identity)
    assert submitted["status"] == "ok", submitted
    processed = broker.governance_control_plane.process_once(
        limit_per_route=20
    )
    assert processed["generated"]["user_distillation"]["retryable"] == 0
    received = sidecar.governance_sync.sync_once(identity)
    assert received["status"] == "ok", received


def test_two_pc_canonical_correct_is_local_draft_then_http_proposal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def owner_draft(_self, payload: dict) -> dict:
        label = (
            "A 修订"
            if payload["owner_text"] == OWNER_SENTINEL_A
            else "B 修订"
        )
        return {
            "draft_card": {
                "resource_type": "user_method_playbook",
                **method_card(label),
                "change_kind": "correct",
            }
        }

    monkeypatch.setattr(UserDistillationLLM, "owner_draft", owner_draft)
    monkeypatch.setenv(
        "SHARED_CONTEXT_CENTRAL_MAINTENANCE_POLL_SECONDS",
        "60",
    )
    central_team = tmp_path / "central-team"
    broker = start_broker(central_team)
    broker.governance_control_plane.proposal_engine.strategies[
        "user_distillation"
    ].analyzer = lambda payload, _max_completion_tokens: {
        "decision": "evolve",
        "candidate_canonical_resource_id": str(
            dict(payload.get("current") or {}).get(
                "canonical_resource_id", ""
            )
        ),
        "canonical_content": str(
            dict(payload["proposal"]).get("proposed_content_body", "")
        ),
        "reason": "deterministic_owner_correction_test",
    }
    base_url = f"http://127.0.0.1:{broker.server_port}"
    home_a = tmp_path / "pc-a"
    home_b = tmp_path / "pc-b"
    write_runtime_config(
        home_a,
        base_url,
        enrollment_credential=issue_test_endpoint_enrollment(
            central_team, home_a, "gz1001", "team-a"
        ),
    )
    write_runtime_config(
        home_b,
        base_url,
        enrollment_credential=issue_test_endpoint_enrollment(
            central_team, home_b, "gz1001", "team-a"
        ),
    )
    sidecar_a = LocalSidecar(home_a, tmp_path / "pc-a-team")
    sidecar_b = LocalSidecar(home_b, tmp_path / "pc-b-team")
    try:
        assert sidecar_a.setup_identity("gz1001", team_id="team-a")[
            "status"
        ] == "ready"
        taught = sidecar_a.manage_user_knowledge(
            "teach-http-base",
            "teach",
            requested_resource_type="user_method_playbook",
            draft_card=method_card("初始"),
        )
        assert taught["outcome"] == "completed"
        sync_generated(sidecar_a, broker)
        local_id_a = str(taught["allocated_local_resource_id"])
        binding_a = sidecar_a.local_generated_assets.get_canonical_binding(
            "user_distillation", local_id_a
        )
        canonical_id = binding_a.canonical_resource_id
        assert canonical_id

        control_a = exact_canonical_control(broker, canonical_id)
        corrected_a = sidecar_a.manage_user_knowledge(
            "correct-http-a",
            "correct",
            target_identity_kind="canonical_generated_asset",
            structured_patch_or_owner_text=OWNER_SENTINEL_A,
            **control_a,
        )
        assert corrected_a["outcome"] == "completed"
        assert corrected_a["allocated_local_resource_id"] == local_id_a
        assert (
            sidecar_a.local_generated_assets.get_canonical_binding(
                "user_distillation", local_id_a
            ).canonical_resource_id
            == canonical_id
        )
        sync_generated(sidecar_a, broker)

        assert sidecar_b.setup_identity("gz1001", team_id="team-a")[
            "status"
        ] == "ready"
        assert sidecar_b.local_generated_assets.list_assets(
            "user_distillation"
        ) == []
        control_b = exact_canonical_control(broker, canonical_id)
        corrected_b = sidecar_b.manage_user_knowledge(
            "correct-http-b",
            "correct",
            target_identity_kind="canonical_generated_asset",
            structured_patch_or_owner_text=OWNER_SENTINEL_B,
            **control_b,
        )
        assert corrected_b["outcome"] == "completed"
        local_id_b = str(corrected_b["allocated_local_resource_id"])
        assert local_id_b
        assert sidecar_b.local_generated_assets.get_canonical_binding(
            "user_distillation", local_id_b
        ).canonical_resource_id == canonical_id
        assert len(
            sidecar_b.local_generated_assets.list_local_revisions(
                "user_distillation", local_id_b
            )
        ) == 2
        pending_owner_private = sidecar_b.generated_outboxes[
            "user_distillation"
        ].list_pending()
        assert len(pending_owner_private) == 1
        owner_principal = AuthenticatedPrincipal.from_identity(
            sidecar_b.state.require_identity()
        )
        owner_scope = sidecar_b.scope_directory.resolve_owner_private_scope(
            owner_principal
        )
        owner_route = pending_owner_private[0].route_payload
        owner_applications = owner_route["manifest"][
            "governed_scope_applications"
        ]
        owner_attestations = owner_route["scope_application_attestations"]
        assert [item["scope_ref"] for item in owner_applications] == [
            owner_scope.scope_ref
        ]
        assert [item["scope_ref"] for item in owner_attestations] == [
            owner_scope.scope_ref
        ]
        assert owner_attestations[0]["expected_acl_version"] == (
            owner_scope.acl_version
        )
        assert owner_attestations[0][
            "observed_scope_lifecycle_epoch"
        ] == owner_scope.lifecycle_epoch
        sync_generated(sidecar_b, broker)

        repository = broker.governance_control_plane.generated_repository
        heads = repository.get_heads(canonical_id)
        assert int(heads["latest_owner"]["canonical_revision"]) == 3
        latest = repository.read(
            broker.governance_control_plane.endpoint_credentials.authenticate(
                sidecar_b.state.require_identity().local_device_id,
                sidecar_b.owner_endpoint_token,
            ),
            canonical_id,
            exact_revision=3,
            operation="full_text",
        )
        assert "B 修订" in latest["content"]

        client = sidecar_b.team
        malicious_commands = [
            {
                "command_id": "malicious-teach",
                "operation": "teach",
                "structured_patch_or_owner_text": MALICIOUS_SENTINEL,
            },
            {
                "command_id": "malicious-correct",
                "operation": "correct",
                "structured_patch_or_owner_text": MALICIOUS_SENTINEL,
            },
            {
                "command_id": "malicious-extra-field",
                "operation": "confirm",
                "target_resource_ref": {
                    "identity_kind": "canonical_generated_asset",
                    "canonical_resource_id": canonical_id,
                },
                **{
                    key: value
                    for key, value in exact_canonical_control(
                        broker, canonical_id
                    ).items()
                    if key != "canonical_resource_id"
                },
                "structured_patch_or_owner_text": MALICIOUS_SENTINEL,
            },
        ]
        for command in malicious_commands:
            with pytest.raises(HTTPError):
                client._authenticated_post(
                    base_url + "/owner-commands/submit",
                    {"command": command},
                )

        control_db = (
            central_team
            / "commands"
            / "user_distillation"
            / "control.db"
        )
        with sqlite3.connect(control_db) as connection:
            rows = connection.execute(
                "SELECT operation, payload_json FROM commands"
            ).fetchall()
        assert all(operation not in {"teach", "correct"} for operation, _ in rows)
        assert MALICIOUS_SENTINEL not in json.dumps(rows, ensure_ascii=False)
        assert central_tree_hits(
            central_team,
            [OWNER_SENTINEL_A, OWNER_SENTINEL_B, MALICIOUS_SENTINEL],
        ) == []
    finally:
        stop_server(broker)


def test_two_pc_project_scoped_canonical_correct_preserves_scope_attestation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def owner_draft(_self, payload: dict) -> dict:
        assert payload["owner_text"] == PROJECT_SENTINEL
        return {
            "draft_card": {
                "resource_type": "user_method_playbook",
                **method_card("项目范围修订"),
                "change_kind": "correct",
            }
        }

    monkeypatch.setattr(UserDistillationLLM, "owner_draft", owner_draft)
    monkeypatch.setenv(
        "SHARED_CONTEXT_CENTRAL_MAINTENANCE_POLL_SECONDS",
        "60",
    )
    central_team = tmp_path / "central-team-project"
    broker = start_broker(central_team)
    base_url = f"http://127.0.0.1:{broker.server_port}"
    home_a = tmp_path / "project-pc-a"
    home_b = tmp_path / "project-pc-b"
    write_runtime_config(
        home_a,
        base_url,
        enrollment_credential=issue_test_endpoint_enrollment(
            central_team, home_a, "gz1001", "team-a"
        ),
    )
    write_runtime_config(
        home_b,
        base_url,
        enrollment_credential=issue_test_endpoint_enrollment(
            central_team, home_b, "gz1001", "team-a"
        ),
    )
    sidecar_a = LocalSidecar(home_a, tmp_path / "project-pc-a-team")
    sidecar_b = LocalSidecar(home_b, tmp_path / "project-pc-b-team")
    try:
        assert sidecar_a.setup_identity("gz1001", team_id="team-a")[
            "status"
        ] == "ready"
        canonical_id, central_scope = seed_project_scoped_canonical(
            broker,
            sidecar_a,
            proposal_id="project-scope-seed",
        )
        broker.governance_control_plane.proposal_engine.strategies[
            "user_distillation"
        ].analyzer = lambda payload, _max_completion_tokens: {
            "decision": "evolve",
            "candidate_canonical_resource_id": str(
                dict(payload.get("current") or {}).get(
                    "canonical_resource_id", ""
                )
            ),
            "canonical_content": str(
                dict(payload["proposal"]).get("proposed_content_body", "")
            ),
            "reason": "deterministic_project_scope_correction",
        }

        assert sidecar_b.setup_identity("gz1001", team_id="team-a")[
            "status"
        ] == "ready"
        local_scope = GovernedScopeProjector(
            sidecar_b.scope_directory
        ).project_project_record(canonical_correct_project_record())
        assert local_scope.scope_ref == central_scope.scope_ref
        assert local_scope.acl_version == central_scope.acl_version
        assert local_scope.lifecycle_epoch == central_scope.lifecycle_epoch
        assert local_user_business_state(sidecar_b) == {
            "evidence": 0,
            "generated_assets": 0,
            "generated_revisions": 0,
            "card_controls": 0,
            "proposals": 0,
        }

        corrected = sidecar_b.manage_user_knowledge(
            "correct-project-scope-pc-b",
            "correct",
            target_identity_kind="canonical_generated_asset",
            structured_patch_or_owner_text=PROJECT_SENTINEL,
            **exact_canonical_control(broker, canonical_id),
        )
        assert corrected["outcome"] == "completed"
        pending = sidecar_b.generated_outboxes[
            "user_distillation"
        ].list_pending()
        assert len(pending) == 1
        proposal = pending[0]
        assert proposal.canonical_resource_id == canonical_id
        assert proposal.base_canonical_revision == 1
        route = proposal.route_payload
        applications = route["manifest"]["governed_scope_applications"]
        attestations = route["scope_application_attestations"]
        assert applications == [
            {
                "scope_ref": local_scope.scope_ref,
                "scope_role": "primary",
                "transfer_basis": "current_work_application",
                "safety_generalization_hash": "",
            }
        ]
        assert len(attestations) == 1
        assert attestations[0]["scope_ref"] == local_scope.scope_ref
        assert attestations[0]["scope_role"] == "primary"
        assert attestations[0]["transfer_basis"] == (
            "current_work_application"
        )
        assert attestations[0]["safety_generalization_hash"] == ""
        assert attestations[0]["expected_acl_version"] == (
            local_scope.acl_version
        )
        assert attestations[0][
            "observed_scope_lifecycle_epoch"
        ] == local_scope.lifecycle_epoch

        sync_generated(sidecar_b, broker)
        repository = broker.governance_control_plane.generated_repository
        heads = repository.get_heads(canonical_id)
        assert int(heads["latest_owner"]["canonical_revision"]) == 2
        canonical_manifest = repository.get_manifest(canonical_id)
        assert canonical_manifest["governed_scope_applications"] == (
            applications
        )
        canonical_attestations = canonical_manifest[
            "scope_application_attestations"
        ]
        assert len(canonical_attestations) == 1
        assert canonical_attestations[0]["scope_ref"] == (
            local_scope.scope_ref
        )
        assert canonical_attestations[0]["expected_acl_version"] == (
            local_scope.acl_version
        )
        assert canonical_attestations[0][
            "observed_scope_lifecycle_epoch"
        ] == local_scope.lifecycle_epoch
    finally:
        stop_server(broker)


def test_canonical_correct_rejects_invalid_scope_attestations_before_business_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def owner_draft_must_not_run(_self, _payload: dict) -> dict:
        raise AssertionError("owner draft ran before scope attestation validation")

    monkeypatch.setattr(
        UserDistillationLLM,
        "owner_draft",
        owner_draft_must_not_run,
    )
    monkeypatch.setenv(
        "SHARED_CONTEXT_CENTRAL_MAINTENANCE_POLL_SECONDS",
        "60",
    )
    central_team = tmp_path / "central-team-invalid-scopes"
    broker = start_broker(central_team)
    base_url = f"http://127.0.0.1:{broker.server_port}"
    home_a = tmp_path / "invalid-scope-pc-a"
    write_runtime_config(
        home_a,
        base_url,
        enrollment_credential=issue_test_endpoint_enrollment(
            central_team, home_a, "gz1001", "team-a"
        ),
    )
    sidecar_a = LocalSidecar(home_a, tmp_path / "invalid-scope-pc-a-team")
    try:
        assert sidecar_a.setup_identity("gz1001", team_id="team-a")[
            "status"
        ] == "ready"
        canonical_id, central_scope = seed_project_scoped_canonical(
            broker,
            sidecar_a,
            proposal_id="invalid-scope-seed",
        )

        def fresh_pc(case: str) -> tuple[LocalSidecar, object]:
            home = tmp_path / f"invalid-scope-{case}-pc"
            write_runtime_config(
                home,
                base_url,
                enrollment_credential=issue_test_endpoint_enrollment(
                    central_team, home, "gz1001", "team-a"
                ),
            )
            sidecar = LocalSidecar(
                home,
                tmp_path / f"invalid-scope-{case}-pc-team",
            )
            assert sidecar.setup_identity("gz1001", team_id="team-a")[
                "status"
            ] == "ready"
            scope = GovernedScopeProjector(
                sidecar.scope_directory
            ).project_project_record(canonical_correct_project_record())
            assert scope.scope_ref == central_scope.scope_ref
            assert scope.acl_version == 1
            return sidecar, scope

        cases = (
            (
                "missing",
                "canonical_correct_scope_attestations_missing",
            ),
            (
                "extra",
                "canonical_correct_scope_attestation_application_mismatch",
            ),
            (
                "forged",
                "governed_scope_not_found",
            ),
        )
        for case, expected_reason in cases:
            sidecar, _scope = fresh_pc(case)
            original_read = sidecar.team.read_user_handbook_card

            def malformed_read(
                payload: dict,
                *,
                _case: str = case,
                _original=original_read,
            ) -> dict:
                result = deepcopy(_original(payload))
                manifest = result["revision_card_manifest"]
                if _case == "missing":
                    manifest.pop("scope_application_attestations", None)
                elif _case == "extra":
                    forged = deepcopy(
                        manifest["scope_application_attestations"][0]
                    )
                    forged["scope_ref"] = (
                        GovernedScopeProjector.project_scope_ref(
                            "forged-extra-project"
                        )
                    )
                    manifest["scope_application_attestations"].append(
                        forged
                    )
                else:
                    forged_ref = GovernedScopeProjector.project_scope_ref(
                        "forged-project"
                    )
                    manifest["governed_scope_applications"][0][
                        "scope_ref"
                    ] = forged_ref
                    manifest["scope_application_attestations"][0][
                        "scope_ref"
                    ] = forged_ref
                return result

            monkeypatch.setattr(
                sidecar.team,
                "read_user_handbook_card",
                malformed_read,
            )
            before = local_user_business_state(sidecar)
            assert before == {
                "evidence": 0,
                "generated_assets": 0,
                "generated_revisions": 0,
                "card_controls": 0,
                "proposals": 0,
            }
            rejected = sidecar.manage_user_knowledge(
                f"correct-invalid-{case}",
                "correct",
                target_identity_kind="canonical_generated_asset",
                structured_patch_or_owner_text=f"invalid-{case}",
                **exact_canonical_control(broker, canonical_id),
            )
            assert rejected["outcome"] in {
                "rejected",
                "review_required",
            }
            assert rejected["reason"] == expected_reason
            assert local_user_business_state(sidecar) == before

        stale_sidecar, stale_scope_v1 = fresh_pc("stale")
        updated_project = canonical_correct_project_record(
            include_colleague=True
        )
        central_scope_v2 = (
            broker.governance_control_plane.scope_projector.project_project_record(
                updated_project
            )
        )
        stale_scope_v2 = GovernedScopeProjector(
            stale_sidecar.scope_directory
        ).project_project_record(updated_project)
        assert stale_scope_v1.scope_ref == central_scope_v2.scope_ref
        assert stale_scope_v2.acl_version == (
            stale_scope_v1.acl_version + 1
        )
        assert central_scope_v2.acl_version == stale_scope_v2.acl_version
        before_stale = local_user_business_state(stale_sidecar)
        stale = stale_sidecar.manage_user_knowledge(
            "correct-invalid-stale",
            "correct",
            target_identity_kind="canonical_generated_asset",
            structured_patch_or_owner_text="invalid-stale",
            **exact_canonical_control(broker, canonical_id),
        )
        assert stale["outcome"] == "review_required"
        assert stale["reason"] == "governed_scope_acl_stale"
        assert local_user_business_state(stale_sidecar) == before_stale
    finally:
        stop_server(broker)
