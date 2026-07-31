from __future__ import annotations

import json
import re
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, Mapping, Protocol

from ..contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from ..contracts.paths import ContextPaths
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite_statements,
    open_runtime_sqlite,
    sqlite_schema_statements,
)
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, sha256_text, stable_id
from .generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedAssetAuthorizationError,
    GeneratedAssetConflictError,
    GeneratedAssetValidationError,
    generated_command_payload_hash,
)
from .user_handbook import purge_user_handbook_index
from .user_knowledge import CentralUserBudgetLedger, local_resource_revision_ref


OWNER_OPERATIONS = {
    "review",
    "confirm",
    "revoke",
    "delete",
    "delete_evidence",
    "bind_component",
    "grant_component_access",
}
NON_TERMINAL_PHASES = {"submitted", "queued", "deleting", "retryable"}
TERMINAL_OUTCOMES = {"completed", "review_required", "rejected"}
_SAFE_COMMAND_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_OWNER_OPERATION_FIELDS = {
    "review": {
        "command_id",
        "operation",
        "target_resource_ref",
        "expected_revision",
        "expected_content_hash",
    },
    "confirm": {
        "command_id",
        "operation",
        "target_resource_ref",
        "expected_revision",
        "expected_content_hash",
        "expected_head_generation",
        "expected_lifecycle_epoch",
    },
    "revoke": {
        "command_id",
        "operation",
        "target_resource_ref",
        "expected_revision",
        "expected_content_hash",
        "expected_head_generation",
        "expected_lifecycle_epoch",
    },
    "delete": {
        "command_id",
        "operation",
        "target_resource_ref",
        "expected_revision",
        "expected_content_hash",
        "expected_head_generation",
        "expected_lifecycle_epoch",
    },
    "delete_evidence": {
        "command_id",
        "operation",
        "evidence_claim_ids",
        "expected_ledger_revisions",
        "affected_card_controls",
    },
    "bind_component": {
        "command_id",
        "operation",
        "target_resource_ref",
        "expected_revision",
        "expected_content_hash",
        "expected_head_generation",
        "expected_lifecycle_epoch",
        "component_control",
    },
    "grant_component_access": {
        "command_id",
        "operation",
        "target_resource_ref",
        "expected_revision",
        "expected_content_hash",
        "scope_ref",
        "expected_acl_version",
        "expected_scope_lifecycle_epoch",
        "component_control",
    },
}
_CENTRAL_COMPONENT_EXACT_FIELDS = frozenset(
    {
        "component_ref_id",
        "canonical_artifact_resource_id",
        "canonical_artifact_view_id",
        "canonical_artifact_view_revision",
        "route_scope",
        "governed_scope_ref",
        "expected_canonical_artifact_record_revision",
        "expected_full_content_digest",
    }
)
_CENTRAL_BIND_COMPONENT_FIELDS = _CENTRAL_COMPONENT_EXACT_FIELDS | frozenset(
    {"expected_component_contract_hash", "content_strategy"}
)
_CENTRAL_GRANT_COMPONENT_FIELDS = _CENTRAL_COMPONENT_EXACT_FIELDS | frozenset(
    {
        "access_action",
        "read_operations",
        "expected_grant_id",
        "expected_grant_revision",
        "initiating_source_binding_id",
        "initiating_endpoint_installation",
        "basis_playbook_grant_id",
    }
)
_CENTRAL_WITHDRAW_COMPONENT_FIELDS = _CENTRAL_COMPONENT_EXACT_FIELDS | frozenset(
    {"access_action", "expected_grant_id", "expected_grant_revision"}
)
_INSTALLATION_PROOF_FIELDS = frozenset(
    {
        "grant_id",
        "grant_revision",
        "canonical_resource_id",
        "canonical_view_id",
        "canonical_view_revision",
        "artifact_view_id",
        "artifact_view_revision",
        "route_scope",
        "governed_scope_ref",
        "source_binding_id",
        "source_binding_revision",
        "local_artifact_id",
        "local_binding_id",
        "local_record_revision",
        "full_content_digest",
        "scope_ref",
        "acl_version",
        "scope_lifecycle_epoch",
        "operations",
        "directive_digest",
        "installation_state",
        "installation_proof_digest",
    }
)
DELETE_EVIDENCE_LOCAL_CONTROL_FIELDS = frozenset(
    {
        "local_resource_id",
        "exact_local_revision",
        "exact_local_content_hash",
        "expected_local_control_revision",
        "expected_local_head_generation",
        "expected_local_lifecycle_epoch",
        "canonical_control",
    }
)
DELETE_EVIDENCE_CANONICAL_CONTROL_FIELDS = frozenset(
    {
        "canonical_resource_id",
        "exact_canonical_revision",
        "exact_canonical_content_hash",
        "expected_canonical_head_generation",
        "expected_canonical_lifecycle_epoch",
        "revoked_attestation_refs",
    }
)


class UserControlConflict(RuntimeError):
    pass


class ArtifactOwnerControl(Protocol):
    def apply_owner_operation(
        self,
        principal: AuthenticatedPrincipal,
        operation: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]: ...


class UserKnowledgeControlPlane:
    """Authenticated deterministic Owner Knowledge command processor."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        generated_repository: CentralGeneratedAssetRepository,
        scope_directory: GovernedScopeDirectory,
        endpoint_credentials: EndpointCredentialRegistry,
        artifact_control: ArtifactOwnerControl,
        budget: CentralUserBudgetLedger | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.repository = generated_repository
        self.scope_directory = scope_directory
        self.endpoint_credentials = endpoint_credentials
        self.artifact_control = artifact_control
        self.budget = budget or CentralUserBudgetLedger(self.paths)
        self.store = JsonStore(self.paths)
        self.root = self.paths.team_root / "commands" / "user_distillation"
        self.db_path = self.root / "control.db"
        initialize_runtime_sqlite_statements(
            self.db_path,
            schema_statements=sqlite_schema_statements(SCHEMA),
        )

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except Exception:
            connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    def submit(
        self,
        principal: AuthenticatedPrincipal,
        command_intent: Mapping[str, Any],
    ) -> dict[str, Any]:
        command = normalize_owner_command(principal, command_intent)
        command_id = str(command["command_id"])
        command_hash = str(command["command_payload_hash"])
        operation = str(command["operation"])
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM commands WHERE command_id=?", (command_id,)
            ).fetchone()
            if existing:
                if existing["command_payload_hash"] != command_hash:
                    raise UserControlConflict("owner_command_id_conflict")
                if existing["terminal_receipt_json"]:
                    return self._terminal_response(
                        principal,
                        json.loads(existing["terminal_receipt_json"]),
                    )
                return self._status_from_row(existing, idempotent=True)
            connection.execute(
                """
                INSERT INTO commands(
                    command_id, command_payload_hash, owner_user_id, endpoint_id,
                    operation, phase, status_cursor, payload_json,
                    terminal_receipt_json, last_error, created_at, updated_at
                ) VALUES(?,?,?,?,?,'queued',1,?,'','',?,?)
                """,
                (
                    command_id,
                    command_hash,
                    principal.user_id,
                    principal.endpoint_id,
                    operation,
                    canonical_json(command),
                    now_iso(),
                    now_iso(),
                ),
            )
        return self._execute(principal, command)

    def retry(self, principal: AuthenticatedPrincipal, command_id: str) -> dict[str, Any]:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
        if not row or row["owner_user_id"] != principal.user_id:
            raise FileNotFoundError("owner_command_not_found")
        if row["endpoint_id"] != principal.endpoint_id:
            raise PermissionError("owner_command_retry_endpoint_mismatch")
        if row["terminal_receipt_json"]:
            return self._terminal_response(
                principal,
                json.loads(row["terminal_receipt_json"]),
            )
        return self._execute(principal, json.loads(row["payload_json"]))

    def get_command(self, principal: AuthenticatedPrincipal, command_id: str) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
        if not row or row["owner_user_id"] != principal.user_id:
            return None
        if row["terminal_receipt_json"]:
            return json.loads(row["terminal_receipt_json"])
        return self._status_from_row(row)

    def list_commands(
        self,
        principal: AuthenticatedPrincipal,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        start = max(0, int(cursor))
        page_limit = max(1, min(int(limit), 500))
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT * FROM commands WHERE owner_user_id=?
                ORDER BY created_at, command_id LIMIT ? OFFSET ?
                """,
                (principal.user_id, page_limit + 1, start),
            ).fetchall()
        page = rows[:page_limit]
        return {
            "items": [
                json.loads(row["terminal_receipt_json"])
                if row["terminal_receipt_json"]
                else self._status_from_row(row)
                for row in page
            ],
            "cursor": start,
            "next_cursor": start + page_limit if len(rows) > page_limit else None,
        }

    def acknowledge_endpoint_purge(
        self,
        principal: AuthenticatedPrincipal,
        acknowledgement: Mapping[str, Any],
    ) -> dict[str, Any]:
        if not isinstance(acknowledgement, Mapping):
            raise ValueError("purge_ack_proof_object_required")
        proof = {
            key: str(acknowledgement.get(key, ""))
            for key in (
                "command_id",
                "endpoint_id",
                "endpoint_subject_hash",
                "directive_digest",
                "effect_digest",
                "acknowledgement_digest",
            )
        }
        if not all(proof.values()):
            raise ValueError("purge_ack_proof_incomplete")
        command_id = proof["command_id"]
        if proof["endpoint_id"] != principal.endpoint_id:
            raise PermissionError("purge_ack_endpoint_mismatch")
        expected_subject_hash = endpoint_subject_hash(principal.user_id, principal.endpoint_id)
        if proof["endpoint_subject_hash"] != expected_subject_hash:
            raise PermissionError("purge_ack_endpoint_subject_invalid")
        if not _is_sha256_digest(proof["directive_digest"]):
            raise ValueError("purge_ack_directive_digest_invalid")
        if not _is_sha256_digest(proof["effect_digest"]):
            raise ValueError("purge_ack_effect_digest_invalid")
        expected_acknowledgement_digest = sha256_text(
            canonical_json(
                {
                    "command_id": command_id,
                    "endpoint_id": principal.endpoint_id,
                    "endpoint_subject_hash": expected_subject_hash,
                    "directive_digest": proof["directive_digest"],
                    "effect_digest": proof["effect_digest"],
                }
            )
        )
        if proof["acknowledgement_digest"] != expected_acknowledgement_digest:
            raise PermissionError("purge_ack_digest_invalid")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM commands WHERE command_id=?", (command_id,)
            ).fetchone()
            deletion = connection.execute(
                "SELECT payload_json FROM deletions WHERE command_id=?", (command_id,)
            ).fetchone()
            if not row or not deletion or row["owner_user_id"] != principal.user_id:
                raise FileNotFoundError("deletion_status_not_found")
            status = json.loads(deletion["payload_json"])
            endpoint_hash = endpoint_subject_hash(principal.user_id, principal.endpoint_id)
            endpoints = dict(status.get("endpoint_purge", {}))
            if endpoint_hash not in endpoints:
                raise PermissionError("endpoint_has_no_purge_directive")
            endpoint_status = dict(endpoints[endpoint_hash])
            if endpoint_status.get("directive_digest") != proof["directive_digest"]:
                raise PermissionError("purge_ack_directive_digest_mismatch")
            if endpoint_status.get("state") == "acknowledged":
                existing_proof = {
                    key: str(endpoint_status.get(key, ""))
                    for key in proof
                }
                if existing_proof != proof:
                    raise UserControlConflict("purge_ack_proof_conflict")
            elif endpoint_status.get("state") != "directive_pending":
                raise PermissionError("purge_ack_directive_not_pending")
            else:
                endpoints[endpoint_hash] = {
                    **proof,
                    "state": "acknowledged",
                    "acknowledged_at": now_iso(),
                }
            status["endpoint_purge"] = endpoints
            if principal.endpoint_id == row["endpoint_id"]:
                status["initiating_endpoint_purge"] = "completed"
            status["updated_at"] = now_iso()
            connection.execute(
                "UPDATE deletions SET payload_json=?, updated_at=? WHERE command_id=?",
                (canonical_json(status), status["updated_at"], command_id),
            )
        if (
            status.get("central_content_purge") == "completed"
            and status.get("initiating_endpoint_purge") == "completed"
        ):
            if row["terminal_receipt_json"]:
                return json.loads(row["terminal_receipt_json"])
            receipt = {
                "command_id": command_id,
                "command_payload_hash": row["command_payload_hash"],
                "operation": row["operation"],
                "outcome": "completed",
                "reason": "central_and_initiating_endpoint_purge_completed",
                "completed_at": now_iso(),
                "deletion_status_ref": command_id,
            }
            return self._complete(command_id, receipt)
        return status

    def get_deletion_status(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
    ) -> dict[str, Any] | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT deletion.payload_json, command.owner_user_id
                FROM deletions deletion JOIN commands command ON command.command_id=deletion.command_id
                WHERE deletion.command_id=?
                """,
                (command_id,),
            ).fetchone()
        if not row or row["owner_user_id"] != principal.user_id:
            return None
        return json.loads(row["payload_json"])

    def pending_purge_directives(self, principal: AuthenticatedPrincipal) -> list[dict[str, Any]]:
        endpoint_hash = endpoint_subject_hash(principal.user_id, principal.endpoint_id)
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT deletion.command_id, deletion.payload_json
                FROM deletions deletion JOIN commands command ON command.command_id=deletion.command_id
                WHERE command.owner_user_id=?
                """,
                (principal.user_id,),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            status = json.loads(row["payload_json"])
            endpoint = dict(status.get("endpoint_purge", {}).get(endpoint_hash, {}))
            if endpoint.get("state") == "directive_pending":
                result.append(
                    {
                        "command_id": row["command_id"],
                        "operation": status.get("operation", ""),
                        "target_refs": status.get("target_refs", []),
                        "directive_digest": endpoint.get("directive_digest", ""),
                    }
                )
        return result

    def _execute(self, principal: AuthenticatedPrincipal, command: dict[str, Any]) -> dict[str, Any]:
        operation = str(command["operation"])
        command_id = str(command["command_id"])
        try:
            if operation == "review":
                target = dict(command.get("target_resource_ref", {}))
                canonical_id = str(target.get("canonical_resource_id", ""))
                if not canonical_id:
                    raise ValueError("canonical_target_required")
                manifest = self._owned_user_canonical_manifest(
                    principal,
                    canonical_id,
                )
                expected_revision = int(
                    command.get("expected_revision", 0) or 0
                )
                expected_hash = str(
                    command.get("expected_content_hash", "")
                )
                exact_revision, scope_ref, grant_id = (
                    self._owned_user_review_coordinates(
                        canonical_id,
                        manifest,
                        expected_revision=expected_revision,
                        expected_content_hash=expected_hash,
                    )
                )
                reviewed = self.repository.read(
                    principal,
                    canonical_id,
                    exact_revision=exact_revision,
                    requested_head="",
                    scope_ref=scope_ref,
                    grant_id=grant_id,
                    operation="full_text",
                )
                if expected_hash and reviewed.get("content_hash") != expected_hash:
                    raise UserControlConflict("review_exact_revision_conflict")
                durable = self._complete(
                    command_id,
                    {
                        **terminal_receipt(command, "completed", "canonical_card_reviewed"),
                        "review_selector": {
                            "canonical_resource_id": canonical_id,
                            "exact_revision": int(
                                reviewed.get("resolved_revision", 0) or 0
                            ),
                            "content_hash": str(
                                reviewed.get("content_hash", "")
                            ),
                            "operation": "full_text",
                        },
                    },
                )
                return self._terminal_response(principal, durable)
            if operation in {"bind_component", "grant_component_access"}:
                result = self.artifact_control.apply_owner_operation(principal, operation, command)
                return self._complete(
                    command_id,
                    {
                        **terminal_receipt(command, "completed", "artifact_control_applied"),
                        "artifact_receipt": result,
                        "applied_revision": int(result.get("applied_revision", 0) or 0),
                        "applied_content_hash": str(result.get("applied_content_hash", "")),
                        "grant_id": str(result.get("grant_id", "")),
                        "grant_revision": int(result.get("grant_revision", 0) or 0),
                        "change_feed_cursor": int(result.get("change_feed_cursor", 0) or 0),
                    },
                )
            if operation == "delete_evidence":
                return self._delete_evidence(principal, command)
            generated_receipt = self._apply_generated_control(principal, command, operation)
            if operation != "delete":
                return self._complete(
                    command_id,
                    {
                        **terminal_receipt(command, "completed", "generated_control_applied"),
                        "generated_control_receipt": generated_receipt,
                        "change_feed_cursor": generated_receipt.get("change_feed_cursor", 0),
                    },
                )
            return self._begin_delete(principal, command, generated_receipt)
        except Exception as exc:
            outcome = _classify_owner_command_error(exc)
            reason = str(exc).strip() or type(exc).__name__
            if outcome == "retryable":
                return self._set_phase(
                    command_id,
                    "retryable",
                    reason=f"{type(exc).__name__}:{reason}",
                )
            return self._complete(
                command_id,
                terminal_receipt(command, outcome, reason),
            )

    def _terminal_response(
        self,
        principal: AuthenticatedPrincipal,
        receipt: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Decorate a durable review receipt with an ephemeral exact read."""

        value = dict(receipt)
        if value.get("operation") != "review" or value.get("outcome") != "completed":
            return value
        selector = value.get("review_selector")
        if not isinstance(selector, Mapping) or set(selector) != {
            "canonical_resource_id",
            "exact_revision",
            "content_hash",
            "operation",
        }:
            raise UserControlConflict("owner_review_selector_invalid")
        canonical_id = str(selector.get("canonical_resource_id", ""))
        exact_revision = int(selector.get("exact_revision", 0) or 0)
        content_hash = str(selector.get("content_hash", ""))
        if (
            not canonical_id
            or exact_revision < 1
            or not _is_sha256_digest(content_hash)
            or selector.get("operation") != "full_text"
        ):
            raise UserControlConflict("owner_review_selector_invalid")
        try:
            manifest = self._owned_user_canonical_manifest(
                principal,
                canonical_id,
            )
            selected_revision, scope_ref, grant_id = (
                self._owned_user_review_coordinates(
                    canonical_id,
                    manifest,
                    expected_revision=exact_revision,
                    expected_content_hash=content_hash,
                )
            )
            reviewed = self.repository.read(
                principal,
                canonical_id,
                exact_revision=selected_revision,
                scope_ref=scope_ref,
                grant_id=grant_id,
                operation="full_text",
            )
            metadata = self.repository.get_revision_metadata(
                canonical_id,
                selected_revision,
            )
            access = self.repository.get_revision_access(
                canonical_id,
                selected_revision,
            )
            if not metadata or not access:
                raise UserControlConflict(
                    "owner_review_revision_facts_missing"
                )
        except (
            FileNotFoundError,
            PermissionError,
            GeneratedAssetAuthorizationError,
            GeneratedAssetConflictError,
            GovernanceAuthorizationError,
            GovernanceConflictError,
        ):
            # The immutable selector remains the idempotent result even when
            # the exact content was subsequently revoked or deleted.
            return value
        if (
            int(reviewed.get("resolved_revision", 0) or 0) != exact_revision
            or str(reviewed.get("content_hash", "")) != content_hash
        ):
            raise UserControlConflict("owner_review_selector_conflict")
        return {
            **value,
            "review": {
                **reviewed,
                "revision_card_manifest": (
                    owner_correction_manifest(
                        metadata.get("revision_manifest_snapshot", {})
                    )
                ),
                "owner_user_id": str(
                    manifest.get("owner_user_id", "")
                ),
                "resource_type": str(
                    manifest.get("resource_type", "")
                ),
                "confirmation_state": str(
                    access.get("confirmation_state", "inferred")
                ),
                "maintenance_state": str(
                    manifest.get("maintenance_state", "clean")
                ),
                "manifest": self.repository.get_manifest(canonical_id),
                "heads": self.repository.get_heads(canonical_id),
            },
        }

    def _apply_generated_control(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
        operation: str,
    ) -> dict[str, Any]:
        target = dict(command.get("target_resource_ref", {}))
        canonical_id = str(target.get("canonical_resource_id", ""))
        if not canonical_id:
            raise ValueError("canonical_target_required")
        self._owned_user_canonical_manifest(principal, canonical_id)
        internal = {
            "command_id": stable_id("generated-control", f"{command['command_id']}:{operation}"),
            "route_scope": "user_distillation",
            "canonical_resource_id": canonical_id,
            "operation": operation,
            "expected_head_generation": int(command.get("expected_head_generation", 0) or 0),
            "expected_lifecycle_epoch": int(command.get("expected_lifecycle_epoch", 0) or 0),
            "exact_canonical_revision": int(command.get("expected_revision", 0) or 0),
            "exact_canonical_content_hash": str(command.get("expected_content_hash", "")),
        }
        internal["command_payload_hash"] = generated_command_payload_hash(internal)
        return self.repository.apply_control_transition(principal, internal)

    def _owned_user_canonical_manifest(
        self,
        principal: AuthenticatedPrincipal,
        canonical_id: str,
    ) -> dict[str, Any]:
        manifest = self.repository.get_manifest(canonical_id)
        if not manifest:
            raise FileNotFoundError("canonical_generated_asset_not_found")
        partition = dict(manifest.get("acl_partition", {}))
        if (
            manifest.get("route_scope") != "user_distillation"
            or manifest.get("owner_user_id") != principal.user_id
            or partition.get("kind") != "project"
            or not partition.get("scope_ref")
        ):
            raise PermissionError("canonical_user_knowledge_owner_required")
        return dict(manifest)

    def _owned_user_review_coordinates(
        self,
        canonical_id: str,
        manifest: Mapping[str, Any],
        *,
        expected_revision: int,
        expected_content_hash: str,
    ) -> tuple[int, str, str]:
        partition = dict(manifest.get("acl_partition", {}))
        scope_ref = str(partition.get("scope_ref", ""))
        heads = self.repository.get_heads(canonical_id)
        candidates: list[tuple[int, str, str]] = []
        for grant_id, raw in dict(heads.get("latest_shared", {})).items():
            grant = dict(raw) if isinstance(raw, Mapping) else {}
            revision = int(grant.get("canonical_revision", 0) or 0)
            content_hash = str(grant.get("canonical_content_hash", ""))
            if (
                grant.get("scope_ref") != scope_ref
                or grant.get("state") not in {"active", "needs_refresh"}
                or revision < 1
                or not _is_sha256_digest(content_hash)
            ):
                continue
            if expected_revision and revision != expected_revision:
                continue
            if expected_content_hash and content_hash != expected_content_hash:
                continue
            candidates.append((revision, str(grant_id), content_hash))
        candidates.sort(key=lambda item: (-item[0], item[1]))
        if not candidates:
            raise FileNotFoundError("canonical_user_knowledge_revision_not_found")
        selected_revision = candidates[0][0]
        same_revision = [item for item in candidates if item[0] == selected_revision]
        if len(same_revision) != 1:
            raise UserControlConflict("canonical_user_knowledge_grant_conflict")
        return selected_revision, scope_ref, same_revision[0][1]

    def _begin_delete(
        self,
        principal: AuthenticatedPrincipal,
        command: dict[str, Any],
        delete_receipt: dict[str, Any],
    ) -> dict[str, Any]:
        purge_command = {
            **command,
            "expected_head_generation": int(delete_receipt["head_generation"]),
            "expected_lifecycle_epoch": int(delete_receipt["lifecycle_epoch"]),
        }
        purge_receipt = self._apply_generated_control(principal, purge_command, "purge")
        if purge_receipt.get("outcome") != "completed":
            raise OSError("generated_content_purge_incomplete")
        target = dict(command.get("target_resource_ref", {}))
        canonical_id = str(target.get("canonical_resource_id", ""))
        self.budget.invalidate_replay_relations(
            owner_user_id=principal.user_id,
            replay_relations=self._card_replay_relations(canonical_id),
            reason="owner_deleted_canonical_card",
        )
        purge_user_handbook_index(self.paths)
        return self._start_deletion_status(
            principal,
            command,
            central_control="committed",
            central_content_purge="completed",
            target_refs=[dict(command.get("target_resource_ref", {}))],
            generated_receipts=[delete_receipt, purge_receipt],
        )

    def _delete_evidence(
        self,
        principal: AuthenticatedPrincipal,
        command: dict[str, Any],
    ) -> dict[str, Any]:
        claim_ids = command.get("evidence_claim_ids", [])
        ledger_revisions = command.get("expected_ledger_revisions", [])
        if len(claim_ids) != len(ledger_revisions):
            raise ValueError("delete_evidence_revision_contract_invalid")
        if (
            not isinstance(claim_ids, list)
            or not isinstance(ledger_revisions, list)
            or not claim_ids
            or any(not isinstance(item, str) or not item for item in claim_ids)
            or len(set(claim_ids)) != len(claim_ids)
            or any(int(item) <= 0 for item in ledger_revisions)
        ):
            raise ValueError("delete_evidence_ledger_controls_invalid")
        if not command.get("affected_card_controls"):
            raise ValueError("delete_evidence_affected_cards_required")
        self._validated_delete_evidence_controls(command)
        with self._connect() as connection:
            existing = connection.execute(
                """
                SELECT deletion.payload_json, command.phase
                FROM deletions deletion
                JOIN commands command ON command.command_id=deletion.command_id
                WHERE deletion.command_id=?
                """,
                (command["command_id"],),
            ).fetchone()
        if existing:
            durable = json.loads(existing["payload_json"])
            if existing["phase"] != "deleting":
                self._set_phase(
                    str(command["command_id"]),
                    "deleting",
                    reason="endpoint_purge_pending",
                )
            return durable
        with self._connect() as connection:
            for claim_id, revision in zip(
                claim_ids,
                ledger_revisions,
                strict=True,
            ):
                tombstone = connection.execute(
                    """
                    SELECT * FROM evidence_tombstones
                    WHERE owner_user_id=? AND evidence_claim_id=?
                    """,
                    (principal.user_id, str(claim_id)),
                ).fetchone()
                if tombstone and (
                    int(tombstone["expected_ledger_revision"])
                    != int(revision)
                    or str(tombstone["command_id"])
                    != str(command["command_id"])
                ):
                    raise UserControlConflict(
                        "evidence_tombstone_command_conflict"
                    )
        generated_receipts = self._apply_canonical_evidence_controls(
            principal,
            command,
        )
        with self.transaction() as connection:
            for claim_id, revision in zip(
                command.get("evidence_claim_ids", []),
                command.get("expected_ledger_revisions", []),
                strict=True,
            ):
                existing = connection.execute(
                    """
                    SELECT * FROM evidence_tombstones
                    WHERE owner_user_id=? AND evidence_claim_id=?
                    """,
                    (principal.user_id, str(claim_id)),
                ).fetchone()
                if existing and (
                    int(existing["expected_ledger_revision"]) != int(revision)
                    or str(existing["command_id"]) != str(command["command_id"])
                ):
                    raise UserControlConflict(
                        "evidence_tombstone_command_conflict"
                    )
                connection.execute(
                    """
                    INSERT INTO evidence_tombstones(
                        owner_user_id, evidence_claim_id, expected_ledger_revision,
                        command_id, created_at
                    ) VALUES(?,?,?,?,?)
                    ON CONFLICT(owner_user_id, evidence_claim_id) DO UPDATE SET
                        expected_ledger_revision=excluded.expected_ledger_revision,
                        command_id=excluded.command_id
                    """,
                    (principal.user_id, str(claim_id), int(revision), command["command_id"], now_iso()),
                )
        self.budget.invalidate_replay_relations(
            owner_user_id=principal.user_id,
            replay_relations=self._evidence_replay_relations(command),
            reason="owner_deleted_evidence",
        )
        purge_user_handbook_index(self.paths)
        return self._start_deletion_status(
            principal,
            command,
            central_control="committed",
            central_content_purge="completed",
            target_refs=[
                {"identity_kind": "evidence_claim", "evidence_claim_id": claim_id}
                for claim_id in command.get("evidence_claim_ids", [])
            ],
            generated_receipts=generated_receipts,
        )

    def _card_replay_relations(
        self,
        canonical_resource_id: str,
    ) -> dict[str, list[str]]:
        if not canonical_resource_id:
            raise ValueError("canonical_target_required")
        manifest = self.repository.get_manifest(canonical_resource_id) or {}
        binding_receipts = [
            dict(item)
            for item in manifest.get("binding_receipts", [])
            if isinstance(item, Mapping)
        ]
        attestations = [
            dict(item)
            for item in manifest.get("evidence_attestations", [])
            if isinstance(item, Mapping)
        ]
        return {
            "canonical_resource_id": [canonical_resource_id],
            "proposal_id": [
                str(item.get("proposal_id", "")) for item in binding_receipts
            ],
            "proposal_payload_hash": [
                str(item.get("proposal_payload_hash", ""))
                for item in binding_receipts
            ],
            "evidence_attestation_ref": [
                str(item.get("attestation_ref", "")) for item in attestations
            ],
        }

    @staticmethod
    def _evidence_replay_relations(
        command: Mapping[str, Any],
    ) -> dict[str, list[str]]:
        local_revision_refs: list[str] = []
        attestation_refs: list[str] = []
        for raw in command.get("affected_card_controls", []):
            if not isinstance(raw, Mapping):
                continue
            local_revision_refs.append(
                local_resource_revision_ref(
                    str(raw.get("local_resource_id", "")),
                    int(raw.get("exact_local_revision", 0) or 0),
                    str(raw.get("exact_local_content_hash", "")),
                )
            )
            canonical = raw.get("canonical_control")
            if not isinstance(canonical, Mapping):
                continue
            attestation_refs.extend(
                str(item)
                for item in canonical.get("revoked_attestation_refs", [])
                if str(item)
            )
        return {
            "evidence_claim_id": [
                str(item) for item in command.get("evidence_claim_ids", [])
            ],
            "local_resource_revision": local_revision_refs,
            "evidence_attestation_ref": attestation_refs,
        }

    @staticmethod
    def _validated_delete_evidence_controls(
        command: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        controls: list[dict[str, Any]] = []
        seen_local_ids: set[str] = set()
        seen_canonical_ids: set[str] = set()
        for raw in command.get("affected_card_controls", []):
            if not isinstance(raw, Mapping):
                raise ValueError(
                    "delete_evidence_affected_control_object_required"
                )
            if not set(raw).issubset(DELETE_EVIDENCE_LOCAL_CONTROL_FIELDS):
                raise ValueError("delete_evidence_local_control_fields_invalid")
            local_id = str(raw.get("local_resource_id", ""))
            if not local_id or local_id in seen_local_ids:
                raise ValueError(
                    "delete_evidence_local_control_identity_invalid"
                )
            if (
                int(raw.get("exact_local_revision", 0) or 0) < 1
                or not _is_sha256_digest(
                    str(raw.get("exact_local_content_hash", ""))
                )
                or int(raw.get("expected_local_control_revision", 0) or 0)
                < 1
                or int(raw.get("expected_local_head_generation", 0) or 0)
                < 1
                or int(raw.get("expected_local_lifecycle_epoch", 0) or 0)
                < 1
            ):
                raise ValueError(
                    "delete_evidence_local_control_cas_incomplete"
                )
            seen_local_ids.add(local_id)
            control = dict(raw)
            if "canonical_control" not in raw:
                controls.append(control)
                continue
            canonical = raw["canonical_control"]
            if (
                not isinstance(canonical, Mapping)
                or set(canonical)
                != DELETE_EVIDENCE_CANONICAL_CONTROL_FIELDS
            ):
                raise ValueError(
                    "delete_evidence_canonical_control_fields_invalid"
                )
            canonical_id = str(canonical.get("canonical_resource_id", ""))
            revoked_refs = canonical.get("revoked_attestation_refs")
            if (
                not canonical_id
                or canonical_id in seen_canonical_ids
                or int(canonical.get("exact_canonical_revision", 0) or 0)
                < 1
                or not _is_sha256_digest(
                    str(canonical.get("exact_canonical_content_hash", ""))
                )
                or int(
                    canonical.get("expected_canonical_head_generation", 0)
                    or 0
                )
                < 1
                or int(
                    canonical.get("expected_canonical_lifecycle_epoch", 0)
                    or 0
                )
                < 1
                or not isinstance(revoked_refs, list)
                or not revoked_refs
                or any(
                    not isinstance(item, str) or not item
                    for item in revoked_refs
                )
                or len(set(revoked_refs)) != len(revoked_refs)
            ):
                raise ValueError(
                    "delete_evidence_canonical_control_cas_incomplete"
                )
            seen_canonical_ids.add(canonical_id)
            controls.append(control)
        return controls

    def _apply_canonical_evidence_controls(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        command_id = str(command["command_id"])
        with self._connect() as connection:
            planned_rows = connection.execute(
                """
                SELECT * FROM canonical_evidence_control_effects
                WHERE command_id=? ORDER BY canonical_resource_id
                """,
                (command_id,),
            ).fetchall()
        if planned_rows:
            plans = [json.loads(row["control_command_json"]) for row in planned_rows]
        else:
            plans = self._plan_canonical_evidence_controls(principal, command)
            with self.transaction() as connection:
                for plan in plans:
                    connection.execute(
                        """
                        INSERT INTO canonical_evidence_control_effects(
                            command_id, canonical_resource_id,
                            control_command_json, receipt_json, updated_at
                        ) VALUES(?,?,?,'',?)
                        """,
                        (
                            command_id,
                            plan["canonical_resource_id"],
                            canonical_json(plan),
                            now_iso(),
                        ),
                    )

        if not plans:
            return []
        with self._connect() as connection:
            durable_rows = connection.execute(
                """
                SELECT canonical_resource_id, control_command_json, receipt_json
                FROM canonical_evidence_control_effects
                WHERE command_id=? ORDER BY canonical_resource_id
                """,
                (command_id,),
            ).fetchall()
        if len(durable_rows) != len(plans):
            raise UserControlConflict(
                "delete_evidence_canonical_plan_set_conflict"
            )
        durable_receipts = [
            json.loads(row["receipt_json"])
            for row in durable_rows
            if row["receipt_json"]
        ]
        if durable_receipts:
            if len(durable_receipts) != len(durable_rows):
                raise UserControlConflict(
                    "delete_evidence_partial_canonical_receipt_state"
                )
            return durable_receipts

        batch = self.repository.apply_control_transitions(
            principal,
            plans,
            batch_id=stable_id(
                "canonical-evidence-control-batch",
                command_id,
            ),
        )
        raw_receipts = batch.get("control_receipts")
        if (
            batch.get("outcome") != "completed"
            or batch.get("operation") != "atomic_control_batch"
            or not isinstance(raw_receipts, list)
            or len(raw_receipts) != len(plans)
            or any(not isinstance(item, Mapping) for item in raw_receipts)
        ):
            raise UserControlConflict(
                "delete_evidence_canonical_batch_receipt_invalid"
            )
        receipts_by_id = {
            str(item.get("canonical_resource_id", "")): dict(item)
            for item in raw_receipts
        }
        if len(receipts_by_id) != len(plans):
            raise UserControlConflict(
                "delete_evidence_canonical_batch_receipt_invalid"
            )
        for plan in plans:
            canonical_id = str(plan["canonical_resource_id"])
            receipt = receipts_by_id.get(canonical_id)
            if (
                not receipt
                or receipt.get("command_id") != plan["command_id"]
                or receipt.get("command_payload_hash")
                != plan["command_payload_hash"]
            ):
                raise UserControlConflict(
                    "delete_evidence_canonical_batch_receipt_invalid"
                )

        with self.transaction() as connection:
            current_rows = connection.execute(
                """
                SELECT canonical_resource_id, control_command_json, receipt_json
                FROM canonical_evidence_control_effects
                WHERE command_id=? ORDER BY canonical_resource_id
                """,
                (command_id,),
            ).fetchall()
            if (
                len(current_rows) != len(plans)
                or any(row["receipt_json"] for row in current_rows)
                or [json.loads(row["control_command_json"]) for row in current_rows]
                != plans
            ):
                raise UserControlConflict(
                    "delete_evidence_canonical_effect_state_conflict"
                )
            for plan in plans:
                canonical_id = str(plan["canonical_resource_id"])
                connection.execute(
                    """
                    UPDATE canonical_evidence_control_effects
                    SET receipt_json=?, updated_at=?
                    WHERE command_id=? AND canonical_resource_id=?
                    """,
                    (
                        canonical_json(receipts_by_id[canonical_id]),
                        now_iso(),
                        command_id,
                        canonical_id,
                    ),
                )
        return [
            receipts_by_id[str(plan["canonical_resource_id"])]
            for plan in plans
        ]

    def _plan_canonical_evidence_controls(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        controls: dict[str, dict[str, Any]] = {}
        for raw in self._validated_delete_evidence_controls(command):
            if "canonical_control" not in raw:
                continue
            canonical = raw["canonical_control"]
            canonical_id = str(canonical.get("canonical_resource_id", ""))
            if not canonical_id or canonical_id in controls:
                raise ValueError(
                    "delete_evidence_canonical_control_identity_invalid"
                )
            exact_revision = int(
                canonical.get("exact_canonical_revision", 0) or 0
            )
            exact_hash = str(
                canonical.get("exact_canonical_content_hash", "")
            )
            expected_generation = int(
                canonical.get("expected_canonical_head_generation", 0) or 0
            )
            expected_lifecycle = int(
                canonical.get("expected_canonical_lifecycle_epoch", 0) or 0
            )
            revoked_refs = sorted(
                {
                    str(item)
                    for item in canonical.get("revoked_attestation_refs", [])
                    if str(item)
                }
            )
            if (
                exact_revision < 1
                or not _is_sha256_digest(exact_hash)
                or expected_generation < 1
                or expected_lifecycle < 1
                or not revoked_refs
            ):
                raise ValueError(
                    "delete_evidence_canonical_control_cas_incomplete"
                )
            manifest = self._owned_user_canonical_manifest(
                principal,
                canonical_id,
            )
            if manifest.get("lifecycle_status", "active") != "active":
                raise UserControlConflict(
                    "delete_evidence_canonical_card_inactive"
                )
            heads = self.repository.get_heads(canonical_id)
            if int(heads.get("generation", 0) or 0) != expected_generation:
                raise UserControlConflict(
                    "delete_evidence_canonical_head_generation_conflict"
                )
            if int(manifest.get("lifecycle_epoch", 1) or 1) != expected_lifecycle:
                raise UserControlConflict(
                    "delete_evidence_canonical_lifecycle_conflict"
                )
            metadata = self.repository.get_revision_metadata(
                canonical_id,
                exact_revision,
            )
            if (
                not metadata
                or str(metadata.get("canonical_content_hash", "")) != exact_hash
            ):
                raise UserControlConflict(
                    "delete_evidence_canonical_revision_conflict"
                )
            try:
                self._owned_user_review_coordinates(
                    canonical_id,
                    manifest,
                    expected_revision=exact_revision,
                    expected_content_hash=exact_hash,
                )
            except FileNotFoundError as exc:
                raise UserControlConflict(
                    "delete_evidence_canonical_current_grant_conflict"
                ) from exc
            attestations = [
                dict(item)
                for item in manifest.get("evidence_attestations", [])
                if isinstance(item, Mapping)
            ]
            active_refs = {
                str(item.get("attestation_ref", ""))
                for item in attestations
                if item.get("state", "active") == "active"
            }
            if not set(revoked_refs).issubset(active_refs):
                raise UserControlConflict(
                    "delete_evidence_attestation_ref_conflict"
                )
            remaining = [
                item
                for item in attestations
                if item.get("state", "active") == "active"
                and str(item.get("attestation_ref", "")) not in set(revoked_refs)
            ]
            operation = (
                "mark_clean"
                if canonical_attestation_policy_satisfied(
                    str(manifest.get("resource_type", "")),
                    remaining,
                )
                else "mark_needs_refresh"
            )
            internal = {
                "command_id": stable_id(
                    "canonical-evidence-control",
                    f"{command['command_id']}:{canonical_id}",
                ),
                "route_scope": "user_distillation",
                "canonical_resource_id": canonical_id,
                "operation": operation,
                "expected_head_generation": expected_generation,
                "expected_lifecycle_epoch": expected_lifecycle,
                "exact_canonical_revision": exact_revision,
                "exact_canonical_content_hash": exact_hash,
                "revoke_attestation_refs": revoked_refs,
            }
            internal["command_payload_hash"] = generated_command_payload_hash(
                internal
            )
            controls[canonical_id] = internal
        return [controls[key] for key in sorted(controls)]

    def _start_deletion_status(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
        *,
        central_control: str,
        central_content_purge: str,
        target_refs: list[dict[str, Any]],
        generated_receipts: list[dict[str, Any]],
    ) -> dict[str, Any]:
        endpoints: dict[str, Any] = {}
        for endpoint_id in self.endpoint_credentials.owner_endpoint_ids(principal.user_id):
            endpoint_hash = endpoint_subject_hash(principal.user_id, endpoint_id)
            endpoints[endpoint_hash] = {
                "state": "directive_pending",
                "directive_digest": sha256_text(
                    canonical_json(
                        {
                            "command_id": command["command_id"],
                            "endpoint_id": endpoint_id,
                            "target_refs": target_refs,
                        }
                    )
                ),
            }
        status = {
            "command_id": command["command_id"],
            "command_payload_hash": command["command_payload_hash"],
            "operation": command["operation"],
            "central_control": central_control,
            "central_content_purge": central_content_purge,
            "initiating_endpoint_purge": "pending",
            "endpoint_purge": endpoints,
            "target_refs": target_refs,
            "generated_control_receipts": generated_receipts,
            "updated_at": now_iso(),
        }
        durable: dict[str, Any] | None = None
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT payload_json FROM deletions WHERE command_id=?",
                (command["command_id"],),
            ).fetchone()
            if existing:
                durable = json.loads(existing["payload_json"])
                if (
                    durable.get("command_payload_hash")
                    != command["command_payload_hash"]
                    or durable.get("operation") != command["operation"]
                    or durable.get("target_refs") != target_refs
                ):
                    raise UserControlConflict(
                        "deletion_status_command_conflict"
                    )
            else:
                connection.execute(
                    """
                    INSERT INTO deletions(command_id, payload_json, updated_at)
                    VALUES(?,?,?)
                    """,
                    (
                        command["command_id"],
                        canonical_json(status),
                        status["updated_at"],
                    ),
                )
        if durable is not None:
            return durable
        self._set_phase(str(command["command_id"]), "deleting", reason="endpoint_purge_pending")
        return status

    def _set_phase(self, command_id: str, phase: str, *, reason: str) -> dict[str, Any]:
        if phase not in NON_TERMINAL_PHASES:
            raise ValueError("owner_command_phase_invalid")
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
            if not row:
                raise FileNotFoundError("owner_command_not_found")
            cursor = int(row["status_cursor"]) + 1
            connection.execute(
                """
                UPDATE commands SET phase=?, status_cursor=?, last_error=?, updated_at=? WHERE command_id=?
                """,
                (phase, cursor, reason[:1000], now_iso(), command_id),
            )
        return {
            "command_id": command_id,
            "command_payload_hash": row["command_payload_hash"],
            "phase": phase,
            "status_cursor": cursor,
            "reason": reason,
            "updated_at": now_iso(),
        }

    def _complete(self, command_id: str, receipt: Mapping[str, Any]) -> dict[str, Any]:
        value = dict(receipt)
        if value.get("outcome") not in TERMINAL_OUTCOMES:
            raise ValueError("owner_command_terminal_outcome_invalid")
        payload = canonical_json(value)
        with self.transaction() as connection:
            row = connection.execute("SELECT * FROM commands WHERE command_id=?", (command_id,)).fetchone()
            if not row:
                raise FileNotFoundError("owner_command_not_found")
            if row["terminal_receipt_json"]:
                existing = json.loads(row["terminal_receipt_json"])
                if canonical_json(existing) != payload:
                    raise UserControlConflict("owner_command_terminal_receipt_conflict")
                return existing
            connection.execute(
                "UPDATE commands SET phase='terminal', terminal_receipt_json=?, updated_at=? WHERE command_id=?",
                (payload, now_iso(), command_id),
            )
        return value

    @staticmethod
    def _status_from_row(row: sqlite3.Row, idempotent: bool = False) -> dict[str, Any]:
        return {
            "command_id": row["command_id"],
            "command_payload_hash": row["command_payload_hash"],
            "phase": row["phase"],
            "status_cursor": int(row["status_cursor"]),
            "reason": row["last_error"],
            "updated_at": row["updated_at"],
            "idempotent": idempotent,
        }

    def _connect(self) -> sqlite3.Connection:
        connection = open_runtime_sqlite(self.db_path)
        connection.isolation_level = None
        return connection


def normalize_owner_command(
    principal: AuthenticatedPrincipal,
    intent: Mapping[str, Any],
) -> dict[str, Any]:
    if not isinstance(intent, Mapping):
        raise ValueError("owner_command_object_required")
    operation = str(intent.get("operation", ""))
    if operation not in OWNER_OPERATIONS:
        raise ValueError("owner_command_operation_invalid")
    allowed_fields = _OWNER_OPERATION_FIELDS[operation]
    unknown_fields = sorted(set(intent) - allowed_fields)
    if unknown_fields:
        raise ValueError(
            "owner_command_fields_invalid:" + ",".join(unknown_fields)
        )
    command_id = str(intent.get("command_id", ""))
    if not _SAFE_COMMAND_ID.fullmatch(command_id):
        raise ValueError("owner_command_id_required")
    command: dict[str, Any] = {
        "command_id": command_id,
        "operation": operation,
        "owner_user_id": principal.user_id,
        "endpoint_id": principal.endpoint_id,
        "team_id": principal.team_id,
    }
    if operation != "delete_evidence":
        command["target_resource_ref"] = _normalize_canonical_target(
            intent.get("target_resource_ref")
        )
    if operation == "review":
        revision = int(intent.get("expected_revision", 0) or 0)
        content_hash = str(intent.get("expected_content_hash", ""))
        if bool(revision) != bool(content_hash):
            raise ValueError("review_exact_revision_contract_incomplete")
        if revision:
            if revision < 1 or not _is_sha256_digest(content_hash):
                raise ValueError("review_exact_revision_invalid")
            command.update(
                {
                    "expected_revision": revision,
                    "expected_content_hash": content_hash,
                }
            )
    if operation in {
        "confirm",
        "revoke",
        "delete",
        "bind_component",
        "grant_component_access",
    }:
        revision = int(intent.get("expected_revision", 0) or 0)
        content_hash = str(intent.get("expected_content_hash", ""))
        if revision < 1 or not _is_sha256_digest(content_hash):
            raise ValueError("owner_command_exact_revision_required")
        command.update(
            {
                "expected_revision": revision,
                "expected_content_hash": content_hash,
            }
        )
    if operation in {
        "confirm",
        "revoke",
        "delete",
        "bind_component",
    }:
        head_generation = int(
            intent.get("expected_head_generation", 0) or 0
        )
        lifecycle_epoch = int(
            intent.get("expected_lifecycle_epoch", 0) or 0
        )
        if head_generation < 1 or lifecycle_epoch < 1:
            raise ValueError(
                "owner_command_head_and_lifecycle_required"
            )
        command.update(
            {
                "expected_head_generation": head_generation,
                "expected_lifecycle_epoch": lifecycle_epoch,
            }
        )
    if operation == "grant_component_access":
        scope_ref = _bounded_control_identifier(
            intent.get("scope_ref", ""),
            "owner_command_scope_ref_required",
        )
        expected_acl = int(intent.get("expected_acl_version", 0) or 0)
        expected_scope_lifecycle = int(
            intent.get("expected_scope_lifecycle_epoch", 0) or 0
        )
        if expected_acl < 1 or expected_scope_lifecycle < 1:
            raise ValueError("owner_command_scope_control_required")
        command.update(
            {
                "scope_ref": scope_ref,
                "expected_acl_version": expected_acl,
                "expected_scope_lifecycle_epoch": (
                    expected_scope_lifecycle
                ),
            }
        )
    if operation == "delete_evidence":
        claim_ids = intent.get("evidence_claim_ids")
        ledger_revisions = intent.get("expected_ledger_revisions")
        controls = intent.get("affected_card_controls")
        if (
            not isinstance(claim_ids, list)
            or not isinstance(ledger_revisions, list)
            or not isinstance(controls, list)
        ):
            raise ValueError("delete_evidence_control_arrays_required")
        command.update(
            {
                "evidence_claim_ids": json.loads(
                    json.dumps(claim_ids, ensure_ascii=False)
                ),
                "expected_ledger_revisions": json.loads(
                    json.dumps(ledger_revisions, ensure_ascii=False)
                ),
                "affected_card_controls": json.loads(
                    json.dumps(controls, ensure_ascii=False)
                ),
            }
        )
    if operation in {"bind_component", "grant_component_access"}:
        command["component_control"] = normalize_central_component_control(
            intent.get("component_control"),
            operation,
        )
    calculated = owner_command_payload_hash(command)
    command["command_payload_hash"] = calculated
    return command


def _normalize_canonical_target(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping) or set(value) != {
        "identity_kind",
        "canonical_resource_id",
    }:
        raise ValueError("canonical_target_required")
    if str(value.get("identity_kind", "")) != "canonical_generated_asset":
        raise ValueError("canonical_target_required")
    canonical_id = _bounded_control_identifier(
        value.get("canonical_resource_id", ""),
        "canonical_target_required",
    )
    return {
        "identity_kind": "canonical_generated_asset",
        "canonical_resource_id": canonical_id,
    }


def normalize_central_component_control(
    value: Any,
    operation: str,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError("component_control_object_required")
    action = ""
    if operation == "bind_component":
        allowed = _CENTRAL_BIND_COMPONENT_FIELDS
        required = allowed
    elif operation == "grant_component_access":
        if "access_action" not in value or not isinstance(
            value["access_action"], str
        ):
            raise ValueError("component_access_action_required")
        action = str(value["access_action"])
        if action == "grant":
            allowed = _CENTRAL_GRANT_COMPONENT_FIELDS
            required = allowed - {"basis_playbook_grant_id"}
        elif action == "withdraw":
            allowed = _CENTRAL_WITHDRAW_COMPONENT_FIELDS
            required = allowed
        else:
            raise ValueError("component_access_action_invalid")
    else:
        raise ValueError("component_control_operation_invalid")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(
            "component_control_fields_invalid:" + ",".join(unknown)
        )
    missing = sorted(required - set(value))
    if missing:
        raise ValueError(
            "component_control_fields_required:" + ",".join(missing)
        )
    normalized = json.loads(json.dumps(dict(value), ensure_ascii=False))
    proof = normalized.get("initiating_endpoint_installation")
    if action == "grant":
        if not isinstance(proof, dict) or set(proof) != _INSTALLATION_PROOF_FIELDS:
            raise ValueError(
                "component_installation_proof_fields_invalid"
            )
    component_ref = _bounded_control_identifier(
        normalized.get("component_ref_id", ""),
        "component_control_ref_required",
    )
    normalized["component_ref_id"] = component_ref
    canonical_id = _bounded_control_identifier(
        normalized.get("canonical_artifact_resource_id", ""),
        "component_control_canonical_artifact_required",
    )
    normalized["canonical_artifact_resource_id"] = canonical_id
    canonical_view_id = _bounded_control_identifier(
        normalized.get("canonical_artifact_view_id", ""),
        "component_control_canonical_view_required",
    )
    canonical_view_revision = int(
        normalized.get("canonical_artifact_view_revision", 0) or 0
    )
    route_scope = _bounded_control_identifier(
        normalized.get("route_scope", ""),
        "component_control_route_scope_required",
    )
    governed_scope_ref = _bounded_control_identifier(
        normalized.get("governed_scope_ref", ""),
        "component_control_governed_scope_required",
    )
    if canonical_view_revision < 1 or route_scope != "user_distillation":
        raise ValueError("component_control_exact_canonical_view_required")
    normalized["canonical_artifact_view_id"] = canonical_view_id
    normalized["canonical_artifact_view_revision"] = canonical_view_revision
    normalized["route_scope"] = route_scope
    normalized["governed_scope_ref"] = governed_scope_ref
    canonical_revision = int(
        normalized.get("expected_canonical_artifact_record_revision", 0)
        or 0
    )
    digest = str(normalized.get("expected_full_content_digest", ""))
    if canonical_revision < 1 or not _is_sha256_digest(digest):
        raise ValueError("component_control_exact_artifact_required")
    normalized["expected_canonical_artifact_record_revision"] = (
        canonical_revision
    )
    normalized["expected_full_content_digest"] = digest
    if operation == "bind_component":
        if not _is_sha256_digest(
            str(normalized["expected_component_contract_hash"])
        ):
            raise ValueError("component_control_contract_hash_required")
        if normalized["content_strategy"] != "owner_read_through":
            raise ValueError("component_content_strategy_invalid")
    else:
        normalized["access_action"] = action
        grant_id = str(normalized["expected_grant_id"])
        grant_revision = int(normalized["expected_grant_revision"])
        if action == "grant":
            operations = normalized["read_operations"]
            if (
                not isinstance(operations, list)
                or not operations
                or any(
                    not isinstance(item, str)
                    or item not in {"summary", "search", "line_range", "full_text"}
                    for item in operations
                )
                or len(set(operations)) != len(operations)
            ):
                raise ValueError("component_access_operations_invalid")
            normalized["read_operations"] = sorted(operations)
            if bool(grant_id) != bool(grant_revision):
                raise ValueError("component_access_grant_cas_invalid")
            if grant_revision < 0:
                raise ValueError("component_access_grant_cas_invalid")
            if not str(normalized["initiating_source_binding_id"]):
                raise ValueError("component_access_source_binding_required")
        elif not grant_id or grant_revision < 1:
            raise ValueError("component_access_withdraw_grant_required")
        normalized["expected_grant_id"] = grant_id
        normalized["expected_grant_revision"] = grant_revision
    return normalized


def _bounded_control_identifier(value: Any, error: str) -> str:
    normalized = str(value)
    if (
        not normalized
        or len(normalized) > 512
        or any(ord(character) < 32 for character in normalized)
    ):
        raise ValueError(error)
    return normalized


def owner_command_payload_hash(command: Mapping[str, Any]) -> str:
    value = {key: item for key, item in command.items() if key != "command_payload_hash"}
    return sha256_text(canonical_json(value))


def terminal_receipt(command: Mapping[str, Any], outcome: str, reason: str) -> dict[str, Any]:
    return {
        "command_id": command["command_id"],
        "command_payload_hash": command["command_payload_hash"],
        "operation": command["operation"],
        "outcome": outcome,
        "reason": reason,
        "completed_at": now_iso(),
    }


def _classify_owner_command_error(exc: Exception) -> str:
    """Map execution failures to the command protocol's deterministic outcome."""
    if isinstance(
        exc,
        (
            UserControlConflict,
            GeneratedAssetConflictError,
            GovernanceConflictError,
            sqlite3.IntegrityError,
        ),
    ):
        return "review_required"
    if isinstance(
        exc,
        (
            GeneratedAssetAuthorizationError,
            GovernanceAuthorizationError,
            FileNotFoundError,
            PermissionError,
            GeneratedAssetValidationError,
            ValueError,
            TypeError,
            KeyError,
        ),
    ):
        return "rejected"
    if isinstance(
        exc,
        (
            ConnectionError,
            TimeoutError,
            sqlite3.OperationalError,
            OSError,
        ),
    ):
        return "retryable"
    return "rejected"


def endpoint_subject_hash(user_id: str, endpoint_id: str) -> str:
    return sha256_text(f"{user_id}:{endpoint_id}")


def canonical_attestation_policy_satisfied(
    resource_type: str,
    attestations: list[Mapping[str, Any]],
) -> bool:
    active = [
        item
        for item in attestations
        if str(item.get("state", "active")) == "active"
    ]
    explicit_modes = {
        "explicit_owner_statement",
        "owner_authored_material",
        "owner_correction",
    }
    modes = {str(item.get("evidence_mode", "")) for item in active}
    if modes.intersection(explicit_modes):
        return True
    evidence_count = sum(
        max(0, int(item.get("evidence_count", 0) or 0))
        for item in active
    )
    if resource_type == "user_lexicon_entry":
        return evidence_count >= 2
    if resource_type == "user_judgment_lens":
        return evidence_count >= 2 and "repeated_usage" in modes
    if resource_type == "user_method_playbook":
        return evidence_count >= 2 and "demonstrated_workflow" in modes
    if resource_type == "user_collaboration_protocol":
        return evidence_count >= 2
    raise ValueError("delete_evidence_canonical_resource_type_invalid")


def _is_sha256_digest(value: str) -> bool:
    return (
        len(value) == 71
        and value.startswith("sha256:")
        and all(character in "0123456789abcdef" for character in value[7:])
    )


def owner_correction_manifest(value: Any) -> dict[str, Any]:
    """Project the immutable Route 3 fields needed for a local correction."""

    if not isinstance(value, Mapping):
        raise UserControlConflict(
            "owner_review_revision_manifest_snapshot_missing"
        )
    scalar_fields = (
        "route_scope",
        "resource_type",
        "owner_user_id",
        "title",
        "summary",
        "person_specific_delta",
        "work_domain",
        "candidate_anchor",
        "claim_basis",
        "confirmation_state",
        "maintenance_state",
        "lifecycle_status",
    )
    array_fields = (
        "domain_tags",
        "transferable_application_contexts",
        "origin_examples",
        "problem_types",
        "question_types",
        "future_use_questions",
        "governed_scope_applications",
        "scope_application_attestations",
        "relation_refs",
        "method_component_refs",
    )
    result = {
        key: str(value.get(key, ""))
        for key in scalar_fields
        if key in value
    }
    for required in (
        "governed_scope_applications",
        "scope_application_attestations",
    ):
        if required not in value:
            raise UserControlConflict(
                f"owner_review_revision_manifest_{required}_missing"
            )
    for key in array_fields:
        raw = value.get(key, [])
        if not isinstance(raw, list):
            raise UserControlConflict(
                f"owner_review_revision_manifest_{key}_invalid"
            )
        result[key] = json.loads(json.dumps(raw, ensure_ascii=False))
    return result


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


SCHEMA = """
CREATE TABLE IF NOT EXISTS commands(
    command_id TEXT PRIMARY KEY,
    command_payload_hash TEXT NOT NULL,
    owner_user_id TEXT NOT NULL,
    endpoint_id TEXT NOT NULL,
    operation TEXT NOT NULL,
    phase TEXT NOT NULL,
    status_cursor INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    terminal_receipt_json TEXT NOT NULL,
    last_error TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS deletions(
    command_id TEXT PRIMARY KEY,
    payload_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS evidence_tombstones(
    owner_user_id TEXT NOT NULL,
    evidence_claim_id TEXT NOT NULL,
    expected_ledger_revision INTEGER NOT NULL,
    command_id TEXT NOT NULL,
    created_at TEXT NOT NULL,
    PRIMARY KEY(owner_user_id, evidence_claim_id)
);
CREATE TABLE IF NOT EXISTS canonical_evidence_control_effects(
    command_id TEXT NOT NULL,
    canonical_resource_id TEXT NOT NULL,
    control_command_json TEXT NOT NULL,
    receipt_json TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY(command_id, canonical_resource_id)
);
"""
