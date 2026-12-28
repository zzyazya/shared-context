from __future__ import annotations

import json
import threading
from typing import Any, Callable, Mapping, Protocol, Sequence
from urllib.error import HTTPError, URLError

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    USER_OWNER_SYNC_CONTRACT,
)
from ..contracts.http_client import (
    RequestBudgetExceeded,
    current_request_budget,
)
from ..contracts.models import Identity
from ..contracts.models import LocalPolicies
from ..contracts.utils import now_iso, stable_id
from .artifact_registry import ArtifactHandle, ArtifactPrincipal, LocalArtifactRegistry
from .generated_assets import (
    GeneratedChangeFeedGapError,
    GeneratedChangeProposal,
    GeneratedProposalOutbox,
    GeneratedProposalReceipt,
    proposal_wire_payload,
)


class GovernanceCentralPort(Protocol):
    def governed_scope_catalog(self, request_payload: dict[str, Any]) -> dict[str, Any]: ...
    def submit_generated_proposal(self, proposal: dict[str, Any]) -> dict[str, Any]: ...
    def generated_proposal_status(
        self, route_scope: str, proposal_id: str, proposal_payload_hash: str
    ) -> dict[str, Any]: ...
    def generated_changes(self, request_payload: dict[str, Any]) -> dict[str, Any]: ...
    def generated_catalog(self, request_payload: dict[str, Any]) -> dict[str, Any]: ...
    def submit_artifact_command(self, command: dict[str, Any]) -> dict[str, Any]: ...
    def artifact_command_status(self, command_id: str) -> dict[str, Any]: ...
    def artifact_command_receipt(self, command_id: str) -> dict[str, Any]: ...
    def artifact_changes(self, request_payload: dict[str, Any]) -> dict[str, Any]: ...
    def artifact_catalog(self, request_payload: dict[str, Any]) -> dict[str, Any]: ...
    def pending_artifact_grant_directives(self) -> dict[str, Any]: ...
    def acknowledge_artifact_grant_directive(
        self, acknowledgement: Mapping[str, Any]
    ) -> dict[str, Any]: ...


class GovernanceSyncAuthorizationError(PermissionError):
    pass


class GovernanceSyncUnavailableError(ConnectionError):
    pass


_ARTIFACT_NON_TERMINAL_STATUSES = frozenset(
    {"queued", "leased", "retryable", "review_required"}
)
_ARTIFACT_TERMINAL_STATUSES = frozenset(
    {"completed", "rejected", "conflict", "cancelled"}
)


def _raise_if_request_budget_exhausted() -> None:
    budget = current_request_budget()
    if budget is not None:
        budget.raise_if_exhausted()


class GeneratedReceiptProjector(Protocol):
    """Route-owned projection invoked after the generic binding is durable."""

    def __call__(
        self,
        principal: AuthenticatedPrincipal,
        proposal: GeneratedChangeProposal,
        receipt: GeneratedProposalReceipt,
    ) -> Mapping[str, Any]: ...


class ArtifactBindingReconciler(Protocol):
    """Route-owned reconciliation after generic Artifact receipts are durable."""

    def __call__(
        self,
        principal: AuthenticatedPrincipal,
    ) -> Mapping[str, Any]: ...


class GovernanceSyncService:
    """Durable client sync for the single Generated and Artifact control planes."""

    def __init__(
        self,
        *,
        central: GovernanceCentralPort,
        generated_outboxes: Mapping[str, GeneratedProposalOutbox],
        artifact_registry: LocalArtifactRegistry,
        scope_directory: GovernedScopeDirectory,
        policy_provider: Callable[[], LocalPolicies],
        generated_receipt_projectors: Mapping[
            str, GeneratedReceiptProjector
        ] | None = None,
        artifact_binding_reconcilers: Mapping[
            str, ArtifactBindingReconciler
        ] | None = None,
        post_sync_maintenance: Callable[
            [Identity, Mapping[str, Any]], Mapping[str, Any]
        ]
        | None = None,
    ) -> None:
        self.central = central
        self.generated_outboxes = dict(generated_outboxes)
        self.artifact_registry = artifact_registry
        self.scope_directory = scope_directory
        self.policy_provider = policy_provider
        self.generated_receipt_projectors = dict(
            generated_receipt_projectors or {}
        )
        self.artifact_binding_reconcilers = dict(
            artifact_binding_reconcilers or {}
        )
        self.post_sync_maintenance = post_sync_maintenance
        unknown_projectors = set(self.generated_receipt_projectors).difference(
            self.generated_outboxes
        )
        if unknown_projectors:
            raise ValueError(
                "generated_receipt_projector_route_missing:"
                + ",".join(sorted(unknown_projectors))
            )
        first = next(iter(self.generated_outboxes.values()), None)
        if first is None:
            raise ValueError("generated_outboxes_required")
        self.store = first.store
        self.root = first.paths.runtime / "governance-sync"
        self.root.mkdir(parents=True, exist_ok=True)
        self._sync_lock = threading.Lock()

    def sync_once(self, identity: Identity) -> dict[str, Any]:
        with self._sync_lock:
            return self._sync_once_locked(identity)

    def _sync_once_locked(self, identity: Identity) -> dict[str, Any]:
        if not identity.user_id or not identity.local_device_id:
            raise ValueError("sync_identity_required")
        try:
            principal = AuthenticatedPrincipal.from_identity(identity)
            scopes = self.sync_scopes(identity)
            generated = {
                route_scope: self._sync_generated_route(
                    route_scope,
                    outbox,
                    principal,
                )
                for route_scope, outbox in sorted(self.generated_outboxes.items())
            }
            artifact = self._sync_artifacts(principal)
            projection_conflicts = sum(route["projection_conflicts"] for route in generated.values())
            result = {
                "status": "ok",
                "projection_conflicts": projection_conflicts,
                "scopes": scopes,
                "generated": generated,
                "artifact": artifact,
                "completed_at": now_iso(),
            }
        except Exception as exc:
            classified = classify_sync_failure(exc)
            result = {
                "status": classified[0],
                "reason": classified[1],
                "completed_at": now_iso(),
            }
        if self.post_sync_maintenance is not None:
            try:
                result["post_sync_maintenance"] = dict(
                    self.post_sync_maintenance(identity, result)
                )
            except Exception as exc:
                result["post_sync_maintenance"] = {
                    "status": "error",
                    "reason": f"{type(exc).__name__}:{exc}",
                    "retry_required": True,
                }
        self.store.write_json(self.root / "last-sync.json", result)
        return result

    def sync_artifacts_once(self, identity: Identity) -> dict[str, Any]:
        """Converge only Artifact commands, receipts, grants, and bindings.

        This short path is safe to poll while local commands are non-terminal;
        it never runs Routes, conversation governance, Generated LLM work, or
        full scope/catalog reconciliation.
        """

        if not identity.user_id or not identity.local_device_id:
            raise ValueError("sync_identity_required")
        with self._sync_lock:
            try:
                principal = AuthenticatedPrincipal.from_identity(identity)
                artifact = self._sync_artifacts(principal)
                result = {
                    "status": "ok",
                    "artifact": artifact,
                    "completed_at": now_iso(),
                }
            except Exception as exc:
                classified = classify_sync_failure(exc)
                result = {
                    "status": classified[0],
                    "reason": classified[1],
                    "completed_at": now_iso(),
                }
            self.store.write_json(
                self.root / "last-artifact-sync.json",
                result,
            )
            return result

    def sync_artifact_commands_once(
        self,
        identity: Identity,
        command_ids: Sequence[str],
    ) -> dict[str, Any]:
        """Advance only one caller-owned closed set of Artifact commands."""

        if not identity.user_id or not identity.local_device_id:
            raise ValueError("sync_identity_required")
        targets = tuple(dict.fromkeys(str(item) for item in command_ids if str(item)))
        budget = current_request_budget()
        if budget is None:
            acquired = self._sync_lock.acquire()
        else:
            budget.raise_if_exhausted()
            acquired = self._sync_lock.acquire(
                timeout=budget.remaining_seconds()
            )
        if not acquired:
            if budget is not None:
                budget.raise_if_exhausted()
            raise RequestBudgetExceeded("request_deadline_exceeded")
        try:
            try:
                _raise_if_request_budget_exhausted()
                principal = AuthenticatedPrincipal.from_identity(identity)
                artifact = self._sync_artifacts(
                    principal,
                    target_command_ids=targets,
                )
                result = {
                    "status": "ok",
                    "artifact": artifact,
                    "completed_at": now_iso(),
                }
            except RequestBudgetExceeded:
                raise
            except Exception as exc:
                classified = classify_sync_failure(exc)
                result = {
                    "status": classified[0],
                    "reason": classified[1],
                    "completed_at": now_iso(),
                }
            return result
        finally:
            self._sync_lock.release()

    def sync_scopes(self, identity: Identity) -> dict[str, Any]:
        principal = AuthenticatedPrincipal.from_identity(identity)
        cursor = 0
        expected_revision: int | None = None
        items: list[dict[str, Any]] = []
        while True:
            page = self.central.governed_scope_catalog(
                {
                    "cursor": cursor,
                    "limit": 200,
                    "expected_catalog_revision": expected_revision,
                }
            )
            if not isinstance(page, dict) or not isinstance(page.get("items"), list):
                raise GovernanceSyncUnavailableError("governed_scope_catalog_invalid")
            revision = int(page.get("catalog_revision", -1))
            if revision < 0:
                raise GovernanceSyncUnavailableError("governed_scope_catalog_revision_missing")
            if expected_revision is None:
                expected_revision = revision
            elif revision != expected_revision:
                raise GovernanceSyncUnavailableError("governed_scope_catalog_changed")
            items.extend(dict(item) for item in page["items"] if isinstance(item, dict))
            next_cursor = page.get("next_cursor")
            if next_cursor is None:
                break
            parsed_cursor = int(next_cursor)
            if parsed_cursor <= cursor:
                raise GovernanceSyncUnavailableError("governed_scope_catalog_cursor_invalid")
            cursor = parsed_cursor
        return self.scope_directory.replace_central_authorized_snapshot(
            principal,
            items,
            source_catalog_revision=int(expected_revision or 0),
        )

    def _sync_generated_route(
        self,
        route_scope: str,
        outbox: GeneratedProposalOutbox,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        submitted = 0
        receipts = 0
        rejected_invalid = 0
        remote_phases: dict[str, str] = {}
        for proposal in outbox.list_pending():
            status = outbox.get_status(proposal.proposal_id)
            if status is None or status.phase in {"queued", "retryable"}:
                try:
                    response = self.central.submit_generated_proposal(
                        proposal_wire_payload(proposal)
                    )
                except HTTPError as exc:
                    if int(exc.code) == 400:
                        _, reason = classify_sync_failure(exc)
                        outbox.record_receipt(
                            GeneratedProposalReceipt(
                                proposal_id=proposal.proposal_id,
                                proposal_payload_hash=proposal.proposal_payload_hash,
                                route_scope=route_scope,
                                outcome="rejected",
                                engine_action="no_commit",
                                route_decision_code="central_contract_rejected",
                                binding_action="unchanged",
                                owner_user_id=proposal.owner_user_id,
                                origin_endpoint_id=proposal.origin_endpoint_id,
                                local_resource_id=proposal.local_resource_id,
                                local_revision=proposal.local_revision,
                                local_content_hash=proposal.local_content_hash,
                                reason=reason,
                                completed_at=now_iso(),
                            ),
                            apply_binding=False,
                        )
                        rejected_invalid += 1
                        receipts += 1
                        continue
                    raise
                if response.get("status") in {"proposal_submitted", "terminal"}:
                    submitted += 1
            remote = self.central.generated_proposal_status(
                route_scope,
                proposal.proposal_id,
                proposal.proposal_payload_hash,
            )
            if isinstance(remote, dict):
                remote_phases[proposal.proposal_id] = str(
                    remote.get("phase", "")
                )
            terminal = remote.get("terminal_receipt") if isinstance(remote, dict) else None
            if isinstance(terminal, dict):
                outbox.record_receipt(terminal)
                receipts += 1
            elif isinstance(remote, dict) and remote.get("phase") in {
                "queued",
                "leased",
                "running",
                "retryable",
                "submitted",
            }:
                local = outbox.get_status(proposal.proposal_id)
                if local and local.phase not in {"leased", "running"}:
                    outbox.set_phase(
                        proposal.proposal_id,
                        str(remote["phase"]),
                        retry_after_epoch=int(remote.get("retry_after_epoch", 0) or 0),
                        last_error=str(remote.get("last_error", "")),
                    )

        cursor_state = self.store.read_json(
            outbox.sync_root / "change-feed.json",
            {"cursor": 0},
        )
        cursor = int(cursor_state.get("cursor", 0) or 0)
        change_request: dict[str, Any] = {
            "route_scope": route_scope,
            "cursor": cursor,
            "limit": 500,
        }
        if route_scope == "user_distillation":
            change_request["sync_contract"] = USER_OWNER_SYNC_CONTRACT
        page = self.central.generated_changes(change_request)
        reconciled = False
        if page.get("gap") or page.get("requires_catalog_reconcile"):
            self._reconcile_generated_catalog(route_scope, outbox)
            reconciled = True
        else:
            try:
                outbox.sync_changes(
                    page.get("changes", []),
                    scan_cursor=int(page.get("cursor", cursor) or cursor),
                    high_watermark=int(page.get("high_watermark", cursor) or cursor),
                )
            except GeneratedChangeFeedGapError:
                self._reconcile_generated_catalog(route_scope, outbox)
                reconciled = True
        projection_results: list[dict[str, Any]] = []
        projector = self.generated_receipt_projectors.get(route_scope)
        if projector is not None:
            for proposal, receipt in outbox.list_receipts():
                projection_results.append(
                    dict(projector(principal, proposal, receipt))
                )
        pending = outbox.list_pending()
        phase_counts: dict[str, int] = {}
        for proposal in pending:
            local_status = outbox.get_status(proposal.proposal_id)
            phase = remote_phases.get(proposal.proposal_id) or str(
                local_status.phase if local_status is not None else "unknown"
            )
            phase_counts[phase] = phase_counts.get(phase, 0) + 1
        terminal_failure_count = int(phase_counts.get("failed", 0))
        conflicts = sum(item.get("status") == "conflict" for item in projection_results)
        return {
            "submitted": submitted,
            "receipts": receipts,
            "rejected_invalid": rejected_invalid,
            "catalog_reconciled": reconciled,
            "receipt_projections": projection_results,
            "projection_conflicts": conflicts,
            "pending_count": len(pending),
            "terminal_failure_count": terminal_failure_count,
            "phase_counts": phase_counts,
            "converged": not pending and not conflicts,
            "retry_required": bool(pending),
        }

    def _reconcile_generated_catalog(
        self,
        route_scope: str,
        outbox: GeneratedProposalOutbox,
    ) -> None:
        cursor = 0
        snapshot_id = ""
        while True:
            catalog_request: dict[str, Any] = {
                "route_scope": route_scope,
                "cursor": cursor,
                "limit": 200,
                "catalog_snapshot_id": snapshot_id,
            }
            if route_scope == "user_distillation":
                catalog_request["sync_contract"] = USER_OWNER_SYNC_CONTRACT
            page = self.central.generated_catalog(catalog_request)
            snapshot_id = str(page["catalog_snapshot_id"])
            next_cursor = page.get("next_cursor")
            outbox.apply_catalog_page(
                catalog_snapshot_id=snapshot_id,
                page_cursor=cursor,
                items=list(page.get("items", [])),
                next_cursor=int(next_cursor) if next_cursor is not None else None,
                reconciliation_high_watermark=int(
                    page.get("reconciliation_high_watermark", 0) or 0
                ),
            )
            if next_cursor is None:
                return
            cursor = int(next_cursor)

    def _sync_artifacts(
        self,
        principal: AuthenticatedPrincipal,
        *,
        target_command_ids: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        _raise_if_request_budget_exhausted()
        submitted = 0
        receipts = 0
        if target_command_ids is None:
            reconcile_fn = getattr(
                self.artifact_registry,
                "reconcile_same_digest_stale_bound_views",
                None,
            )
            if callable(reconcile_fn):
                reconcile_fn(
                    ArtifactPrincipal(principal.user_id, principal.endpoint_id)
                )
            target_commands: list[dict[str, Any]] | None = None
            commands = self.artifact_registry.list_commands(
                statuses=sorted(_ARTIFACT_NON_TERMINAL_STATUSES)
            )
        else:
            target_commands = []
            for command_id in target_command_ids:
                _raise_if_request_budget_exhausted()
                command = self.artifact_registry.get_command(command_id)
                if command is None:
                    raise GovernanceSyncUnavailableError(
                        "artifact_target_command_missing"
                    )
                target_commands.append(command)
            target_commands.sort(
                key=lambda command: int(command["command_sequence"])
            )
            commands = [
                command
                for command in target_commands
                if command["status"] in _ARTIFACT_NON_TERMINAL_STATUSES
            ]
        for command in commands:
            _raise_if_request_budget_exhausted()
            if command["status"] in {"queued", "retryable"}:
                self.central.submit_artifact_command(command)
                submitted += 1
            _raise_if_request_budget_exhausted()
            receipt = self.central.artifact_command_receipt(str(command["command_id"]))
            _raise_if_request_budget_exhausted()
            if not isinstance(receipt, dict):
                raise GovernanceSyncUnavailableError(
                    "artifact_command_receipt_invalid"
                )
            if "terminal_status" in receipt:
                self.artifact_registry.apply_terminal_receipt(receipt)
                receipts += 1
                continue
            if receipt != {"status": "not_ready"}:
                raise GovernanceSyncUnavailableError(
                    "artifact_command_receipt_invalid"
                )
            remote = self.central.artifact_command_status(str(command["command_id"]))
            _raise_if_request_budget_exhausted()
            if not isinstance(remote, dict):
                raise GovernanceSyncUnavailableError(
                    "artifact_command_status_invalid"
                )
            if (
                str(remote.get("command_id", ""))
                != str(command["command_id"])
                or str(remote.get("command_payload_hash", ""))
                != str(command["command_payload_hash"])
                or str(remote.get("operation", ""))
                != str(command["operation"])
            ):
                raise GovernanceSyncUnavailableError(
                    "artifact_command_status_identity_invalid"
                )
            phase = str(remote.get("status", ""))
            if phase in _ARTIFACT_NON_TERMINAL_STATUSES:
                if "terminal_receipt" in remote:
                    raise GovernanceSyncUnavailableError(
                        "artifact_command_status_terminal_receipt_invalid"
                    )
                self.artifact_registry.update_command_status(
                    str(command["command_id"]),
                    str(command["command_payload_hash"]),
                    phase,
                )
                continue
            if phase in _ARTIFACT_TERMINAL_STATUSES:
                status_receipt = remote.get("terminal_receipt")
                if (
                    not isinstance(status_receipt, dict)
                    or str(status_receipt.get("terminal_status", ""))
                    != phase
                ):
                    raise GovernanceSyncUnavailableError(
                        "artifact_command_status_terminal_receipt_invalid"
                    )
                self.artifact_registry.apply_terminal_receipt(status_receipt)
                receipts += 1
                continue
            raise GovernanceSyncUnavailableError(
                "artifact_command_status_invalid"
            )

        _raise_if_request_budget_exhausted()
        grant_directives = self._sync_artifact_grant_directives(
            target_local_artifact_ids=(
                {
                    str(command["local_artifact_id"])
                    for command in target_commands
                }
                if target_commands is not None
                else None
            )
        )
        _raise_if_request_budget_exhausted()

        if target_command_ids is None:
            pending_count = len(
                self.artifact_registry.list_commands(
                    statuses=sorted(_ARTIFACT_NON_TERMINAL_STATUSES)
                )
            )
        else:
            pending_count = 0
            for command_id in target_command_ids:
                _raise_if_request_budget_exhausted()
                command = self.artifact_registry.get_command(command_id)
                if (
                    command is not None
                    and command["status"]
                    in _ARTIFACT_NON_TERMINAL_STATUSES
                ):
                    pending_count += 1
            _raise_if_request_budget_exhausted()

        if target_command_ids is not None:
            return {
                "submitted": submitted,
                "receipts": receipts,
                "pending_count": pending_count,
                "grant_directives": grant_directives,
                "catalog_reconciled": False,
                "binding_reconciliations": {},
                "targeted_command_sync": True,
                "artifact_feed_sync": "not_required_for_target_barrier",
            }

        state = self.store.read_json(self.root / "artifact-feed.json", {"cursor": 0})
        cursor = int(state.get("cursor", 0) or 0)
        while True:
            changes = self.central.artifact_changes({"cursor": cursor, "limit": 500})
            for item in changes.get("items", []):
                change_cursor = int(item.get("change_cursor", 0) or 0)
                if change_cursor <= cursor:
                    continue
                self.store.write_json(
                    self.root / "artifact-changes" / f"{change_cursor}.json",
                    item,
                )
            next_cursor = int(changes.get("next_cursor", cursor) or cursor)
            if next_cursor < cursor:
                self._reconcile_artifact_catalog()
                return {
                    "submitted": submitted,
                    "receipts": receipts,
                    "pending_count": pending_count,
                    "grant_directives": grant_directives,
                    "catalog_reconciled": True,
                    "binding_reconciliations": (
                        self._reconcile_artifact_bindings(principal)
                    ),
                }
            cursor = next_cursor
            self.store.write_json(
                self.root / "artifact-feed.json",
                {"cursor": cursor, "updated_at": now_iso()},
            )
            if not changes.get("has_more"):
                break
        return {
            "submitted": submitted,
            "receipts": receipts,
            "pending_count": pending_count,
            "grant_directives": grant_directives,
            "catalog_reconciled": False,
            "binding_reconciliations": (
                self._reconcile_artifact_bindings(principal)
            ),
        }

    def _reconcile_artifact_bindings(
        self,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        return {
            route_scope: dict(reconciler(principal))
            for route_scope, reconciler in sorted(
                self.artifact_binding_reconcilers.items()
            )
        }

    def _sync_artifact_grant_directives(
        self,
        *,
        target_local_artifact_ids: set[str] | None = None,
    ) -> dict[str, Any]:
        _raise_if_request_budget_exhausted()
        response = self.central.pending_artifact_grant_directives()
        _raise_if_request_budget_exhausted()
        if not isinstance(response, dict) or not isinstance(
            response.get("items"), list
        ):
            raise GovernanceSyncUnavailableError(
                "artifact_grant_directives_invalid"
            )
        raw_items = list(response["items"])
        validated_items: list[Mapping[str, Any]] = []
        for raw in raw_items:
            _raise_if_request_budget_exhausted()
            if (
                not isinstance(raw, Mapping)
                or not str(raw.get("local_artifact_id", "")).strip()
            ):
                raise GovernanceSyncUnavailableError(
                    "artifact_grant_directive_identity_invalid"
                )
            validated_items.append(raw)
        if target_local_artifact_ids is None:
            selected_items = validated_items
        else:
            selected_items = []
            for raw in validated_items:
                _raise_if_request_budget_exhausted()
                if (
                    str(raw.get("local_artifact_id", ""))
                    in target_local_artifact_ids
                ):
                    selected_items.append(raw)
        policies = self.policy_provider()
        results: list[dict[str, Any]] = []
        for raw in selected_items:
            _raise_if_request_budget_exhausted()
            directive = dict(raw)
            grant_id = str(directive.get("grant_id", ""))
            grant_revision = int(directive.get("grant_revision", 0) or 0)
            canonical_resource_id = str(
                directive.get("canonical_resource_id", "")
            )
            canonical_view_id = str(directive.get("canonical_view_id", ""))
            canonical_view_revision = int(
                directive.get("canonical_view_revision", 0) or 0
            )
            artifact_view_id = str(directive.get("artifact_view_id", ""))
            artifact_view_revision = int(
                directive.get("expected_artifact_view_revision", 0) or 0
            )
            route_scope = str(directive.get("route_scope", ""))
            governed_scope_ref = str(
                directive.get("governed_scope_ref", "")
            )
            source_binding_id = str(
                directive.get("source_binding_id", "")
            )
            action = str(directive.get("action", ""))
            try:
                if action == "install":
                    record = self.artifact_registry.get_record(
                        str(directive.get("local_artifact_id", ""))
                    )
                    rebound_binding_id = ""
                    if record is None:
                        rebound = self.artifact_registry.rebind_orphan_grant_record(
                            expected_full_content_digest=str(
                                directive.get("expected_full_content_digest", "")
                            ),
                            canonical_resource_id=canonical_resource_id,
                            canonical_view_id=canonical_view_id,
                            canonical_view_revision=canonical_view_revision,
                            artifact_view_id=artifact_view_id,
                            artifact_view_revision=artifact_view_revision,
                            route_scope=route_scope,
                            governed_scope_ref=governed_scope_ref,
                            source_binding_id=source_binding_id,
                            source_binding_revision=int(
                                directive.get(
                                    "expected_source_binding_revision", 0
                                )
                                or 0
                            ),
                            canonical_record_revision=int(
                                directive.get("canonical_record_revision", 1) or 1
                            ),
                        )
                        if rebound is not None:
                            record, rebound_binding_id = rebound
                    if record is None:
                        raise KeyError("artifact_grant_local_record_missing")
                    if not rebound_binding_id and (
                        int(record.get("record_revision", 0) or 0)
                        != int(
                            directive.get(
                                "expected_local_record_revision", 0
                            )
                            or 0
                        )
                        or str(
                            dict(record.get("source_version", {})).get(
                                "full_content_digest", ""
                            )
                        )
                        != str(
                            directive.get("expected_full_content_digest", "")
                        )
                    ):
                        raise ValueError("artifact_grant_local_version_stale")
                    local_binding_id = rebound_binding_id or str(
                        directive.get("local_binding_id", "")
                    )
                    binding = next(
                        (
                            item
                            for item in record.get("bindings", [])
                            if item.get("binding_id") == local_binding_id
                            and item.get("binding_status") == "active"
                        ),
                        None,
                    )
                    if binding is None:
                        raise ValueError("artifact_grant_local_binding_stale")
                    self.artifact_registry.install_scope_read_grant(
                        ArtifactHandle(
                            str(record["local_artifact_id"]),
                            int(record["record_revision"]),
                            local_binding_id,
                            str(
                                record["source_version"][
                                    "full_content_digest"
                                ]
                            ),
                        ),
                        grant_id=grant_id,
                        grant_revision=grant_revision,
                        canonical_resource_id=canonical_resource_id,
                        canonical_view_id=canonical_view_id,
                        canonical_view_revision=canonical_view_revision,
                        artifact_view_id=artifact_view_id,
                        artifact_view_revision=artifact_view_revision,
                        route_scope=route_scope,
                        governed_scope_ref=governed_scope_ref,
                        source_binding_id=source_binding_id,
                        source_binding_revision=int(
                            directive.get(
                                "expected_source_binding_revision", 0
                            )
                            or 0
                        ),
                        scope_ref=str(directive.get("scope_ref", "")),
                        acl_version=int(
                            directive.get("acl_version", 0) or 0
                        ),
                        scope_lifecycle_epoch=int(
                            directive.get("scope_lifecycle_epoch", 0) or 0
                        ),
                        operations=[
                            str(item)
                            for item in directive.get("operations", [])
                        ],
                        directive_digest=str(
                            directive.get("directive_digest", "")
                        ),
                        command_id=stable_id(
                            "artifact-grant-directive",
                            f"{grant_id}:{grant_revision}:{source_binding_id}",
                        ),
                        command_payload_hash=str(
                            directive.get("directive_digest", "")
                        ),
                        workspace_index_enabled=policies.workspace_index_enabled,
                        artifact_index_enabled=policies.artifact_index_enabled,
                        owner_read_through_enabled=policies.owner_read_through_enabled,
                    )
                    local_effect = self.artifact_registry.activate_scope_read_grant(
                        grant_id=grant_id,
                        grant_revision=grant_revision,
                        canonical_resource_id=canonical_resource_id,
                        canonical_view_id=canonical_view_id,
                        canonical_view_revision=canonical_view_revision,
                        artifact_view_id=artifact_view_id,
                        artifact_view_revision=artifact_view_revision,
                        route_scope=route_scope,
                        governed_scope_ref=governed_scope_ref,
                        directive_digest=str(
                            directive.get("directive_digest", "")
                        ),
                    )
                    effect = "installed"
                elif action == "withdraw":
                    local_effect = (
                        self.artifact_registry.withdraw_scope_read_grant(
                            grant_id=grant_id,
                            grant_revision=grant_revision,
                            canonical_resource_id=canonical_resource_id,
                            canonical_view_id=canonical_view_id,
                            canonical_view_revision=canonical_view_revision,
                            artifact_view_id=artifact_view_id,
                            artifact_view_revision=artifact_view_revision,
                            route_scope=route_scope,
                            governed_scope_ref=governed_scope_ref,
                            directive_digest=str(
                                directive.get("directive_digest", "")
                            ),
                        )
                    )
                    effect = "withdrawn"
                else:
                    raise ValueError("artifact_grant_directive_action_invalid")
                acknowledgement = {
                    "grant_id": grant_id,
                    "grant_revision": grant_revision,
                    "canonical_resource_id": canonical_resource_id,
                    "canonical_view_id": canonical_view_id,
                    "canonical_view_revision": canonical_view_revision,
                    "artifact_view_id": artifact_view_id,
                    "artifact_view_revision": artifact_view_revision,
                    "route_scope": route_scope,
                    "governed_scope_ref": governed_scope_ref,
                    "source_binding_id": source_binding_id,
                    "directive_digest": str(
                        directive.get("directive_digest", "")
                    ),
                    "effect": effect,
                    "local_effect": local_effect,
                }
                self.central.acknowledge_artifact_grant_directive(
                    acknowledgement
                )
                _raise_if_request_budget_exhausted()
                results.append(
                    {
                        "grant_id": grant_id,
                        "grant_revision": grant_revision,
                        "source_binding_id": source_binding_id,
                        "status": effect,
                        "local_state": str(
                            local_effect.get("installation_state", "")
                        ),
                    }
                )
            except RequestBudgetExceeded:
                raise
            except Exception as exc:
                results.append(
                    {
                        "grant_id": grant_id,
                        "grant_revision": grant_revision,
                        "source_binding_id": source_binding_id,
                        "status": "retryable",
                        "reason": f"{type(exc).__name__}:{exc}",
                    }
                )
        return {
            "pending_count": len(selected_items),
            "processed_count": sum(
                1 for item in results if item.get("status") != "retryable"
            ),
            "unrelated_count": len(raw_items) - len(selected_items),
            "items": results,
        }

    def _reconcile_artifact_catalog(self) -> None:
        cursor = ""
        high: int | None = None
        snapshot_id = ""
        visible_ids: set[str] = set()
        while True:
            page = self.central.artifact_catalog(
                {
                    "cursor": cursor,
                    "limit": 200,
                    "reconciliation_high_watermark": high,
                    "catalog_snapshot_id": snapshot_id,
                }
            )
            if high is None:
                high = int(page.get("reconciliation_high_watermark", 0) or 0)
                snapshot_id = str(page.get("catalog_snapshot_id", ""))
            for item in page.get("items", []):
                canonical_id = str(item.get("canonical_resource_id", ""))
                if canonical_id:
                    visible_ids.add(canonical_id)
                    self.store.write_json(
                        self.root / "artifact-catalog" / f"{canonical_id}.json",
                        item,
                    )
            if not page.get("has_more"):
                break
            cursor = str(page.get("next_cursor", ""))
        self.store.write_json(
            self.root / "artifact-catalog.json",
            {
                "canonical_resource_ids": sorted(visible_ids),
                "reconciliation_high_watermark": int(high or 0),
                "updated_at": now_iso(),
            },
        )
        self.store.write_json(
            self.root / "artifact-feed.json",
            {"cursor": int(high or 0), "updated_at": now_iso()},
        )


def classify_sync_failure(exc: Exception) -> tuple[str, str]:
    if isinstance(exc, GovernanceSyncAuthorizationError):
        return "authorization_failed", str(exc)
    if isinstance(exc, (PermissionError,)):
        return "authorization_failed", f"{type(exc).__name__}:{exc}"
    if isinstance(exc, HTTPError):
        reason = f"HTTPError:{exc.code}"
        try:
            payload = json.loads(exc.read().decode("utf-8"))
            detail = str(payload.get("error") or payload.get("reason") or "").strip()
            if detail:
                reason = f"{reason}:{detail}"
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            pass
        if int(exc.code) in {401, 403}:
            return "authorization_failed", reason
        return "central_error", reason
    if isinstance(exc, (GovernanceSyncUnavailableError, URLError, TimeoutError, ConnectionError)):
        return "central_unavailable", f"{type(exc).__name__}:{exc}"
    return "sync_failed", f"{type(exc).__name__}:{exc}"
