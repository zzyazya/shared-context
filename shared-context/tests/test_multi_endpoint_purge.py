from __future__ import annotations

from pathlib import Path

from shared_context.central.generated_assets import CentralGeneratedAssetRepository
from shared_context.central.user_control import UserKnowledgeControlPlane
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.plugin.user_distillation.storage import canonical_json
from helpers import NoArtifactOwnerControl


def _proof(
    principal: AuthenticatedPrincipal,
    directive: dict,
    effect: str,
) -> dict:
    value = {
        "command_id": directive["command_id"],
        "endpoint_id": principal.endpoint_id,
        "endpoint_subject_hash": sha256_text(
            f"{principal.user_id}:{principal.endpoint_id}"
        ),
        "directive_digest": directive["directive_digest"],
        "effect_digest": sha256_text(effect),
    }
    value["acknowledgement_digest"] = sha256_text(canonical_json(value))
    return value


def test_initiating_endpoint_can_complete_while_other_owner_endpoint_remains_pending(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    enrollment_a = credentials.issue_enrollment_credential(
        endpoint_id="device-a", user_id="gz1001", team_id="team-a"
    )["enrollment_credential"]
    enrollment_b = credentials.issue_enrollment_credential(
        endpoint_id="device-b", user_id="gz1001", team_id="team-a"
    )["enrollment_credential"]
    owner_a = credentials.enroll(
        endpoint_id="device-a",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="secret-a",
        enrollment_credential=enrollment_a,
    )
    owner_b = credentials.enroll(
        endpoint_id="device-b",
        user_id="gz1001",
        team_id="team-a",
        endpoint_secret="secret-b",
        enrollment_credential=enrollment_b,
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
        owner_a,
        {
            "command_id": "multi-endpoint-evidence-delete",
            "operation": "delete_evidence",
            "evidence_claim_ids": ["opaque-claim-a"],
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
    assert len(deleting["endpoint_purge"]) == 2

    directive_a = control.pending_purge_directives(owner_a)[0]
    terminal = control.acknowledge_endpoint_purge(
        owner_a,
        _proof(owner_a, directive_a, "device-a-purged"),
    )
    assert terminal["outcome"] == "completed"
    status = control.get_deletion_status(
        owner_a,
        "multi-endpoint-evidence-delete",
    )
    assert status is not None
    endpoint_a = sha256_text(f"{owner_a.user_id}:{owner_a.endpoint_id}")
    endpoint_b = sha256_text(f"{owner_b.user_id}:{owner_b.endpoint_id}")
    assert status["endpoint_purge"][endpoint_a]["state"] == "acknowledged"
    assert status["endpoint_purge"][endpoint_b]["state"] == "directive_pending"

    directive_b = control.pending_purge_directives(owner_b)[0]
    replayed_terminal = control.acknowledge_endpoint_purge(
        owner_b,
        _proof(owner_b, directive_b, "device-b-purged"),
    )
    assert replayed_terminal == terminal
    converged = control.get_deletion_status(
        owner_a,
        "multi-endpoint-evidence-delete",
    )
    assert converged is not None
    assert converged["endpoint_purge"][endpoint_b]["state"] == "acknowledged"
