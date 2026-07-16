from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from ...contracts.paths import ContextPaths
from ...contracts.generated_proposal import generated_proposal_payload_hash
from ...contracts.storage import JsonStore
from ...contracts.utils import now_iso, sha256_text, to_plain
from .models import (
    GeneratedChangeProposal,
    GeneratedProposalReceipt,
    ProposalStatus,
    model_from_dict,
)
from .repository import LocalGeneratedAssetRepository


class GeneratedProposalConflictError(RuntimeError):
    pass


class GeneratedChangeFeedGapError(RuntimeError):
    pass


class GeneratedProposalOutbox:
    """Durable proposal outbox with separate non-terminal and terminal state."""

    _NON_TERMINAL_PHASES = {
        "queued",
        "leased",
        "running",
        "retryable",
        "submitted",
    }
    _TERMINAL_OUTCOMES = {"completed", "review_required", "rejected"}

    def __init__(
        self,
        paths: ContextPaths | Path,
        route_scope: str,
        *,
        store: JsonStore | None = None,
        repository: LocalGeneratedAssetRepository | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.store = store or JsonStore(self.paths)
        self.route_scope = route_scope
        self.repository = repository or LocalGeneratedAssetRepository(self.paths, store=self.store)
        self.outbox_root = self.paths.root / "queue" / "generated-proposals" / route_scope
        self.status_root = self.paths.root / "runtime" / "generated-proposals" / route_scope / "status"
        self.receipts_root = self.paths.root / "resources" / "generated-proposals" / route_scope / "receipts"
        self.sync_root = self.paths.root / "runtime" / "generated-proposals" / route_scope / "sync"
        self.purge_root = self.paths.root / "runtime" / "generated-proposals" / route_scope / "purges"
        for path in (self.outbox_root, self.status_root, self.receipts_root, self.sync_root, self.purge_root):
            path.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def allocate_proposal_id() -> str:
        return f"proposal_{uuid.uuid4().hex}"

    def enqueue(self, proposal: GeneratedChangeProposal | dict[str, Any]) -> GeneratedChangeProposal:
        value = proposal_wire_payload(proposal)
        if value.get("route_scope") != self.route_scope:
            raise ValueError("generated_proposal_route_scope_mismatch")
        candidate = model_from_dict(GeneratedChangeProposal, value)
        actual_hash = proposal_payload_hash(candidate)
        if candidate.proposal_payload_hash and candidate.proposal_payload_hash != actual_hash:
            raise GeneratedProposalConflictError("generated_proposal_payload_hash_mismatch")
        candidate.proposal_payload_hash = actual_hash
        stored_candidate = proposal_wire_payload(candidate)
        self._validate_fixed_local_revision(candidate)
        path = self._proposal_path(candidate.proposal_id, actual_hash)
        with self.store.lock():
            self._validate_fixed_local_revision(candidate)
            existing_paths = list(self.outbox_root.glob(f"{candidate.proposal_id}-*.json"))
            for existing_path in existing_paths:
                if existing_path != path:
                    raise GeneratedProposalConflictError("generated_proposal_id_conflict")
            if path.exists():
                stored = self.store.read_json(path, None)
                if stored != stored_candidate:
                    raise GeneratedProposalConflictError("immutable_generated_proposal_conflict")
                return model_from_dict(GeneratedChangeProposal, stored)
            self.store.write_json(path, stored_candidate)
            self.store.write_json(
                self._status_path(candidate.proposal_id),
                ProposalStatus(
                    proposal_id=candidate.proposal_id,
                    proposal_payload_hash=actual_hash,
                    route_scope=self.route_scope,
                    phase="queued",
                    status_cursor=self._next_status_cursor_unlocked(),
                ),
            )
        return candidate

    def get(self, proposal_id: str) -> GeneratedChangeProposal | None:
        paths = list(self.outbox_root.glob(f"{proposal_id}-*.json"))
        if not paths:
            return None
        if len(paths) != 1:
            raise GeneratedProposalConflictError("generated_proposal_id_conflict")
        return model_from_dict(GeneratedChangeProposal, self.store.read_json(paths[0], {}))

    def get_status(self, proposal_id: str) -> ProposalStatus | None:
        value = self.store.read_json(self._status_path(proposal_id), None)
        return model_from_dict(ProposalStatus, value) if value else None

    def get_receipt(self, proposal_id: str) -> GeneratedProposalReceipt | None:
        value = self.store.read_json(self._receipt_path(proposal_id), None)
        return model_from_dict(GeneratedProposalReceipt, value) if value else None

    def list_receipts(
        self,
    ) -> list[tuple[GeneratedChangeProposal, GeneratedProposalReceipt]]:
        """Return locally attributable terminal receipts in deterministic order.

        Route-specific read models may project these receipts after the generic
        Generated binding has been applied.  A receipt whose immutable local
        Proposal no longer exists (for example a locally purged rejected
        Proposal) is deliberately not attributable and therefore not exposed.
        """

        result: list[tuple[GeneratedChangeProposal, GeneratedProposalReceipt]] = []
        for path in sorted(self.receipts_root.rglob("*.json")):
            value = self.store.read_json(path, None)
            if not value:
                continue
            receipt = model_from_dict(GeneratedProposalReceipt, value)
            proposal = self.get(receipt.proposal_id)
            if proposal is None:
                continue
            result.append((proposal, receipt))
        return result

    def list_pending(self) -> list[GeneratedChangeProposal]:
        result: list[GeneratedChangeProposal] = []
        for path in sorted(self.outbox_root.glob("*.json")):
            value = self.store.read_json(path, None)
            if not value or self.get_receipt(str(value.get("proposal_id", ""))):
                continue
            result.append(model_from_dict(GeneratedChangeProposal, value))
        return result

    def purge_local_resource_payloads(
        self,
        local_resource_id: str,
        *,
        reason: str = "local_resource_deleted",
    ) -> dict[str, Any]:
        """Remove every queued semantic payload for one deleted local asset.

        A minimal rejected receipt remains as the anti-replay fact; the immutable
        proposed body and non-terminal status do not.
        """

        if not local_resource_id:
            raise ValueError("generated_purge_local_resource_id_required")
        effect_path = self.purge_root / f"{sha256_text(local_resource_id).removeprefix('sha256:')}.json"
        with self.store.lock():
            effect = self.store.read_json(effect_path, None)
            if effect:
                if effect.get("local_resource_id") != local_resource_id or effect.get("reason") != reason:
                    raise GeneratedProposalConflictError("generated_proposal_purge_effect_conflict")
            else:
                targets: list[dict[str, str]] = []
                for path in sorted(self.outbox_root.glob("*.json")):
                    value = self.store.read_json(path, None)
                    if not value or value.get("local_resource_id") != local_resource_id:
                        continue
                    proposal = model_from_dict(GeneratedChangeProposal, value)
                    targets.append(
                        {
                            "proposal_id": proposal.proposal_id,
                            "proposal_payload_hash": proposal.proposal_payload_hash,
                            "owner_user_id": proposal.owner_user_id,
                            "origin_endpoint_id": proposal.origin_endpoint_id,
                            "local_resource_id": proposal.local_resource_id,
                            "local_revision": proposal.local_revision,
                            "local_content_hash": proposal.local_content_hash,
                            "completed_at": now_iso(),
                        }
                    )
                effect = {
                    "local_resource_id": local_resource_id,
                    "reason": reason,
                    "state": "prepared",
                    "targets": targets,
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                self.store.write_json(effect_path, effect)

        for target in effect.get("targets", []):
            proposal_id = str(target["proposal_id"])
            if self.get_receipt(proposal_id) is None:
                self.record_receipt(
                    GeneratedProposalReceipt(
                        proposal_id=proposal_id,
                        proposal_payload_hash=str(target["proposal_payload_hash"]),
                        route_scope=self.route_scope,
                        outcome="rejected",
                        engine_action="no_commit",
                        route_decision_code="local_delete",
                        binding_action="unchanged",
                        owner_user_id=str(target["owner_user_id"]),
                        origin_endpoint_id=str(
                            target["origin_endpoint_id"]
                        ),
                        local_resource_id=str(target["local_resource_id"]),
                        local_revision=int(target["local_revision"]),
                        local_content_hash=str(
                            target["local_content_hash"]
                        ),
                        reason=reason,
                        completed_at=str(target["completed_at"]),
                    ),
                    apply_binding=False,
                )
            for path in self.outbox_root.glob(f"{proposal_id}-*.json"):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            try:
                self._status_path(proposal_id).unlink()
            except FileNotFoundError:
                pass

        result = {
            "local_resource_id": local_resource_id,
            "purged_proposal_ids": sorted(str(item["proposal_id"]) for item in effect.get("targets", [])),
        }
        with self.store.lock():
            effect["state"] = "completed"
            effect["result"] = result
            effect["updated_at"] = now_iso()
            self.store.write_json(effect_path, effect)
        return result

    def claim(
        self,
        worker_id: str,
        *,
        limit: int = 10,
        lease_seconds: int = 300,
        now_epoch: int | None = None,
    ) -> list[tuple[GeneratedChangeProposal, ProposalStatus]]:
        if not worker_id:
            raise ValueError("generated_proposal_worker_required")
        current_epoch = int(time.time()) if now_epoch is None else int(now_epoch)
        claimed: list[tuple[GeneratedChangeProposal, ProposalStatus]] = []
        with self.store.lock():
            for proposal in self.list_pending():
                if len(claimed) >= max(1, min(int(limit), 100)):
                    break
                status = self._read_status_unlocked(proposal)
                lease_stale = (
                    status.phase in {"leased", "running"}
                    and status.lease_expires_at_epoch <= current_epoch
                )
                ready = (
                    status.phase == "queued"
                    or status.phase == "retryable" and status.retry_after_epoch <= current_epoch
                    or lease_stale
                )
                if not ready:
                    continue
                status.phase = "leased"
                status.attempts += 1
                status.worker_id = worker_id
                status.lease_token = uuid.uuid4().hex
                status.lease_expires_at_epoch = current_epoch + max(1, int(lease_seconds))
                status.retry_after_epoch = 0
                status.last_error = ""
                status.status_cursor = self._next_status_cursor_unlocked()
                status.updated_at = now_iso()
                self.store.write_json(self._status_path(proposal.proposal_id), status)
                claimed.append((proposal, status))
        return claimed

    def set_phase(
        self,
        proposal_id: str,
        phase: str,
        *,
        lease_token: str = "",
        retry_after_epoch: int = 0,
        last_error: str = "",
    ) -> ProposalStatus:
        if phase not in self._NON_TERMINAL_PHASES:
            raise ValueError("generated_proposal_nonterminal_phase_required")
        proposal = self.get(proposal_id)
        if proposal is None:
            raise FileNotFoundError("generated_proposal_not_found")
        if self.get_receipt(proposal_id) is not None:
            raise GeneratedProposalConflictError("generated_proposal_already_terminal")
        with self.store.lock():
            status = self._read_status_unlocked(proposal)
            if status.lease_token and lease_token != status.lease_token:
                raise GeneratedProposalConflictError("generated_proposal_lease_conflict")
            status.phase = phase
            status.retry_after_epoch = int(retry_after_epoch)
            status.last_error = str(last_error)[:1000]
            if phase not in {"leased", "running"}:
                status.worker_id = ""
                status.lease_token = ""
                status.lease_expires_at_epoch = 0
            status.status_cursor = self._next_status_cursor_unlocked()
            status.updated_at = now_iso()
            self.store.write_json(self._status_path(proposal_id), status)
            return status

    def record_receipt(
        self,
        receipt: GeneratedProposalReceipt | dict[str, Any],
        *,
        apply_binding: bool = True,
    ) -> GeneratedProposalReceipt:
        candidate = (
            receipt
            if isinstance(receipt, GeneratedProposalReceipt)
            else model_from_dict(GeneratedProposalReceipt, receipt)
        )
        if candidate.route_scope != self.route_scope:
            raise ValueError("generated_receipt_route_scope_mismatch")
        if candidate.outcome not in self._TERMINAL_OUTCOMES:
            raise ValueError("generated_receipt_not_terminal")
        proposal = self.get(candidate.proposal_id)
        if proposal is None:
            raise GeneratedProposalConflictError(
                "generated_receipt_local_proposal_required"
            )
        if proposal.proposal_payload_hash != candidate.proposal_payload_hash:
            raise GeneratedProposalConflictError("generated_receipt_payload_hash_mismatch")
        if (
            candidate.owner_user_id != proposal.owner_user_id
            or candidate.origin_endpoint_id != proposal.origin_endpoint_id
            or candidate.local_resource_id != proposal.local_resource_id
            or int(candidate.local_revision) != int(proposal.local_revision)
            or candidate.local_content_hash != proposal.local_content_hash
        ):
            raise GeneratedProposalConflictError(
                "generated_receipt_local_identity_mismatch"
            )
        path = self._receipt_path(candidate.proposal_id)
        with self.store.lock():
            existing = self.store.read_json(path, None)
            if existing:
                if existing != to_plain(candidate):
                    raise GeneratedProposalConflictError("generated_terminal_receipt_conflict")
                stored = model_from_dict(GeneratedProposalReceipt, existing)
            else:
                self.store.write_json(path, candidate)
                stored = candidate
            try:
                self._status_path(candidate.proposal_id).unlink()
            except FileNotFoundError:
                pass
        if apply_binding:
            self.repository.apply_receipt_binding(proposal.local_resource_id, stored)
        return stored

    def sync_changes(
        self,
        changes: Iterable[dict[str, Any]],
        *,
        scan_cursor: int,
        high_watermark: int | None = None,
    ) -> dict[str, Any]:
        state = self.store.read_json(self.sync_root / "change-feed.json", {"cursor": 0})
        cursor = int(state.get("cursor", 0) or 0)
        scanned_to = int(scan_cursor)
        if scanned_to < cursor:
            raise GeneratedChangeFeedGapError("generated_change_feed_cursor_regressed")
        if high_watermark is not None and scanned_to > int(high_watermark):
            raise GeneratedChangeFeedGapError("generated_change_feed_cursor_above_high_watermark")
        applied = 0
        previous_visible_cursor = cursor
        for change in sorted(changes, key=lambda item: int(item.get("cursor", 0) or 0)):
            change_cursor = int(change.get("cursor", 0) or 0)
            if change_cursor <= cursor:
                continue
            if change_cursor <= previous_visible_cursor or change_cursor > scanned_to:
                raise GeneratedChangeFeedGapError(
                    f"generated_change_feed_projection_invalid:{previous_visible_cursor}:{change_cursor}:{scanned_to}"
                )
            receipt_value = change.get("terminal_receipt")
            if isinstance(receipt_value, dict) and receipt_value.get("proposal_payload_hash"):
                proposal_id = str(receipt_value.get("proposal_id", ""))
                if proposal_id and self.get(proposal_id) is not None:
                    self.record_receipt(receipt_value)
            previous_visible_cursor = change_cursor
            applied += 1
        self.store.write_json(
            self.sync_root / "change-feed.json",
            {"cursor": scanned_to, "updated_at": now_iso()},
        )
        return {"cursor": scanned_to, "applied": applied, "high_watermark": high_watermark}

    def apply_catalog_page(
        self,
        *,
        catalog_snapshot_id: str,
        page_cursor: int,
        items: list[dict[str, Any]],
        next_cursor: int | None,
        reconciliation_high_watermark: int,
    ) -> dict[str, Any]:
        """Apply one consistent catalog page and establish the feed boundary.

        A different snapshot or a non-contiguous page fails closed.  Callers can
        then restart from page zero instead of mixing two catalog generations.
        """

        if not catalog_snapshot_id:
            raise ValueError("generated_catalog_snapshot_required")
        path = self.sync_root / "catalog-session.json"
        with self.store.lock():
            session = self.store.read_json(path, None)
            if page_cursor == 0:
                session = {
                    "catalog_snapshot_id": catalog_snapshot_id,
                    "next_cursor": 0,
                    "reconciliation_high_watermark": int(reconciliation_high_watermark),
                    "canonical_resource_ids": [],
                }
            if not session or session.get("catalog_snapshot_id") != catalog_snapshot_id:
                raise GeneratedChangeFeedGapError("generated_catalog_snapshot_changed")
            if int(session.get("next_cursor", 0)) != int(page_cursor):
                raise GeneratedChangeFeedGapError("generated_catalog_page_gap")
            if int(session.get("reconciliation_high_watermark", 0)) != int(reconciliation_high_watermark):
                raise GeneratedChangeFeedGapError("generated_catalog_high_watermark_changed")
            resource_ids = set(session.get("canonical_resource_ids", []))
            for item in items:
                canonical_id = str(item.get("canonical_resource_id", ""))
                if canonical_id:
                    resource_ids.add(canonical_id)
                if canonical_id:
                    self.store.write_json(
                        self.sync_root / "catalog-items" / f"{canonical_id}.json",
                        item,
                    )
            session["canonical_resource_ids"] = sorted(resource_ids)
            session["next_cursor"] = next_cursor
            session["updated_at"] = now_iso()
            self.store.write_json(path, session)
        for item in items:
            receipt = item.get("terminal_receipt")
            if isinstance(receipt, dict):
                proposal_id = str(receipt.get("proposal_id", ""))
                if proposal_id and self.get(proposal_id) is not None:
                    self.record_receipt(receipt)
            for binding in item.get("binding_receipts", []):
                if not isinstance(binding, dict):
                    continue
                local_id = str(binding.get("local_resource_id", ""))
                if not local_id or self.repository.get_asset(self.route_scope, local_id) is None:
                    continue
                proposal_id = str(binding.get("proposal_id", ""))
                proposal = self.get(proposal_id) if proposal_id else None
                existing_receipt = self.get_receipt(proposal_id) if proposal_id else None
                if existing_receipt is not None:
                    expected_existing = {
                        "proposal_id": existing_receipt.proposal_id,
                        "proposal_payload_hash": existing_receipt.proposal_payload_hash,
                        "owner_user_id": existing_receipt.owner_user_id,
                        "origin_endpoint_id": existing_receipt.origin_endpoint_id,
                        "local_resource_id": existing_receipt.local_resource_id,
                        "local_revision": existing_receipt.local_revision,
                        "local_content_hash": existing_receipt.local_content_hash,
                        "canonical_resource_id": existing_receipt.canonical_resource_id,
                        "accepted_canonical_revision": existing_receipt.accepted_canonical_revision,
                        "accepted_canonical_content_hash": existing_receipt.accepted_canonical_content_hash,
                        "binding_action": existing_receipt.binding_action,
                        "receipt_cursor": existing_receipt.receipt_cursor,
                    }
                    if any(
                        binding.get(key) != value
                        for key, value in expected_existing.items()
                    ):
                        raise GeneratedProposalConflictError(
                            "generated_catalog_binding_receipt_conflict"
                        )
                    self.repository.apply_receipt_binding(
                        local_id,
                        existing_receipt,
                    )
                    continue
                if proposal is None:
                    # Catalog visibility is cross-endpoint, but a canonical
                    # binding is endpoint-local.  Without this machine's
                    # immutable Proposal (or a previously verified receipt),
                    # a same-named asset must never consume another PC's
                    # binding receipt.
                    continue
                expected_local_identity = {
                    "owner_user_id": proposal.owner_user_id,
                    "origin_endpoint_id": proposal.origin_endpoint_id,
                    "local_resource_id": proposal.local_resource_id,
                    "local_revision": proposal.local_revision,
                    "local_content_hash": proposal.local_content_hash,
                }
                if any(
                    binding.get(key) != value
                    for key, value in expected_local_identity.items()
                ):
                    raise GeneratedProposalConflictError(
                        "generated_catalog_binding_local_identity_conflict"
                    )
                receipt = GeneratedProposalReceipt(
                    proposal_id=proposal_id,
                    proposal_payload_hash=str(
                        binding.get("proposal_payload_hash", "")
                    ),
                    route_scope=self.route_scope,
                    outcome="completed",
                    engine_action="bind_existing",
                    route_decision_code="catalog_reconcile",
                    binding_action=str(
                        binding.get("binding_action", "bound")
                    ),
                    owner_user_id=(
                        proposal.owner_user_id
                        if proposal
                        else str(binding.get("owner_user_id", ""))
                    ),
                    origin_endpoint_id=(
                        proposal.origin_endpoint_id
                        if proposal
                        else str(binding.get("origin_endpoint_id", ""))
                    ),
                    local_resource_id=local_id,
                    local_revision=(
                        proposal.local_revision
                        if proposal
                        else int(binding.get("local_revision", 0) or 0)
                    ),
                    local_content_hash=(
                        proposal.local_content_hash
                        if proposal
                        else str(binding.get("local_content_hash", ""))
                    ),
                    canonical_resource_id=str(
                        binding.get("canonical_resource_id", "")
                    ),
                    accepted_canonical_revision=int(
                        binding.get("accepted_canonical_revision", 0) or 0
                    ),
                    accepted_canonical_content_hash=str(
                        binding.get("accepted_canonical_content_hash", "")
                    ),
                    input_base_revision=(
                        proposal.base_canonical_revision if proposal else 0
                    ),
                    input_base_content_hash=(
                        proposal.base_canonical_content_hash if proposal else ""
                    ),
                    receipt_cursor=int(
                        binding.get("receipt_cursor", 0) or 0
                    ),
                )
                self.record_receipt(receipt)
        complete = next_cursor is None
        cleared_local_resource_ids: list[str] = []
        if complete:
            cleared_local_resource_ids = self.repository.reconcile_catalog_bindings(
                self.route_scope,
                set(session.get("canonical_resource_ids", [])),
                reconciliation_high_watermark=int(reconciliation_high_watermark),
            )
            self.store.write_json(
                self.sync_root / "catalog-complete.json",
                {
                    **session,
                    "completed_at": now_iso(),
                },
            )
            self.store.write_json(
                self.sync_root / "change-feed.json",
                {"cursor": int(reconciliation_high_watermark), "updated_at": now_iso()},
            )
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        return {
            "catalog_snapshot_id": catalog_snapshot_id,
            "next_cursor": next_cursor,
            "complete": complete,
            "reconciliation_high_watermark": int(reconciliation_high_watermark),
            "cleared_local_resource_ids": cleared_local_resource_ids,
        }

    def _validate_fixed_local_revision(self, proposal: GeneratedChangeProposal) -> None:
        revision = self.repository.read_local_revision(
            self.route_scope,
            proposal.local_resource_id,
            proposal.local_revision,
            proposal.local_content_hash,
        )
        if revision is None:
            raise FileNotFoundError("generated_proposal_local_revision_not_found")
        if revision.content != proposal.proposed_content_body:
            raise GeneratedProposalConflictError("generated_proposal_body_not_fixed_revision")

    def _read_status_unlocked(self, proposal: GeneratedChangeProposal) -> ProposalStatus:
        value = self.store.read_json(self._status_path(proposal.proposal_id), None)
        return (
            model_from_dict(ProposalStatus, value)
            if value
            else ProposalStatus(
                proposal_id=proposal.proposal_id,
                proposal_payload_hash=proposal.proposal_payload_hash,
                route_scope=self.route_scope,
            )
        )

    def _proposal_path(self, proposal_id: str, payload_hash: str) -> Path:
        digest_token = payload_hash.removeprefix("sha256:")
        if len(digest_token) != 64 or any(character not in "0123456789abcdef" for character in digest_token):
            raise ValueError("invalid_generated_proposal_payload_hash")
        return self.outbox_root / f"{proposal_id}-{digest_token}.json"

    def _status_path(self, proposal_id: str) -> Path:
        return self.status_root / f"{proposal_id}.json"

    def _receipt_path(self, proposal_id: str) -> Path:
        shard = sha256_text(proposal_id).removeprefix("sha256:")[:2]
        return self.receipts_root / shard / f"{proposal_id}.json"

    def _next_status_cursor_unlocked(self) -> int:
        path = self.status_root.parent / "cursor.json"
        value = self.store.read_json(path, {"cursor": 0})
        cursor = int(value.get("cursor", 0) or 0) + 1
        self.store.write_json(path, {"cursor": cursor, "updated_at": now_iso()})
        return cursor


def proposal_payload_hash(proposal: GeneratedChangeProposal | dict[str, Any]) -> str:
    value = proposal_wire_payload(proposal)
    return generated_proposal_payload_hash(value)


def proposal_wire_payload(
    proposal: GeneratedChangeProposal | dict[str, Any],
) -> dict[str, Any]:
    """Return the one route-specific transport shape used for hash and storage."""

    value = to_plain(proposal)
    if value.get("route_scope") == "user_distillation":
        route_excluded_defaults = {
            "governed_scope_ref": "",
            "expected_acl_version": 0,
            "observed_scope_lifecycle_epoch": 0,
        }
        for field, default in route_excluded_defaults.items():
            if value.get(field, default) != default:
                raise ValueError(
                    f"generated_user_proposal_forbidden_field:{field}"
                )
            value.pop(field, None)
    return value
