from __future__ import annotations

from pathlib import Path
from urllib.error import URLError

import pytest

from shared_context.contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from shared_context.contracts.models import Identity, LocalPolicies
from shared_context.contracts.paths import ContextPaths
from shared_context.plugin.artifact_registry import LocalArtifactRegistry
from shared_context.plugin.generated_assets import (
    GeneratedProposalOutbox,
    LocalGeneratedAssetRepository,
)
from shared_context.plugin.governance_sync import (
    GovernanceSyncService,
    GovernanceSyncUnavailableError,
)


def build_sync(tmp_path: Path, central) -> tuple[GovernanceSyncService, GeneratedProposalOutbox]:
    paths = ContextPaths(tmp_path / "local", tmp_path / "team")
    repository = LocalGeneratedAssetRepository(paths)
    outbox = GeneratedProposalOutbox(
        paths,
        "user_distillation",
        repository=repository,
    )
    service = GovernanceSyncService(
        central=central,
        generated_outboxes={"user_distillation": outbox},
        artifact_registry=LocalArtifactRegistry(tmp_path / "artifacts"),
        scope_directory=GovernedScopeDirectory(paths),
        policy_provider=LocalPolicies,
    )
    return service, outbox


def test_generated_projection_feed_advances_over_invisible_changes(tmp_path: Path) -> None:
    _, outbox = build_sync(tmp_path, object())
    result = outbox.sync_changes(
        [{"cursor": 2, "change_type": "visible_owner_change"}],
        scan_cursor=4,
        high_watermark=7,
    )
    assert result == {"cursor": 4, "applied": 1, "high_watermark": 7}
    assert outbox.store.read_json(
        outbox.sync_root / "change-feed.json", {}
    )["cursor"] == 4


class _FailingCentral:
    def __init__(self, error: Exception):
        self.error = error

    def generated_changes(self, _payload):
        raise self.error

    def governed_scope_catalog(self, _payload):
        raise self.error


def test_sync_distinguishes_authorization_from_unavailability(tmp_path: Path) -> None:
    identity = Identity(user_id="gz1001", local_device_id="device-a", team_id="team-a")
    denied, _ = build_sync(tmp_path / "denied", _FailingCentral(PermissionError("denied")))
    offline, _ = build_sync(tmp_path / "offline", _FailingCentral(URLError("offline")))

    denied_result = denied.sync_once(identity)
    offline_result = offline.sync_once(identity)

    assert denied_result["status"] == "authorization_failed"
    assert offline_result["status"] == "central_unavailable"


class _ArtifactReceiptCentral:
    def __init__(self, receipt: object, status: dict | None = None):
        self.receipt = receipt
        self.status = status
        self.submitted: list[dict] = []
        self.status_queries: list[str] = []

    def submit_artifact_command(self, command: dict) -> dict:
        self.submitted.append(dict(command))
        return {"status": "queued"}

    def artifact_command_receipt(self, command_id: str) -> object:
        assert command_id == "acmd-receipt-contract"
        return self.receipt

    def artifact_command_status(self, command_id: str) -> dict:
        self.status_queries.append(command_id)
        assert self.status is not None
        return dict(self.status)

    def pending_artifact_grant_directives(self) -> dict:
        return {"items": []}

    def artifact_changes(self, request: dict) -> dict:
        return {
            "items": [],
            "next_cursor": int(request["cursor"]),
            "has_more": False,
        }


class _ArtifactReceiptRegistry:
    command = {
        "command_id": "acmd-receipt-contract",
        "command_payload_hash": "sha256:" + "a" * 64,
        "operation": "publish_manifest",
        "status": "queued",
    }

    def __init__(self) -> None:
        self.status_updates: list[tuple[str, str, str]] = []
        self.receipts: list[dict] = []

    def list_commands(self, statuses) -> list[dict]:
        assert set(statuses) == {
            "queued",
            "leased",
            "retryable",
            "review_required",
        }
        return [dict(self.command)]

    def update_command_status(
        self,
        command_id: str,
        payload_hash: str,
        status: str,
    ) -> None:
        self.status_updates.append((command_id, payload_hash, status))

    def apply_terminal_receipt(self, receipt: dict) -> None:
        self.receipts.append(dict(receipt))


def _sync_artifact_receipt_contract(
    tmp_path: Path,
    central: _ArtifactReceiptCentral,
) -> tuple[dict, _ArtifactReceiptRegistry]:
    service, _ = build_sync(tmp_path, central)
    registry = _ArtifactReceiptRegistry()
    service.artifact_registry = registry  # type: ignore[assignment]
    result = service._sync_artifacts(
        AuthenticatedPrincipal.from_identity(
            Identity(
                user_id="gz1270",
                local_device_id="endpoint-a",
                team_id="team-a",
            )
        )
    )
    return result, registry


def test_artifact_not_ready_receipt_queries_and_tracks_current_status(
    tmp_path: Path,
) -> None:
    command = _ArtifactReceiptRegistry.command
    central = _ArtifactReceiptCentral(
        {"status": "not_ready"},
        {
            "command_id": command["command_id"],
            "command_payload_hash": command["command_payload_hash"],
            "operation": command["operation"],
            "status": "review_required",
        },
    )

    result, registry = _sync_artifact_receipt_contract(tmp_path, central)

    assert result["submitted"] == 1
    assert result["receipts"] == 0
    assert central.status_queries == [command["command_id"]]
    assert registry.status_updates == [
        (
            command["command_id"],
            command["command_payload_hash"],
            "review_required",
        )
    ]
    assert registry.receipts == []


def test_artifact_not_ready_status_race_applies_embedded_terminal_receipt(
    tmp_path: Path,
) -> None:
    command = _ArtifactReceiptRegistry.command
    terminal = {
        "command_id": command["command_id"],
        "command_payload_hash": command["command_payload_hash"],
        "terminal_status": "completed",
    }
    central = _ArtifactReceiptCentral(
        {"status": "not_ready"},
        {
            "command_id": command["command_id"],
            "command_payload_hash": command["command_payload_hash"],
            "operation": command["operation"],
            "status": "completed",
            "terminal_receipt": terminal,
        },
    )

    result, registry = _sync_artifact_receipt_contract(tmp_path, central)

    assert result["receipts"] == 1
    assert registry.status_updates == []
    assert registry.receipts == [terminal]


@pytest.mark.parametrize(
    "malformed_receipt",
    [
        {},
        {"status": "not_found"},
        {"status": "not_ready", "legacy": True},
        ["not_ready"],
    ],
)
def test_artifact_receipt_malformed_response_fails_closed_without_status_query(
    tmp_path: Path,
    malformed_receipt: object,
) -> None:
    central = _ArtifactReceiptCentral(malformed_receipt)

    with pytest.raises(
        GovernanceSyncUnavailableError,
        match="artifact_command_receipt_invalid",
    ):
        _sync_artifact_receipt_contract(tmp_path, central)

    assert central.status_queries == []


class _GrantCentral:
    def __init__(self, items: list[dict]):
        self.items = items
        self.acknowledgements: list[dict] = []

    def pending_artifact_grant_directives(self) -> dict:
        return {"items": self.items}

    def acknowledge_artifact_grant_directive(self, acknowledgement) -> dict:
        saved = dict(acknowledgement)
        self.acknowledgements.append(saved)
        return saved


class _GrantRegistry:
    def __init__(self, directive: dict):
        self.directive = directive
        self.calls: list[tuple[str, dict]] = []

    def get_record(self, local_artifact_id: str) -> dict:
        assert local_artifact_id == self.directive["local_artifact_id"]
        return {
            "local_artifact_id": local_artifact_id,
            "record_revision": self.directive[
                "expected_local_record_revision"
            ],
            "source_version": {
                "full_content_digest": self.directive[
                    "expected_full_content_digest"
                ]
            },
            "bindings": [
                {
                    "binding_id": self.directive["local_binding_id"],
                    "binding_status": "active",
                }
            ],
        }

    def _proof(self, kwargs: dict, state: str) -> dict:
        return {
            "grant_id": kwargs["grant_id"],
            "grant_revision": kwargs["grant_revision"],
            "canonical_resource_id": kwargs["canonical_resource_id"],
            "canonical_view_id": kwargs["canonical_view_id"],
            "canonical_view_revision": kwargs["canonical_view_revision"],
            "artifact_view_id": kwargs["artifact_view_id"],
            "artifact_view_revision": kwargs["artifact_view_revision"],
            "route_scope": kwargs["route_scope"],
            "governed_scope_ref": kwargs["governed_scope_ref"],
            "installation_state": state,
        }

    def install_scope_read_grant(self, _handle, **kwargs) -> dict:
        self.calls.append(("install", dict(kwargs)))
        return self._proof(kwargs, "prepared")

    def activate_scope_read_grant(self, **kwargs) -> dict:
        self.calls.append(("activate", dict(kwargs)))
        return self._proof(kwargs, "active")

    def withdraw_scope_read_grant(self, **kwargs) -> dict:
        self.calls.append(("withdraw", dict(kwargs)))
        return self._proof(kwargs, "withdrawn")


def _exact_grant_directive(action: str) -> dict:
    return {
        "action": action,
        "grant_id": "agrant_exact_view",
        "grant_revision": 4,
        "canonical_resource_id": "cart_exact",
        "canonical_view_id": "cview_exact",
        "canonical_view_revision": 6,
        "artifact_view_id": "aview_exact",
        "expected_artifact_view_revision": 7,
        "route_scope": "user_distillation",
        "governed_scope_ref": "owner:gz1270",
        "source_binding_id": "source-binding-exact",
        "local_artifact_id": "lart_exact",
        "local_binding_id": "bind_exact",
        "expected_source_binding_revision": 3,
        "expected_local_record_revision": 5,
        "expected_full_content_digest": "sha256:" + "a" * 64,
        "scope_ref": "team:team-a",
        "acl_version": 2,
        "scope_lifecycle_epoch": 9,
        "operations": ["summary", "full_text"],
        "directive_digest": "sha256:" + "b" * 64,
    }


def test_artifact_grant_sync_forwards_and_acknowledges_exact_view(
    tmp_path: Path,
) -> None:
    directive = _exact_grant_directive("install")
    central = _GrantCentral([directive])
    service, _ = build_sync(tmp_path, central)
    registry = _GrantRegistry(directive)
    service.artifact_registry = registry  # type: ignore[assignment]

    result = service._sync_artifact_grant_directives()

    assert result["processed_count"] == 1
    assert [name for name, _ in registry.calls] == ["install", "activate"]
    exact = {
        "canonical_resource_id": "cart_exact",
        "canonical_view_id": "cview_exact",
        "canonical_view_revision": 6,
        "artifact_view_id": "aview_exact",
        "artifact_view_revision": 7,
        "route_scope": "user_distillation",
        "governed_scope_ref": "owner:gz1270",
    }
    for _, kwargs in registry.calls:
        assert {key: kwargs[key] for key in exact} == exact
        assert "expected_artifact_view_revision" not in kwargs
    acknowledgement = central.acknowledgements[0]
    assert {key: acknowledgement[key] for key in exact} == exact
    assert acknowledgement["local_effect"]["installation_state"] == "active"
    assert {
        key: acknowledgement["local_effect"][key] for key in exact
    } == exact


def test_artifact_grant_withdraw_forwards_exact_view(tmp_path: Path) -> None:
    directive = _exact_grant_directive("withdraw")
    central = _GrantCentral([directive])
    service, _ = build_sync(tmp_path, central)
    registry = _GrantRegistry(directive)
    service.artifact_registry = registry  # type: ignore[assignment]

    result = service._sync_artifact_grant_directives()

    assert result["processed_count"] == 1
    assert [name for name, _ in registry.calls] == ["withdraw"]
    _, kwargs = registry.calls[0]
    assert kwargs["canonical_view_id"] == "cview_exact"
    assert kwargs["canonical_view_revision"] == 6
    assert kwargs["artifact_view_id"] == "aview_exact"
    assert kwargs["artifact_view_revision"] == 7
    assert kwargs["route_scope"] == "user_distillation"
    assert kwargs["governed_scope_ref"] == "owner:gz1270"
    assert central.acknowledgements[0]["effect"] == "withdrawn"


def test_missing_local_withdrawal_stays_pending_without_ack(tmp_path: Path) -> None:
    directive = _exact_grant_directive("withdraw")
    central = _GrantCentral([directive])
    service, _ = build_sync(tmp_path, central)
    registry = _GrantRegistry(directive)

    def missing(**_kwargs):
        raise KeyError("artifact_scope_grant_not_found")

    registry.withdraw_scope_read_grant = missing  # type: ignore[method-assign]
    service.artifact_registry = registry  # type: ignore[assignment]

    result = service._sync_artifact_grant_directives()

    assert result["processed_count"] == 0
    assert result["items"][0]["status"] == "retryable"
    assert central.acknowledgements == []
