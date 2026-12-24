from __future__ import annotations

from copy import deepcopy
from pathlib import Path
import threading

import pytest

from shared_context.central import steward_llm
from shared_context.central.design_canonical import (
    CentralDesignCanonicalDecider,
)
from shared_context.central.control_plane import (
    CentralGovernanceControlPlane,
    generated_proposal_lease_seconds,
)
from shared_context.central.generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetValidationError,
    GeneratedDecisionStaleError,
    GeneratedProposalEngine,
    GeneratedRouteDecision,
)
from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
)
from shared_context.contracts.paths import ContextPaths
from shared_context.contracts.utils import sha256_text
from shared_context.central.design_strategy import (
    DesignGeneratedRouteStrategy,
)
from shared_context.plugin.generated_assets import proposal_payload_hash
from shared_context.central.steward_llm import CentralStewardLLMUnavailable
from shared_context.central.steward_llm import CentralStewardLLMInvalidResponse


def test_generated_proposal_lease_tracks_canonical_timeout(
    monkeypatch,
) -> None:
    monkeypatch.delenv("SHARED_CONTEXT_CENTRAL_LLM_TIMEOUT_SECONDS", raising=False)
    assert generated_proposal_lease_seconds(8) == 1_520

    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_TIMEOUT_SECONDS", "240.5")
    assert generated_proposal_lease_seconds(3) == 753
    assert generated_proposal_lease_seconds(2, cli_budget=190) == 780


def test_cli_background_queue_and_inference_have_separate_budgets(monkeypatch):
    config = steward_llm.LLMConfig("", "test-model", api_protocol="codex_cli")
    monkeypatch.setattr(steward_llm, "load_llm_config", lambda: config)
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_LLM_TIMEOUT_SECONDS", "60")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_CLI_TIMEOUT_SECONDS", "180")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_CLI_QUEUE_SECONDS", "10")
    waits = []
    timeouts = []

    class Slots:
        def acquire(self, timeout):
            waits.append(timeout)
            return len(waits) <= 2

        def release(self):
            pass

    monkeypatch.setattr(steward_llm, "_central_cli_semaphore", Slots)
    monkeypatch.setattr(
        steward_llm, "invoke_codex_cli_structured_json",
        lambda **kwargs: timeouts.append(kwargs["timeout_seconds"]) or {},
    )
    steward_llm.central_steward_json("classify_resource", {})
    steward_llm.central_steward_json("classify_resource", {}, timeout=4.0)
    with pytest.raises(CentralStewardLLMUnavailable, match="codex_cli_queue_timeout"):
        steward_llm.central_steward_json("classify_resource", {})
    assert waits == [10, 4.0, 10]
    assert timeouts[0] == 180 and 0 < timeouts[1] <= 4.0
    assert steward_llm.central_background_timeout(steward_llm.LLMConfig("", ""), 45) == 60


def test_cli_claims_rotate_between_routes_and_artifacts(tmp_path, monkeypatch):
    config = steward_llm.LLMConfig("", "test-model", api_protocol="codex_cli")
    monkeypatch.setattr("shared_context.central.control_plane.load_llm_config", lambda: config)
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_CLI_CONCURRENCY", "1")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_CLI_BATCH_SIZE", "3")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_CLI_TIMEOUT_SECONDS", "180")
    monkeypatch.setenv("SHARED_CONTEXT_CENTRAL_CLI_QUEUE_SECONDS", "10")
    control = CentralGovernanceControlPlane(ContextPaths(tmp_path / "local", tmp_path / "team"))
    order = []

    def claim_generated(route, worker_id, *, limit, lease_seconds):
        order.append(route)
        assert limit == 1 and lease_seconds >= 390
        return []

    def claim_artifacts(worker_id, *, limit, lease_seconds, fill_remote_batch):
        order.append("artifact")
        assert limit <= 3 and lease_seconds >= 220
        return []

    monkeypatch.setattr(control.proposal_engine, "claim", claim_generated)
    monkeypatch.setattr(control.artifact_registry, "claim_steward_jobs", claim_artifacts)
    first = []
    for _ in range(3):
        order.clear()
        result = control.process_llm_once(max_concurrency=8)
        assert result["max_concurrency"] == 1
        first.append(order[0])
    assert first == ["design_thinking", "user_distillation", "artifact"]


def _proposal(
    *,
    proposal_id: str,
    content: str,
    local_revision: int,
    canonical_resource_id: str = "",
    base_revision: int = 0,
    base_hash: str = "",
    owner_user_id: str = "u1",
    origin_endpoint_id: str = "e1",
    local_resource_id: str = "local-design-a",
) -> dict:
    content_hash = sha256_text(content)
    evidence_hash = sha256_text("bound-evidence")
    scope_ref = f"owner:{owner_user_id}"
    local_artifact_id = "lart_workflow"
    artifact_view_id = "aview_" + sha256_text(
        f"{local_artifact_id}:design_thinking:{scope_ref}"
    ).removeprefix("sha256:")[:32]
    design_object = {
        "design_domain": "technology",
        "object_kind": "architecture",
        "object_level": "framework",
        "standalone_value": "high",
        "parent_object_key": "",
        "design_object_key": "team-workflow",
        "canonical_name": "Team workflow",
        "governed_scope_type": "owner_private_professional",
        "governed_scope_id": owner_user_id,
        "governed_scope_ref": scope_ref,
        "scope_acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "binding_evidence_hashes": [evidence_hash],
    }
    manifest = {
        "manifest_kind": "generated_route_asset",
        "identity_kind": "local_generated_asset",
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "resource_ref": local_resource_id,
        "owner_user_id": owner_user_id,
        "title": "Team workflow",
        "description": "A durable workflow design.",
        "summary": "A durable workflow design.",
        "tags": ["workflow"],
        "intents": ["current_solution"],
        "governed_scope_type": "owner_private_professional",
        "governed_scope_id": owner_user_id,
        "governed_scope_ref": scope_ref,
        "scope_acl_version": 1,
        "scope_lifecycle_epoch": 1,
        "design_domain": "technology",
        "object_kind": "architecture",
        "object_level": "framework",
        "standalone_value": "high",
        "parent_object_key": "",
        "design_object_key": "team-workflow",
        "canonical_name": "Team workflow",
        "object_aliases": [],
        "binding_evidence_hashes": [evidence_hash],
        "source_workspace_ids": [],
        "source_refs": [],
        "source_episode_refs": [],
        "artifact_refs": ["docs/workflow.md"],
        "artifact_members": [
            {
                "artifact_ref": {
                    "identity_kind": "local_artifact",
                    "artifact_id": local_artifact_id,
                    "artifact_view_id": artifact_view_id,
                },
                "full_version_digest": sha256_text("artifact"),
                "governed_scope_ref": scope_ref,
                "binding_display": "docs/workflow.md",
                "title": "Workflow",
                "document_role": "primary",
                "module_terms": ["workflow"],
            }
        ],
        "module_terms": ["workflow"],
        "evolution_excerpt": "Introduced the governed workflow.",
        "revision_ref": {
            "local_revision": local_revision,
            "local_content_hash": content_hash,
        },
        "allowed_load_modes": [
            "summary",
            "search",
            "line_range",
            "full_text",
        ],
        "discover_principals": [f"user:{owner_user_id}"],
        "read_principals": [f"user:{owner_user_id}"],
    }
    value = {
        "proposal_id": proposal_id,
        "proposal_payload_hash": "",
        "route_scope": "design_thinking",
        "resource_type": "design_evolution",
        "owner_user_id": owner_user_id,
        "origin_endpoint_id": origin_endpoint_id,
        "local_resource_id": local_resource_id,
        "local_revision": local_revision,
        "local_content_hash": content_hash,
        "canonical_resource_id": canonical_resource_id,
        "base_canonical_revision": base_revision,
        "base_canonical_content_hash": base_hash,
        "governed_scope_ref": scope_ref,
        "expected_acl_version": 1,
        "observed_scope_lifecycle_epoch": 1,
        "proposed_content_body": content,
        "route_payload": {
            "manifest": manifest,
            "change_kind": "extend" if canonical_resource_id else "create",
            "design_object": design_object,
        },
        "source_fingerprints": [],
        "governance_run_id": proposal_id,
        "submitted_at": "2026-07-15T00:00:00+00:00",
    }
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    return value


def _process(
    engine: GeneratedProposalEngine,
    principal: AuthenticatedPrincipal,
    proposal: dict,
) -> dict:
    engine.submit(principal, proposal)
    claimed = engine.claim("design_thinking", "worker")
    return engine.process(
        principal,
        proposal["proposal_id"],
        route_scope="design_thinking",
        lease_token=claimed[0]["status"]["lease_token"],
    )


def test_design_strategy_has_no_deterministic_canonical_fallback() -> None:
    strategy = DesignGeneratedRouteStrategy()
    with pytest.raises(
        GeneratedAssetValidationError,
        match="design_canonical_decider_required",
    ):
        strategy.decide(
            {"proposed_content_body": "# Local only"},
            None,
            [],
            AuthenticatedPrincipal("u1", "e1", "team"),
        )


def test_first_design_note_without_central_llm_stays_retryable_and_unpublished(
    tmp_path: Path,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    principal = credentials.register(
        endpoint_id="e1",
        user_id="gz1001",
        team_id="team",
        endpoint_secret="secret-e1",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )
    value = _proposal(
        proposal_id="design-central-llm-required",
        content="# Local design\n\nNever publish without central stewardship.",
        local_revision=1,
        owner_user_id=principal.user_id,
        origin_endpoint_id=principal.endpoint_id,
    )
    manifest = value["route_payload"]["manifest"]
    manifest["artifact_refs"] = []
    manifest["artifact_members"] = []
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    assert control.proposal_engine.submit(principal, value)["status"] == (
        "proposal_submitted"
    )

    result = control.process_once(limit_per_route=1)
    status = control.proposal_engine.get_status(
        principal,
        route_scope="design_thinking",
        proposal_id=value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    )

    assert result["generated"]["design_thinking"] == {
        "claimed": 1,
        "completed": 0,
        "quota_deferred": 0,
        "quota_released": 0,
        "retryable": 1,
        "failed": 0,
    }
    assert status is not None
    assert status["phase"] == "retryable"
    assert str(status["last_error"]).startswith(
        "CentralStewardLLMUnavailable:api_key_missing:"
    )
    assert status["attempt_started_at_epoch"] == 0.0
    assert status["last_attempt_duration_ms"] >= 0
    assert status["recent_errors"][-1]["duration_ms"] >= 0
    assert control.generated_repository.coordinator.read_terminal_receipt(
        value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    ) is None
    assert control.generated_repository.list_generated_route_assets(
        principal,
        route_scope="design_thinking",
    )["items"] == []


def test_deterministic_generated_proposal_error_fails_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    principal = credentials.register(
        endpoint_id="e1",
        user_id="gz1001",
        team_id="team",
        endpoint_secret="secret-e1",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )
    value = _proposal(
        proposal_id="deterministic-invalid",
        content="# Invalid candidate\n\nThis proposal fails deterministic validation.",
        local_revision=1,
        owner_user_id=principal.user_id,
        origin_endpoint_id=principal.endpoint_id,
    )
    value["route_payload"]["manifest"]["artifact_refs"] = []
    value["route_payload"]["manifest"]["artifact_members"] = []
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    control.proposal_engine.submit(principal, value)
    calls = []

    def invalid(*_args, **_kwargs):
        calls.append("called")
        raise ValueError("user_central_target_candidate_head_invalid")

    monkeypatch.setattr(control.proposal_engine, "process", invalid)
    first = control.process_llm_once(limit_per_route=1, max_concurrency=1)
    status = control.proposal_engine.get_status(
        principal,
        route_scope="design_thinking",
        proposal_id=value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    )
    second = control.process_llm_once(limit_per_route=1, max_concurrency=1)

    assert first["generated"]["design_thinking"]["failed"] == 1
    assert "generated_failed" in first["partial_reasons"]
    assert status is not None
    assert status["phase"] == "failed"
    assert status["attempts"] == 1
    assert len(status["recent_errors"]) == 1
    assert second["generated"]["design_thinking"]["claimed"] == 0
    assert calls == ["called"]


def test_generated_provider_failure_remains_retryable_after_five_attempts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    principal = credentials.register(
        endpoint_id="e1",
        user_id="gz1001",
        team_id="team",
        endpoint_secret="secret-e1",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )
    value = _proposal(
        proposal_id="bounded-provider-failure",
        content="# Provider unavailable\n\nBound transient retries.",
        local_revision=1,
        owner_user_id=principal.user_id,
        origin_endpoint_id=principal.endpoint_id,
    )
    value["route_payload"]["manifest"]["artifact_refs"] = []
    value["route_payload"]["manifest"]["artifact_members"] = []
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    control.proposal_engine.submit(principal, value)
    for attempt in range(4):
        claimed = control.proposal_engine.claim(
            "design_thinking",
            f"setup-worker-{attempt}",
            limit=1,
            now_epoch=1_000 + attempt,
        )[0]
        control.proposal_engine.mark_retryable(
            "design_thinking",
            value["proposal_id"],
            lease_token=claimed["status"]["lease_token"],
            error="CentralStewardLLMUnavailable:temporary",
            retry_after_epoch=0,
        )

    monkeypatch.setattr(
        control.proposal_engine,
        "process",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            CentralStewardLLMUnavailable("temporary")
        ),
    )
    result = control.process_llm_once(limit_per_route=1, max_concurrency=1)
    status = control.proposal_engine.get_status(
        principal,
        route_scope="design_thinking",
        proposal_id=value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    )

    assert result["generated"]["design_thinking"]["retryable"] == 1
    assert result["generated"]["design_thinking"]["failed"] == 0
    assert status is not None
    assert status["phase"] == "retryable"
    assert status["attempts"] == 5
    assert len(status["recent_errors"]) == 5


def test_generated_invalid_llm_response_remains_durable_retryable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    principal = credentials.register(
        endpoint_id="e1",
        user_id="gz1001",
        team_id="team",
        endpoint_secret="secret-e1",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )
    value = _proposal(
        proposal_id="invalid-response-retryable",
        content="# Provider invalid output\n\nKeep the proposal durable.",
        local_revision=1,
        owner_user_id=principal.user_id,
        origin_endpoint_id=principal.endpoint_id,
    )
    value["route_payload"]["manifest"]["artifact_refs"] = []
    value["route_payload"]["manifest"]["artifact_members"] = []
    value["proposal_payload_hash"] = proposal_payload_hash(value)
    control.proposal_engine.submit(principal, value)
    for attempt in range(3):
        claimed = control.proposal_engine.claim(
            "design_thinking",
            f"invalid-setup-{attempt}",
            limit=1,
            now_epoch=2_000 + attempt,
        )[0]
        control.proposal_engine.mark_retryable(
            "design_thinking",
            value["proposal_id"],
            lease_token=claimed["status"]["lease_token"],
            error="CentralStewardLLMInvalidResponse:chat_completion_choice_required",
            retry_after_epoch=0,
        )
    monkeypatch.setattr(
        control.proposal_engine,
        "process",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(
            CentralStewardLLMInvalidResponse(
                "chat_completion_choice_required"
            )
        ),
    )

    result = control.process_llm_once(
        limit_per_route=1,
        max_concurrency=1,
    )
    status = control.proposal_engine.get_status(
        principal,
        route_scope="design_thinking",
        proposal_id=value["proposal_id"],
        proposal_payload_hash=value["proposal_payload_hash"],
    )

    assert result["generated"]["design_thinking"]["retryable"] == 1
    assert result["generated"]["design_thinking"]["failed"] == 0
    assert status is not None
    assert status["phase"] == "retryable"
    assert status["attempts"] == 4


def test_same_partition_design_proposals_are_serialized_before_semantic_decision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    credentials = EndpointCredentialRegistry(paths)
    first_endpoint = credentials.register(
        endpoint_id="e1",
        user_id="gz1001",
        team_id="team",
        endpoint_secret="secret-e1",
    )
    second_endpoint = credentials.register(
        endpoint_id="e2",
        user_id="gz1001",
        team_id="team",
        endpoint_secret="secret-e2",
    )
    control = CentralGovernanceControlPlane(
        paths,
        endpoint_credentials=credentials,
    )
    decision_state = {"active": 0, "maximum": 0}
    decision_lock = threading.Lock()
    observed_revisions: list[int] = []

    def decide(payload: dict) -> dict:
        current = payload["current"]
        if current is None:
            return {
                "decision": "new",
                "target_candidate_id": "",
                "merged_content": "",
                "normalized": {"summary": "Initial canonical design"},
                "search_projection": {},
                "stale_base_action": "conflict",
                "reason": "Create the first canonical design.",
            }
        with decision_lock:
            decision_state["active"] += 1
            decision_state["maximum"] = max(
                decision_state["maximum"],
                decision_state["active"],
            )
            observed_revisions.append(int(current["canonical_revision"]))
        threading.Event().wait(0.04)
        with decision_lock:
            decision_state["active"] -= 1
        return {
            "decision": "evolve",
            "target_candidate_id": current["canonical_resource_id"],
            "merged_content": (
                str(current["content"])
                + "\n\n## Concurrent update\n\nObserved in parallel."
            ),
            "normalized": {"summary": "Concurrent canonical design"},
            "search_projection": {},
            "stale_base_action": "rebase",
            "reason": "Each proposal observes the committed partition head.",
        }

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        decide,
    )

    initial = _proposal(
        proposal_id="design-parallel-initial",
        content="# Initial\n\nCanonical base.",
        local_revision=1,
        owner_user_id=first_endpoint.user_id,
        origin_endpoint_id=first_endpoint.endpoint_id,
    )
    initial["route_payload"]["manifest"]["artifact_refs"] = []
    initial["route_payload"]["manifest"]["artifact_members"] = []
    initial["proposal_payload_hash"] = proposal_payload_hash(initial)
    control.proposal_engine.submit(first_endpoint, initial)
    initial_result = control.process_llm_once(
        limit_per_route=1,
        max_concurrency=1,
    )
    assert initial_result["generated"]["design_thinking"]["completed"] == 1
    initial_receipt = (
        control.generated_repository.coordinator.read_terminal_receipt(
            initial["proposal_id"]
        )["receipt_payload"]
    )

    proposals = []
    for ordinal, endpoint in enumerate(
        (first_endpoint, second_endpoint),
        start=1,
    ):
        value = _proposal(
            proposal_id=f"design-parallel-{ordinal}",
            content=f"# Concurrent {ordinal}\n\nEndpoint evidence {ordinal}.",
            local_revision=ordinal + 1,
            canonical_resource_id=initial_receipt["canonical_resource_id"],
            base_revision=initial_receipt["accepted_canonical_revision"],
            base_hash=initial_receipt["accepted_canonical_content_hash"],
            owner_user_id=endpoint.user_id,
            origin_endpoint_id=endpoint.endpoint_id,
            local_resource_id=f"local-design-{ordinal}",
        )
        value["route_payload"]["manifest"]["artifact_refs"] = []
        value["route_payload"]["manifest"]["artifact_members"] = []
        value["proposal_payload_hash"] = proposal_payload_hash(value)
        control.proposal_engine.submit(endpoint, value)
        proposals.append((endpoint, value))

    result = control.process_llm_once(
        limit_per_route=2,
        max_concurrency=2,
    )

    route_result = result["generated"]["design_thinking"]
    assert route_result["claimed"] == 2
    assert route_result["completed"] == 2
    assert route_result["retryable"] == 0
    canonical = control.generated_repository.get_manifest(
        initial_receipt["canonical_resource_id"]
    )
    assert canonical is not None
    assert canonical["latest_canonical_revision"] == 3
    assert observed_revisions == [1, 2]
    assert decision_state["maximum"] == 1
    statuses = [
        control.proposal_engine.get_status(
            endpoint,
            route_scope="design_thinking",
            proposal_id=value["proposal_id"],
            proposal_payload_hash=value["proposal_payload_hash"],
        )
        for endpoint, value in proposals
    ]
    assert [item["phase"] for item in statuses if item is not None] == [
        "terminal",
        "terminal",
    ]


def test_design_canonical_llm_creates_then_merges_exact_current_revision(
    tmp_path: Path,
    monkeypatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = CentralGeneratedAssetRepository(paths)
    strategy = DesignGeneratedRouteStrategy(
        CentralDesignCanonicalDecider(repository),
        artifact_member_resolver=lambda proposal, _principal: [
            {
                **dict(member),
                "artifact_ref": {
                    "identity_kind": "canonical_artifact",
                    "artifact_id": "cart_workflow",
                    "artifact_view_id": "cview_workflow",
                },
            }
            for member in dict(proposal["route_payload"])["manifest"][
                "artifact_members"
            ]
        ],
    )
    engine = GeneratedProposalEngine(
        repository,
        {"design_thinking": strategy},
    )
    principal = AuthenticatedPrincipal("u1", "e1", "team")
    calls: list[dict] = []

    def decide(payload):
        calls.append(deepcopy(payload))
        if payload["current"] is None and not payload["candidates"]:
            return {
                "decision": "new",
                "target_candidate_id": "",
                "merged_content": "",
                "normalized": {"summary": "Canonical workflow"},
                "search_projection": {},
                "stale_base_action": "conflict",
                "reason": "No matching canonical note exists.",
            }
        target_candidate = payload["current"] or payload["candidates"][0]
        target = target_candidate["canonical_resource_id"]
        assert target_candidate["content_complete"] is True
        assert target_candidate["content"] == "# First\n\nInitial design.\n"
        return {
            "decision": "evolve",
            "target_candidate_id": target,
            "merged_content": (
                "# First\n\nInitial design.\n\n"
                "## Evolution\n\nSecond endpoint evidence.\n"
            ),
            "normalized": {
                "summary": "Merged canonical workflow",
                "tags": ["workflow", "merged"],
            },
            "search_projection": {
                "subject": "Team workflow",
                "summary": "Merged canonical workflow",
                "evolution_excerpt": "Second endpoint evidence.",
                "module_terms": ["workflow"],
                "tags": ["workflow", "merged"],
                "intents": ["current_solution"],
                "question_types": ["design_rationale"],
            },
            "stale_base_action": "rebase",
            "reason": "The new evidence extends the same design object.",
        }

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        decide,
    )
    first = _process(
        engine,
        principal,
        _proposal(
            proposal_id="design-first",
            content="# First\n\nInitial design.\n",
            local_revision=1,
        ),
    )
    second_principal = AuthenticatedPrincipal("u1", "e2", "team")
    second_proposal = _proposal(
        proposal_id="design-second",
        content="# Second\n\nSecond endpoint evidence.\n",
        local_revision=1,
        origin_endpoint_id=second_principal.endpoint_id,
        local_resource_id="local-design-b",
    )
    second = _process(engine, second_principal, second_proposal)

    assert first["route_decision_code"] == "new"
    assert second["route_decision_code"] == "evolve"
    assert second["canonical_resource_id"] == first["canonical_resource_id"]
    assert second["accepted_canonical_revision"] == 2
    exact = repository.read(
        principal,
        first["canonical_resource_id"],
        exact_revision=2,
        operation="full_text",
    )
    assert exact["content"].endswith("Second endpoint evidence.\n")
    assert len(calls) == 2


def test_governed_artifact_identity_rebind_updates_same_canonical(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = CentralGeneratedAssetRepository(paths)
    strategy = DesignGeneratedRouteStrategy(
        CentralDesignCanonicalDecider(repository),
        artifact_member_resolver=lambda proposal, _principal: [
            {
                **dict(member),
                "artifact_ref": {
                    "identity_kind": "canonical_artifact",
                    "artifact_id": "cart_workflow",
                    "artifact_view_id": "cview_workflow",
                },
            }
            for member in dict(proposal["route_payload"])["manifest"][
                "artifact_members"
            ]
        ],
    )
    engine = GeneratedProposalEngine(
        repository,
        {"design_thinking": strategy},
    )
    principal = AuthenticatedPrincipal("u1", "e1", "team")

    def decide(payload: dict) -> dict:
        current = payload["current"]
        if current is None:
            return {
                "decision": "new",
                "target_candidate_id": "",
                "merged_content": "",
                "normalized": {"summary": "Initial evolution"},
                "search_projection": {},
                "stale_base_action": "conflict",
                "reason": "Create initial evolution.",
            }
        assert payload["proposal"]["change_kind"] == (
            "artifact_identity_rebind"
        )
        return {
            "decision": "evolve",
            "target_candidate_id": current[
                "canonical_resource_id"
            ],
            "merged_content": current["content"],
            "normalized": {
                "title": "Governed workflow framework",
                "summary": "Initial evolution",
            },
            "search_projection": {},
            "stale_base_action": "rebase",
            "reason": "The governed current spec corrects the same object identity.",
        }

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        decide,
    )
    first = _process(
        engine,
        principal,
        _proposal(
            proposal_id="identity-rebind-first",
            content="# Evolution\n\nOriginal rationale.\n",
            local_revision=1,
        ),
    )
    rebound = _proposal(
        proposal_id="identity-rebind-second",
        content="# Evolution\n\nOriginal rationale.\n",
        local_revision=2,
        canonical_resource_id=first["canonical_resource_id"],
        base_revision=first["accepted_canonical_revision"],
        base_hash=first["accepted_canonical_content_hash"],
    )
    rebound["route_payload"]["change_kind"] = (
        "artifact_identity_rebind"
    )
    for target in (
        rebound["route_payload"]["design_object"],
        rebound["route_payload"]["manifest"],
    ):
        target["design_object_key"] = "governed-workflow-framework"
        target["canonical_name"] = "Governed workflow framework"
    rebound["proposal_payload_hash"] = proposal_payload_hash(rebound)

    second = _process(engine, principal, rebound)
    manifest = repository.get_manifest(first["canonical_resource_id"])

    assert second["canonical_resource_id"] == first[
        "canonical_resource_id"
    ]
    assert second["accepted_canonical_revision"] == 1
    assert repository.get_revision_metadata(
        first["canonical_resource_id"],
        2,
    ) is None
    assert manifest is not None
    assert manifest["design_object_key"] == (
        "governed-workflow-framework"
    )
    assert manifest["canonical_name"] == (
        "Governed workflow framework"
    )
    assert manifest["search_projection"]["subject"] == (
        "Governed workflow framework"
    )

    changed_member = deepcopy(rebound)
    changed_member["proposal_id"] = "identity-rebind-changed-member"
    changed_member["local_revision"] = 3
    updated_manifest = changed_member["route_payload"]["manifest"]
    updated_manifest["revision_ref"]["local_revision"] = 3
    updated_manifest["artifact_members"][0]["full_version_digest"] = sha256_text("updated artifact")
    changed_member["proposal_payload_hash"] = proposal_payload_hash(changed_member)
    third = _process(engine, principal, changed_member)
    assert third["accepted_canonical_revision"] == 2


def test_design_decision_retries_when_target_advances_before_commit_cas(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = CentralGeneratedAssetRepository(paths)
    strategy = DesignGeneratedRouteStrategy(
        CentralDesignCanonicalDecider(repository),
        artifact_member_resolver=lambda proposal, _principal: [
            {
                **dict(member),
                "artifact_ref": {
                    "identity_kind": "canonical_artifact",
                    "artifact_id": "cart_workflow",
                    "artifact_view_id": "cview_workflow",
                },
            }
            for member in dict(proposal["route_payload"])["manifest"][
                "artifact_members"
            ]
        ],
    )
    engine = GeneratedProposalEngine(
        repository,
        {"design_thinking": strategy},
    )
    principal = AuthenticatedPrincipal("u1", "e1", "team")
    llm_current_revisions: list[int] = []

    def decide(payload: dict) -> dict:
        current = payload["current"]
        if current is None:
            return {
                "decision": "new",
                "target_candidate_id": "",
                "merged_content": "",
                "normalized": {"summary": "Canonical workflow"},
                "search_projection": {},
                "stale_base_action": "conflict",
                "reason": "Create the first canonical revision.",
            }
        llm_current_revisions.append(int(current["canonical_revision"]))
        canonical_id = str(current["canonical_resource_id"])
        return {
            "decision": "evolve",
            "target_candidate_id": canonical_id,
            "merged_content": (
                str(current["content"])
                + "\n## Second\n\nSecond endpoint evidence.\n"
            ),
            "normalized": {"summary": "Merged canonical workflow"},
            "search_projection": {
                "subject": "Team workflow",
                "summary": "Merged canonical workflow",
            },
            "stale_base_action": "rebase",
            "reason": "Merge only against the revision actually observed.",
        }

    monkeypatch.setattr(
        "shared_context.central.design_canonical.central_design_canonical_json",
        decide,
    )
    first = _process(
        engine,
        principal,
        _proposal(
            proposal_id="design-race-first",
            content="# First\n\nInitial design.\n",
            local_revision=1,
        ),
    )
    pending = _proposal(
        proposal_id="design-race-second",
        content="# Second\n\nSecond endpoint evidence.\n",
        local_revision=2,
        canonical_resource_id=first["canonical_resource_id"],
        base_revision=first["accepted_canonical_revision"],
        base_hash=first["accepted_canonical_content_hash"],
    )
    engine.submit(principal, pending)
    original_execute = repository.coordinator.execute
    injected = False

    def execute_with_target_race(plan):
        nonlocal injected
        if not injected and plan.proposal_id == pending["proposal_id"]:
            injected = True
            current = repository.read(
                principal,
                first["canonical_resource_id"],
                exact_revision=1,
                operation="full_text",
            )
            concurrent_content = (
                str(current["content"])
                + "\n## Concurrent\n\nConcurrent evidence must survive.\n"
            )
            concurrent = _proposal(
                proposal_id="design-concurrent",
                content="# Concurrent proposal\n",
                local_revision=3,
                canonical_resource_id=first["canonical_resource_id"],
                base_revision=1,
                base_hash=str(current["content_hash"]),
            )
            repository.commit_revision(
                principal,
                concurrent,
                GeneratedRouteDecision(
                    route_decision_code="evolve",
                    canonical_resource_id=first["canonical_resource_id"],
                    content=concurrent_content,
                    manifest={
                        "summary": "Concurrent canonical workflow",
                    },
                    search_projection={
                        "subject": "Team workflow",
                        "summary": "Concurrent canonical workflow",
                    },
                    stale_base_action="conflict",
                    reason="Advance after the other semantic decision.",
                ),
            )
        return original_execute(plan)

    monkeypatch.setattr(
        repository.coordinator,
        "execute",
        execute_with_target_race,
    )
    claimed = engine.claim("design_thinking", "worker-race", limit=1)[0]
    lease_token = str(claimed["status"]["lease_token"])
    with pytest.raises(
        GeneratedDecisionStaleError,
        match="generated_semantic_decision_target_advanced",
    ):
        engine.process(
            principal,
            pending["proposal_id"],
            route_scope="design_thinking",
            lease_token=lease_token,
        )
    assert repository.coordinator.read_terminal_receipt(
        pending["proposal_id"]
    ) is None
    engine.mark_retryable(
        "design_thinking",
        pending["proposal_id"],
        lease_token=lease_token,
        error="GeneratedDecisionStaleError:target_advanced",
        retry_after_epoch=0,
    )

    retried = engine.claim("design_thinking", "worker-retry", limit=1)[0]
    completed = engine.process(
        principal,
        pending["proposal_id"],
        route_scope="design_thinking",
        lease_token=str(retried["status"]["lease_token"]),
    )
    assert completed["accepted_canonical_revision"] == 3
    final = repository.read(
        principal,
        first["canonical_resource_id"],
        exact_revision=3,
        operation="full_text",
    )
    assert "Concurrent evidence must survive." in final["content"]
    assert "Second endpoint evidence." in final["content"]
    assert llm_current_revisions == [1, 2]
