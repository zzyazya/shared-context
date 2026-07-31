from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from urllib.error import HTTPError

import pytest

from helpers import (
    start_broker,
    stop_server,
    write_runtime_config,
)

from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
)
from shared_context.plugin.sidecar import LocalSidecar
from shared_context.plugin.user_distillation.llm import UserDistillationLLM


OWNER_SENTINEL_A = "RAW_CANONICAL_CORRECTION_A_61D9"
OWNER_SENTINEL_B = "RAW_CANONICAL_CORRECTION_B_4C27"
MALICIOUS_SENTINEL = "RAW_CENTRAL_OWNER_COMMAND_88EA"


def method_card(label: str) -> dict:
    return {
        "title": f"Unity 低缺陷方法（{label}）",
        "summary": f"{label}：先调研，再验证，最后经过质量门。",
        "person_specific_delta": (
            "该用户在 Unity 功能开发中先横向调研、再纵向验证，并坚持质量门。"
        ),
        "work_domain": "technology",
        "candidate_anchor": "unity low defect workflow",
        "content_body": (
            f"# Unity 低缺陷方法（{label}）\n\n"
            "## 步骤\n\n1. 横向调研。\n2. 纵向验证。\n\n"
            "## 质量门\n\n- 核心路径与自动化测试全部通过。\n\n"
            "## 停止条件\n\n- 质量门全部通过后停止扩展。\n\n"
            "## 个人归属依据\n\n- 这是该用户反复采用的调研与验证顺序。\n"
        ),
        "future_use_questions": ["怎样设计 Unity 功能来降低缺陷？"],
        "domain_tags": ["unity", "quality"],
        "transferable_application_contexts": ["Unity 功能设计与缺陷预防"],
        "origin_examples": ["横向调研后进行纵向验证"],
        "problem_types": ["unity_feature_quality"],
        "question_types": ["apply_method"],
    }


def user_canonical_analysis(payload: dict, decision: str = "auto") -> dict:
    proposal = dict(payload["proposal"])
    manifest = dict(proposal["manifest"])
    current = dict(payload.get("current") or {})
    resolved_decision = decision if decision != "auto" else (
        "evolve" if current else "new"
    )
    return {
        "decision": resolved_decision,
        "route_classification": "person_knowledge",
        "candidate_canonical_resource_id": (
            str(current.get("canonical_resource_id", ""))
            if resolved_decision == "evolve"
            else ""
        ),
        "canonical_content": str(proposal.get("proposed_content_body", "")),
        "canonical_projection": {
            "title": str(manifest.get("title", "")),
            "summary": str(manifest.get("summary", "")),
            "person_specific_delta": str(
                manifest.get("person_specific_delta", "")
            ),
            "domain_tags": list(manifest.get("domain_tags", [])),
            "transferable_application_contexts": list(
                manifest.get("transferable_application_contexts", [])
            ),
            "origin_examples": list(manifest.get("origin_examples", [])),
            "problem_types": list(manifest.get("problem_types", [])),
            "question_types": list(manifest.get("question_types", [])),
            "future_use_questions": list(
                manifest.get("future_use_questions", [])
            ),
        },
        "reason": f"test_central_{resolved_decision}",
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
    current = [
        dict(value)
        for value in dict(heads.get("latest_shared", {})).values()
        if isinstance(value, dict)
        and value.get("state") in {"active", "needs_refresh"}
        and value.get("scope_ref")
        == dict(manifest.get("acl_partition", {})).get("scope_ref")
    ]
    assert len(current) == 1
    latest = current[0]
    return {
        "canonical_resource_id": canonical_id,
        "expected_revision": int(latest["canonical_revision"]),
        "expected_content_hash": str(latest["canonical_content_hash"]),
        "expected_head_generation": int(heads["generation"]),
        "expected_lifecycle_epoch": int(manifest["lifecycle_epoch"]),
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
        "SHARED_CONTEXT_CENTRAL_LLM_POLL_SECONDS",
        "60",
    )
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_FAST_POLL_SECONDS", "60")
    central_team = tmp_path / "central-team"
    broker = start_broker(central_team)
    broker.governance_control_plane.proposal_engine.strategies[
        "user_distillation"
    ].analyzer = lambda payload, _max_completion_tokens: (
        user_canonical_analysis(payload)
    )
    base_url = f"http://127.0.0.1:{broker.server_port}"
    home_a = tmp_path / "pc-a"
    home_b = tmp_path / "pc-b"
    write_runtime_config(
        home_a,
        base_url,
    )
    write_runtime_config(
        home_b,
        base_url,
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
        assert corrected_a["outcome"] == "completed", corrected_a.get("reason")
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
        pending_owner_team = sidecar_b.generated_outboxes[
            "user_distillation"
        ].list_pending()
        assert len(pending_owner_team) == 1
        owner_principal = AuthenticatedPrincipal.from_identity(
            sidecar_b.state.require_identity()
        )
        owner_scope = sidecar_b.scope_directory.resolve_owner_team_handbook_scope(
            owner_principal
        )
        owner_route = pending_owner_team[0].route_payload
        assert owner_route["acl_partition"] == {
            "kind": "project",
            "scope_ref": owner_scope.scope_ref,
            "acl_version": owner_scope.acl_version,
            "lifecycle_epoch": owner_scope.lifecycle_epoch,
            "access_principals": [],
        }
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
        current = [
            (str(grant_id), dict(value))
            for grant_id, value in dict(heads["latest_shared"]).items()
            if isinstance(value, dict)
            and value.get("scope_ref") == owner_scope.scope_ref
            and value.get("state") == "active"
        ]
        assert len(current) == 1
        grant_id, current_head = current[0]
        assert int(current_head["canonical_revision"]) == 3
        latest = repository.read(
            broker.governance_control_plane.endpoint_credentials.authenticate(
                sidecar_b.state.require_identity().local_device_id,
                sidecar_b.owner_endpoint_token,
            ),
            canonical_id,
            exact_revision=3,
            scope_ref=owner_scope.scope_ref,
            grant_id=grant_id,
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
