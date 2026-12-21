from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sqlite3
import time
from contextlib import contextmanager
from dataclasses import asdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from ...contracts.paths import ContextPaths
from ...contracts.config import llm_budget_config, load_runtime_config
from ...contracts.sqlite_runtime import (
    ensure_runtime_sqlite_wal,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
    secure_checkpoint_runtime_sqlite,
    sqlite_schema_statements,
)
from ...contracts.storage import JsonStore
from ...contracts.utils import make_id, now_iso, sha256_text, to_plain
from ..execution_fence import ExecutionFence
from .models import (
    ADMISSION_EVIDENCE_GAPS,
    CARD_TYPES,
    WORK_DOMAINS,
    AdmissionDecision,
    EvidenceClaim,
    KnowledgeCardDraft,
    OwnerKnowledgeCommand,
    ScopeApplication,
    evidence_threshold,
)


USER_DISTILLATION_SCHEMA_VERSION = 17
ADMISSION_VERSION = "user_work_anchor_admission.v5"
CARD_BINDING_STATUSES = frozenset(
    {"local_only", "quality_hold", "pending", "bound", "conflict", "rejected"}
)

PROCESSING_STAGE_ORDER = {
    "started": 0,
    "admission_recorded": 1,
    "evidence_recorded": 2,
    "deep_inflight": 3,
    "deep_recorded": 4,
    "effects_recorded": 5,
    "completed": 6,
    "cancelled": 7,
}

REPLAY_PAYLOAD_RETENTION_DAYS = 14
PROCESSING_TERMINAL_STAGES = frozenset({"completed", "cancelled"})
PROCESSING_RELATION_KINDS = frozenset(
    {"evidence_claim", "local_resource", "candidate"}
)


class UserDistillationConflict(RuntimeError):
    pass


class UserDistillationBudgetExceeded(RuntimeError):
    pass


class UserDistillationSecretUnavailable(RuntimeError):
    pass


class UserDistillationStore:
    def __init__(self, paths: ContextPaths | Path):
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.json_store = JsonStore(self.paths)
        self.runtime_root = self.paths.runtime / "routes" / "user_distillation"
        self.db_path = self.runtime_root / "state.db"
        self.cache_root = self.paths.cache / "user-distillation"
        self.resource_root = self.paths.local_resources_root / "user-distillation"
        self.evidence_root = self.resource_root / "evidence-ledger"
        self.receipt_root = self.resource_root / "command-receipts"
        self.deletion_root = self.resource_root / "deletion-status"
        self.command_status_root = self.runtime_root / "owner-command-status"
        self.command_outbox = self.paths.queue / "owner-commands" / "user_distillation"
        self.route_hint_path = self.paths.queue / "route-hints" / "user_distillation.jsonl"
        self.review_hint_path = self.paths.queue / "review-hints" / "user_distillation.jsonl"
        self.audit_path = self.paths.logs / "user-distillation-events.jsonl"
        self.secret_path = self.runtime_root / "hmac-secret.json"
        for path in [
            self.runtime_root,
            self.cache_root,
            self.resource_root,
            self.evidence_root,
            self.receipt_root,
            self.deletion_root,
            self.command_status_root,
            self.command_outbox,
            self.route_hint_path.parent,
            self.review_hint_path.parent,
            self.audit_path.parent,
        ]:
            path.mkdir(parents=True, exist_ok=True)
        self._initialize()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        with runtime_sqlite_transaction(
            self.db_path,
            foreign_keys=True,
        ) as connection:
            yield connection

    def begin_processing_unit(
        self,
        processing_unit_id: str,
        *,
        owner_user_id: str,
        projection_digest: str,
    ) -> dict[str, Any]:
        if not processing_unit_id or not owner_user_id or not projection_digest:
            raise ValueError("user_processing_identity_incomplete")
        created_at = now_iso()
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM processing_journal WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
            if existing:
                if (
                    existing["owner_user_id"] != owner_user_id
                    or existing["projection_digest"] != projection_digest
                ):
                    raise UserDistillationConflict("user_processing_unit_identity_conflict")
                return processing_state_from_row(existing)
            connection.execute(
                """
                INSERT INTO processing_journal(
                    processing_unit_id, owner_user_id, projection_digest,
                    stage, stage_revision, payload_json, created_at, updated_at
                ) VALUES(?,?,?,'started',1,'{}',?,?)
                """,
                (processing_unit_id, owner_user_id, projection_digest, created_at, created_at),
            )
        return self.get_processing_unit(processing_unit_id) or {}

    def get_processing_unit(self, processing_unit_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM processing_journal WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
        return processing_state_from_row(row) if row else None

    def start_processing_attempt(
        self,
        processing_unit_id: str,
        *,
        owner_user_id: str,
    ) -> dict[str, Any]:
        """Clear active deferral markers before a durable retry starts."""

        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM processing_journal WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
            if row is None:
                raise KeyError("user_processing_unit_not_found")
            if str(row["owner_user_id"]) != owner_user_id:
                raise PermissionError("user_processing_unit_owner_mismatch")
            if str(row["stage"]) in PROCESSING_TERMINAL_STAGES:
                return processing_state_from_row(row)
            payload = json.loads(str(row["payload_json"] or "{}"))
            payload.pop("deferred", None)
            payload.pop("continuation", None)
            payload["attempt_status"] = "running"
            payload["attempt_started_at"] = now_iso()
            connection.execute(
                """
                UPDATE processing_journal
                SET stage_revision=stage_revision+1, payload_json=?, updated_at=?
                WHERE processing_unit_id=?
                """,
                (canonical_json(payload), now_iso(), processing_unit_id),
            )
        return self.get_processing_unit(processing_unit_id) or {}

    def mark_processing_deferred(
        self,
        processing_unit_id: str,
        *,
        failure_class: str,
        failure_code: str,
        failure_detail_code: str = "",
        retry_at: str,
        retry_attempts: int | None = None,
    ) -> dict[str, Any]:
        allowed_classes = {
            "schema",
            "provider",
            "deadline",
            "quota",
            "authorization",
            "secret",
            "internal",
        }
        if failure_class not in allowed_classes:
            raise ValueError("user_processing_failure_class_invalid")
        if not re.fullmatch(r"[a-z][a-z0-9_]{1,80}", failure_code):
            raise ValueError("user_processing_failure_code_invalid")
        if failure_detail_code and not re.fullmatch(
            r"[a-z][a-z0-9_]{1,80}",
            failure_detail_code,
        ):
            raise ValueError("user_processing_failure_detail_code_invalid")
        value = {
            "failure_class": failure_class,
            "failure_code": failure_code,
            "retry_at": retry_at,
            "deferred_at": now_iso(),
        }
        if failure_detail_code and failure_detail_code != failure_code:
            value["failure_detail_code"] = failure_detail_code
        if retry_attempts is not None:
            value["retry_attempts"] = max(0, int(retry_attempts))
        processing = self.get_processing_unit(processing_unit_id)
        if processing is None:
            raise KeyError("user_processing_unit_not_found")
        if str(processing["stage"]) in PROCESSING_TERMINAL_STAGES:
            return processing
        return self.advance_processing_unit(
            processing_unit_id,
            str(processing["stage"]),
            {
                "attempt_status": "deferred",
                "retry_attempts": max(0, int(retry_attempts or 0)),
                "deferred": value,
                "last_failure": value,
            },
        )

    def mark_processing_continuation(
        self,
        processing_unit_id: str,
        *,
        reason: str,
        retry_at: str,
    ) -> dict[str, Any]:
        """Persist bounded unfinished work without classifying it as failure."""

        if not re.fullmatch(r"[a-z][a-z0-9_]{1,80}", reason):
            raise ValueError("user_processing_continuation_reason_invalid")
        processing = self.get_processing_unit(processing_unit_id)
        if processing is None:
            raise KeyError("user_processing_unit_not_found")
        if str(processing["stage"]) in PROCESSING_TERMINAL_STAGES:
            return processing
        value = {
            "reason": reason,
            "retry_at": retry_at,
            "continued_at": now_iso(),
        }
        return self.advance_processing_unit(
            processing_unit_id,
            str(processing["stage"]),
            {
                "attempt_status": "continuation_pending",
                "continuation": value,
            },
        )

    def assert_processing_unit_active(
        self,
        processing_unit_id: str,
        *,
        owner_user_id: str = "",
    ) -> dict[str, Any]:
        with self._connection() as connection:
            row = self._require_processing_unit_active_locked(
                connection,
                processing_unit_id,
                owner_user_id=owner_user_id,
            )
        return processing_state_from_row(row)

    @staticmethod
    def _require_processing_unit_active_locked(
        connection: sqlite3.Connection,
        processing_unit_id: str,
        *,
        owner_user_id: str = "",
    ) -> sqlite3.Row:
        row = connection.execute(
            "SELECT * FROM processing_journal WHERE processing_unit_id=?",
            (processing_unit_id,),
        ).fetchone()
        if row is None:
            raise KeyError("user_processing_unit_not_found")
        if owner_user_id and str(row["owner_user_id"]) != owner_user_id:
            raise PermissionError("user_processing_unit_owner_mismatch")
        if str(row["stage"]) in PROCESSING_TERMINAL_STAGES:
            raise UserDistillationConflict("user_processing_unit_not_active")
        return row

    @staticmethod
    def _bind_processing_relations_locked(
        connection: sqlite3.Connection,
        *,
        processing_unit_id: str,
        owner_user_id: str,
        relation_refs: Mapping[str, list[str] | tuple[str, ...] | set[str]],
    ) -> None:
        rows: list[tuple[str, str, str, str, str]] = []
        created_at = now_iso()
        for relation_kind, values in relation_refs.items():
            if relation_kind not in PROCESSING_RELATION_KINDS:
                raise ValueError("user_processing_relation_kind_invalid")
            normalized = sorted({str(item) for item in values if str(item)})
            if len(normalized) != len({str(item) for item in values}):
                raise ValueError("user_processing_relation_identity_invalid")
            rows.extend(
                (
                    processing_unit_id,
                    owner_user_id,
                    relation_kind,
                    relation_id,
                    created_at,
                )
                for relation_id in normalized
            )
        connection.executemany(
            """
            INSERT INTO processing_resource_relations(
                processing_unit_id, owner_user_id, relation_kind,
                relation_id, created_at
            ) VALUES(?,?,?,?,?)
            ON CONFLICT(processing_unit_id, relation_kind, relation_id) DO NOTHING
            """,
            rows,
        )

    @staticmethod
    def _remove_knowledge_candidates_for_evidence_locked(
        connection: sqlite3.Connection,
        *,
        owner_user_id: str,
        claim_ids: list[str],
    ) -> list[str]:
        normalized = sorted({str(item) for item in claim_ids if str(item)})
        if not normalized:
            return []
        placeholders = ",".join("?" for _ in normalized)
        rows = connection.execute(
            f"""
            SELECT DISTINCT candidate.candidate_ref
            FROM knowledge_candidates candidate
            JOIN knowledge_candidate_evidence_refs relation
              ON relation.candidate_ref=candidate.candidate_ref
            WHERE candidate.owner_user_id=?
              AND relation.claim_id IN ({placeholders})
            ORDER BY candidate.candidate_ref
            """,
            (owner_user_id, *normalized),
        ).fetchall()
        refs = [str(row["candidate_ref"]) for row in rows]
        connection.executemany(
            "DELETE FROM knowledge_candidates WHERE candidate_ref=?",
            [(candidate_ref,) for candidate_ref in refs],
        )
        return refs

    def list_processing_relations(
        self,
        processing_unit_id: str,
    ) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM processing_resource_relations
                WHERE processing_unit_id=?
                ORDER BY relation_kind, relation_id
                """,
                (processing_unit_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _cancel_processing_for_relations_locked(
        connection: sqlite3.Connection,
        *,
        owner_user_id: str,
        relation_refs: Mapping[str, list[str] | tuple[str, ...] | set[str]],
        reason: str,
    ) -> dict[str, list[str]]:
        normalized: list[tuple[str, str]] = []
        for relation_kind, values in relation_refs.items():
            if relation_kind not in PROCESSING_RELATION_KINDS:
                raise ValueError("user_processing_relation_kind_invalid")
            normalized.extend(
                (relation_kind, str(relation_id))
                for relation_id in sorted({str(item) for item in values if str(item)})
            )
        if not normalized:
            return {
                "cancelled_processing_unit_ids": [],
                "compacted_llm_effect_operation_keys": [],
            }
        predicates = " OR ".join(
            "(relation_kind=? AND relation_id=?)" for _ in normalized
        )
        parameters: list[str] = [owner_user_id]
        for relation_kind, relation_id in normalized:
            parameters.extend((relation_kind, relation_id))
        processing_rows = connection.execute(
            f"""
            SELECT DISTINCT journal.processing_unit_id
            FROM processing_journal journal
            JOIN processing_resource_relations relation
              ON relation.processing_unit_id=journal.processing_unit_id
            WHERE journal.owner_user_id=?
              AND journal.stage NOT IN ('completed','cancelled')
              AND ({predicates})
            ORDER BY journal.processing_unit_id
            """,
            tuple(parameters),
        ).fetchall()
        processing_ids = [str(row["processing_unit_id"]) for row in processing_rows]
        if not processing_ids:
            return {
                "cancelled_processing_unit_ids": [],
                "compacted_llm_effect_operation_keys": [],
            }
        cancelled_at = now_iso()
        cancellation_payload = canonical_json(
            {
                "reason": str(reason)[:200],
                "cancelled_at": cancelled_at,
                "semantic_replay_payload_compacted": True,
            }
        )
        placeholders = ",".join("?" for _ in processing_ids)
        connection.execute(
            f"""
            UPDATE processing_journal
            SET stage='cancelled', stage_revision=stage_revision+1,
                payload_json=?, updated_at=?
            WHERE processing_unit_id IN ({placeholders})
              AND stage NOT IN ('completed','cancelled')
            """,
            (cancellation_payload, cancelled_at, *processing_ids),
        )
        effect_rows = connection.execute(
            f"""
            SELECT DISTINCT effect.operation_key
            FROM llm_effects effect
            JOIN processing_llm_effects relation
              ON relation.operation_key=effect.operation_key
            WHERE relation.processing_unit_id IN ({placeholders})
              AND effect.payload_state='replayable'
            ORDER BY effect.operation_key
            """,
            tuple(processing_ids),
        ).fetchall()
        operation_keys = [str(row["operation_key"]) for row in effect_rows]
        if operation_keys:
            effect_placeholders = ",".join("?" for _ in operation_keys)
            connection.execute(
                f"""
                UPDATE llm_effects
                SET result_json='{{}}', payload_state='compacted', compacted_at=?
                WHERE operation_key IN ({effect_placeholders})
                  AND payload_state='replayable'
                """,
                (cancelled_at, *operation_keys),
            )
        return {
            "cancelled_processing_unit_ids": processing_ids,
            "compacted_llm_effect_operation_keys": operation_keys,
        }

    def advance_processing_unit(
        self,
        processing_unit_id: str,
        stage: str,
        payload_patch: dict[str, Any] | None = None,
        *,
        relation_refs: Mapping[
            str, list[str] | tuple[str, ...] | set[str]
        ] | None = None,
    ) -> dict[str, Any]:
        if stage not in PROCESSING_STAGE_ORDER:
            raise ValueError("invalid_user_processing_stage")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM processing_journal WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
            if row is None:
                raise KeyError("user_processing_unit_not_found")
            current_stage = str(row["stage"])
            if current_stage == "cancelled" and stage != "cancelled":
                raise UserDistillationConflict("user_processing_unit_cancelled")
            if PROCESSING_STAGE_ORDER[stage] < PROCESSING_STAGE_ORDER[current_stage]:
                return processing_state_from_row(row)
            payload = json.loads(row["payload_json"] or "{}")
            patch = dict(payload_patch or {})
            if stage == "completed":
                receipts = list(patch.get("receipts", []))
                result = dict(patch.get("result", {}))
                payload = {
                    "receipts": receipts,
                    "result": result,
                    "receipt_set_digest": sha256_text(canonical_json(receipts)),
                    "result_digest": sha256_text(canonical_json(result)),
                    "semantic_replay_payload_compacted": True,
                }
            elif stage == "cancelled":
                payload = {
                    "reason": str(patch.get("reason", "processing_cancelled"))[:200],
                    "cancelled_at": str(patch.get("cancelled_at") or now_iso()),
                    "semantic_replay_payload_compacted": True,
                }
            else:
                payload.update(patch)
            connection.execute(
                """
                UPDATE processing_journal
                SET stage=?, stage_revision=stage_revision+1, payload_json=?, updated_at=?
                WHERE processing_unit_id=?
                """,
                (stage, canonical_json(payload), now_iso(), processing_unit_id),
            )
            if relation_refs:
                self._bind_processing_relations_locked(
                    connection,
                    processing_unit_id=processing_unit_id,
                    owner_user_id=str(row["owner_user_id"]),
                    relation_refs=relation_refs,
                )
        if stage in {"completed", "cancelled"}:
            secure_checkpoint_after_concurrent_redaction(self.db_path)
        return self.get_processing_unit(processing_unit_id) or {}

    def record_admission(self, decision: AdmissionDecision) -> dict[str, Any]:
        decision.validate()
        data = to_plain(decision)
        if data["reuse_basis"] == "single_case":
            data.pop("reuse_basis")
        payload = canonical_json(data)
        payload_hash = sha256_text(payload)
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT payload_hash FROM admissions WHERE admission_id=?",
                (decision.admission_id,),
            ).fetchone()
            if existing and existing["payload_hash"] != payload_hash:
                raise UserDistillationConflict("admission_id_payload_conflict")
            connection.execute(
                """
                INSERT INTO admissions(
                    admission_id, projection_digest, source_projection_digest,
                    anchor_id, safe_slice_ref, admission_version, status, reason,
                    work_domain, candidate_anchor, card_types_json, payload_json,
                    payload_hash, expires_at, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(admission_id) DO NOTHING
                """,
                (
                    decision.admission_id,
                    decision.projection_digest,
                    decision.source_projection_digest or decision.projection_digest,
                    decision.anchor_id,
                    decision.safe_slice_ref,
                    ADMISSION_VERSION,
                    decision.status,
                    decision.reason,
                    decision.work_domain,
                    decision.candidate_anchor,
                    canonical_json(decision.card_types),
                    payload,
                    payload_hash,
                    decision.expires_at,
                    decision.created_at,
                ),
            )
        if decision.status == "rejected":
            self.write_negative_cache(
                projection_digest=decision.projection_digest,
                reason=decision.reason,
                scope_digest=scope_digest(decision.scope_applications),
            )
        return {"admission_id": decision.admission_id, "payload_hash": payload_hash, "status": decision.status}

    def find_admissions_by_source_projection(self, projection_digest: str) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM admissions
                WHERE source_projection_digest=? AND admission_version=?
                ORDER BY anchor_id, created_at
                """,
                (projection_digest, ADMISSION_VERSION),
            ).fetchall()
        return [json.loads(row["payload_json"]) for row in rows]

    def prior_observations(
        self,
        owner_user_id: str,
        evidence: list[EvidenceClaim],
        current_digest: str,
    ) -> list[dict[str, Any]]:
        current_clusters = {
            claim.cluster_id for claim in evidence
            if claim.source_projection_digest == current_digest
        }
        if not current_clusters:
            return []
        by_cluster: dict[str, str] = {}
        for claim in reversed(evidence):
            if (
                claim.owner_user_id == owner_user_id
                and claim.cluster_id not in current_clusters
                and claim.source_availability == "readable"
                and claim.ledger_state in {"candidate", "attached"}
                and claim.source_projection_digest
            ):
                by_cluster.setdefault(claim.cluster_id, claim.claim_id)
            if len(by_cluster) == 3:
                break
        if not by_cluster:
            return []
        placeholders = ",".join("?" for _ in by_cluster)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT evidence.claim_id, admissions.payload_json
                FROM evidence JOIN admissions
                ON admissions.projection_digest=json_extract(evidence.payload_json,'$.source_projection_digest')
                AND admissions.candidate_anchor=evidence.candidate_anchor
                WHERE evidence.owner_user_id=? AND evidence.claim_id IN ({placeholders})
                  AND evidence.ledger_state IN ('candidate','attached')
                  AND evidence.source_availability='readable' AND admissions.status!='rejected'
                ORDER BY evidence.created_at DESC, evidence.claim_id LIMIT 3
                """,
                (owner_user_id, *by_cluster.values()),
            ).fetchall()
        observations = []
        for row in rows:
            data = json.loads(row["payload_json"])
            observations.append({
                "claim_ref": row["claim_id"],
                "terms": [term[:80] for term in data.get("semantic_match_terms", [])[:5]],
                "questions": [question[:160] for question in data.get("future_use_questions", [])[:2]],
            })
        return observations

    def prune_expired_unbound(
        self,
        now_value: str | None = None,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, int]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        guard = fence.checkpoint
        cutoff = now_value or now_iso()
        with self.transaction() as connection:
            guard()
            admission_rows = connection.execute(
                """
                SELECT admission_id FROM admissions
                WHERE status='unbound_work_candidate' AND expires_at!='' AND expires_at<=?
                """,
                (cutoff,),
            ).fetchall()
            fence.force()
            candidate_rows = connection.execute(
                """
                SELECT candidate_id FROM candidates
                WHERE state='unbound_work_candidate'
                  AND json_extract(payload_json, '$.expires_at')!=''
                  AND json_extract(payload_json, '$.expires_at')<=?
                """,
                (cutoff,),
            ).fetchall()
            knowledge_candidate_rows = connection.execute(
                """
                SELECT candidate_ref FROM knowledge_candidates
                WHERE state='unbound_work_candidate'
                  AND json_extract(payload_json, '$.expires_at')!=''
                  AND json_extract(payload_json, '$.expires_at')<=?
                """,
                (cutoff,),
            ).fetchall()
            admission_ids: list[tuple[str]] = []
            for row in admission_rows:
                guard()
                admission_ids.append((str(row["admission_id"]),))
            candidate_ids: list[tuple[str]] = []
            for row in candidate_rows:
                guard()
                candidate_ids.append((str(row["candidate_id"]),))
            knowledge_candidate_refs = [
                (str(row["candidate_ref"]),)
                for row in knowledge_candidate_rows
            ]
            fence.force()
            connection.executemany(
                "DELETE FROM admissions WHERE admission_id=?",
                admission_ids,
            )
            fence.force()
            connection.executemany(
                "DELETE FROM candidates WHERE candidate_id=?",
                candidate_ids,
            )
            connection.executemany(
                "DELETE FROM knowledge_candidates WHERE candidate_ref=?",
                knowledge_candidate_refs,
            )
            fence.force()
        for row in candidate_rows:
            fence.force()
            path = self.cache_root / "candidates" / f"{row['candidate_id']}.json"
            try:
                path.unlink()
            except FileNotFoundError:
                pass
        for row in knowledge_candidate_rows:
            path = (
                self.cache_root
                / "knowledge-candidates"
                / f"{row['candidate_ref']}.json"
            )
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            fence.force()
        return {
            "admissions": len(admission_rows),
            "candidates": len(candidate_rows),
            "knowledge_candidates": len(knowledge_candidate_rows),
        }

    def append_evidence(
        self,
        claim: EvidenceClaim,
        *,
        processing_unit_id: str = "",
    ) -> dict[str, Any]:
        with self.json_store.lock():
            keyring = self._keyring_locked()
            if (
                claim.source_availability == "readable"
                and claim.hmac_key_id != str(keyring["active_key_id"])
            ):
                raise UserDistillationSecretUnavailable(
                    "user_distillation_hmac_key_rotated_retry"
                )
            return self._append_evidence_locked(
                claim,
                processing_unit_id=processing_unit_id,
            )

    def _append_evidence_locked(
        self,
        claim: EvidenceClaim,
        *,
        processing_unit_id: str,
    ) -> dict[str, Any]:
        claim.validate()
        payload = canonical_json(to_plain(claim))
        payload_hash = sha256_text(payload)
        materialized_claim_id = claim.claim_id
        materialized_payload = payload
        materialized_payload_hash = payload_hash
        status = "created"
        with self.transaction() as connection:
            if processing_unit_id:
                processing = self._require_processing_unit_active_locked(
                    connection,
                    processing_unit_id,
                    owner_user_id=claim.owner_user_id,
                )
            existing = connection.execute(
                "SELECT payload_hash, payload_json FROM evidence WHERE claim_id=?",
                (claim.claim_id,),
            ).fetchone()
            if existing and existing["payload_hash"] != payload_hash:
                raise UserDistillationConflict("evidence_claim_id_conflict")
            duplicate = connection.execute(
                """
                SELECT claim_id, payload_json, payload_hash FROM evidence
                WHERE owner_user_id=? AND candidate_anchor=? AND source_hmac_digest=?
                  AND card_type=? AND ledger_state!='discarded'
                """,
                (
                    claim.owner_user_id,
                    claim.candidate_anchor,
                    claim.source_hmac_digest,
                    claim.card_type,
                ),
            ).fetchone()
            if duplicate and duplicate["claim_id"] != claim.claim_id:
                materialized_claim_id = str(duplicate["claim_id"])
                materialized_payload = str(duplicate["payload_json"])
                materialized_payload_hash = str(duplicate["payload_hash"])
                status = "duplicate"
            else:
                connection.execute(
                    """
                    INSERT INTO evidence(
                        claim_id, owner_user_id, candidate_anchor, card_type, cluster_id,
                        evidence_mode, ledger_state, source_hmac_digest, hmac_key_id,
                        source_availability, payload_json, payload_hash, ledger_revision,
                        created_at, updated_at
                    ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?,?)
                    ON CONFLICT(claim_id) DO NOTHING
                    """,
                    (
                        claim.claim_id,
                        claim.owner_user_id,
                        claim.candidate_anchor,
                        claim.card_type,
                        claim.cluster_id,
                        claim.evidence_mode,
                        claim.ledger_state,
                        claim.source_hmac_digest,
                        claim.hmac_key_id,
                        claim.source_availability,
                        payload,
                        payload_hash,
                        claim.created_at,
                        claim.updated_at,
                    ),
                )
                canonical = connection.execute(
                    "SELECT payload_json, payload_hash FROM evidence WHERE claim_id=?",
                    (claim.claim_id,),
                ).fetchone()
                if canonical is None:
                    raise UserDistillationConflict("evidence_commit_missing")
                materialized_payload = str(canonical["payload_json"])
                materialized_payload_hash = str(canonical["payload_hash"])
            if processing_unit_id:
                self._bind_processing_relations_locked(
                    connection,
                    processing_unit_id=processing_unit_id,
                    owner_user_id=str(processing["owner_user_id"]),
                    relation_refs={"evidence_claim": [materialized_claim_id]},
                )
            # Keep the DB write lock until the formal Evidence view is
            # materialized.  A semantic delete therefore cannot commit and be
            # followed by this writer restoring a stale pre-delete payload.
            materialized = json.loads(materialized_payload)
            self.json_store.write_json(
                self.evidence_path(
                    str(materialized["owner_user_id"]),
                    materialized_claim_id,
                ),
                materialized,
            )
        result = {
            "claim_id": materialized_claim_id,
            "status": status,
        }
        if status == "created":
            result["payload_hash"] = materialized_payload_hash
        return result

    def remap_evidence_clusters(
        self,
        *,
        owner_user_id: str,
        canonical_cluster_id: str,
        alias_cluster_ids: list[str],
    ) -> dict[str, Any]:
        """Atomically collapse newly verified conversation-cluster aliases.

        This is semantic identity repair, not content deduplication.  Only
        non-deleted evidence owned by the same principal is rewritten.  Any
        attached card that no longer meets its independent-cluster threshold
        is fenced as ``needs_refresh`` in the same SQLite transaction.
        """

        if not owner_user_id:
            raise ValueError("evidence_cluster_remap_owner_required")
        if not canonical_cluster_id.startswith("subject-hmac:"):
            raise ValueError("evidence_cluster_remap_canonical_invalid")
        aliases = sorted(
            {
                str(item)
                for item in alias_cluster_ids
                if str(item).startswith("subject-hmac:")
                and str(item) != canonical_cluster_id
            }
        )
        if not aliases:
            return {
                "status": "unchanged",
                "remapped_claim_ids": [],
                "affected_local_resource_ids": [],
                "cards_needing_refresh": [],
            }

        placeholders = ",".join("?" for _ in aliases)
        updated_at = now_iso()
        evidence_payloads: list[dict[str, Any]] = []
        remapped_claim_ids: list[str] = []
        affected_local_ids: list[str] = []
        cards_needing_refresh: list[str] = []
        with self.json_store.lock():
            subject_key = unprotect_secret_bytes(
                self._keyring_locked()["subject_identity_key"]
            )
            with self.transaction() as connection:
                rows = connection.execute(
                    f"""
                    SELECT * FROM evidence
                    WHERE owner_user_id=? AND ledger_state!='discarded'
                      AND cluster_id IN ({placeholders})
                    ORDER BY claim_id
                    """,
                    (owner_user_id, *aliases),
                ).fetchall()
                if not rows:
                    return {
                        "status": "unchanged",
                        "remapped_claim_ids": [],
                        "affected_local_resource_ids": [],
                        "cards_needing_refresh": [],
                    }
                claim_ids = [str(row["claim_id"]) for row in rows]
                claim_placeholders = ",".join("?" for _ in claim_ids)
                affected_local_ids = [
                    str(row["local_resource_id"])
                    for row in connection.execute(
                        f"""
                        SELECT DISTINCT relation.local_resource_id
                        FROM card_evidence_refs relation
                        JOIN evidence linked_evidence
                          ON linked_evidence.claim_id=relation.claim_id
                        JOIN card_controls control
                          ON control.local_resource_id=relation.local_resource_id
                        WHERE relation.claim_id IN ({claim_placeholders})
                          AND linked_evidence.owner_user_id=?
                          AND control.owner_user_id=?
                          AND control.lifecycle_status='active'
                        ORDER BY relation.local_resource_id
                        """,
                        (*claim_ids, owner_user_id, owner_user_id),
                    ).fetchall()
                ]
                for row in rows:
                    payload = json.loads(str(row["payload_json"]))
                    payload["cluster_id"] = canonical_cluster_id
                    payload["episode_id"] = self._evidence_subject_ref_with_key(
                        owner_user_id=owner_user_id,
                        subject_kind="work_episode",
                        semantic_value=(
                            f"{canonical_cluster_id}:"
                            f"{payload['episode_boundary_ref']}"
                        ),
                        subject_key=subject_key,
                    )
                    payload["updated_at"] = updated_at
                    payload_json = canonical_json(payload)
                    connection.execute(
                        """
                        UPDATE evidence SET cluster_id=?, payload_json=?,
                            payload_hash=?, ledger_revision=ledger_revision+1,
                            updated_at=?
                        WHERE claim_id=? AND owner_user_id=?
                          AND ledger_state!='discarded'
                        """,
                        (
                            canonical_cluster_id,
                            payload_json,
                            sha256_text(payload_json),
                            updated_at,
                            str(row["claim_id"]),
                            owner_user_id,
                        ),
                    )
                    evidence_payloads.append(payload)
                    remapped_claim_ids.append(str(row["claim_id"]))

                for local_resource_id in affected_local_ids:
                    control = connection.execute(
                        """
                        SELECT resource_type, maintenance_state
                        FROM card_controls
                        WHERE local_resource_id=? AND owner_user_id=?
                          AND lifecycle_status='active'
                        """,
                        (local_resource_id, owner_user_id),
                    ).fetchone()
                    if control is None:
                        continue
                    remaining = [
                        evidence_from_dict(json.loads(str(item["payload_json"])))
                        for item in connection.execute(
                            """
                            SELECT evidence.payload_json FROM evidence
                            JOIN card_evidence_refs relation
                              ON relation.claim_id=evidence.claim_id
                            WHERE relation.local_resource_id=?
                              AND evidence.owner_user_id=?
                              AND evidence.ledger_state!='discarded'
                            ORDER BY evidence.created_at, evidence.claim_id
                            """,
                            (local_resource_id, owner_user_id),
                        ).fetchall()
                    ]
                    if evidence_threshold(str(control["resource_type"]), remaining):
                        continue
                    cards_needing_refresh.append(local_resource_id)
                    if str(control["maintenance_state"]) == "needs_refresh":
                        continue
                    connection.execute(
                        """
                        UPDATE card_controls SET maintenance_state='needs_refresh',
                            control_revision=control_revision+1,
                            head_generation=head_generation+1, updated_at=?
                        WHERE local_resource_id=? AND owner_user_id=?
                        """,
                        (updated_at, local_resource_id, owner_user_id),
                    )
                self._materialize_evidence_payloads_locked(evidence_payloads)
        return {
            "status": "remapped",
            "remapped_claim_ids": remapped_claim_ids,
            "affected_local_resource_ids": affected_local_ids,
            "cards_needing_refresh": cards_needing_refresh,
        }

    def list_evidence(
        self,
        owner_user_id: str,
        candidate_anchor: str = "",
        card_type: str = "",
        include_discarded: bool = False,
    ) -> list[EvidenceClaim]:
        clauses = ["owner_user_id=?"]
        params: list[Any] = [owner_user_id]
        if candidate_anchor:
            clauses.append("candidate_anchor=?")
            params.append(candidate_anchor)
        if card_type:
            clauses.append("card_type=?")
            params.append(card_type)
        if not include_discarded:
            clauses.append("ledger_state!='discarded'")
        query = "SELECT payload_json FROM evidence WHERE " + " AND ".join(clauses) + " ORDER BY created_at"
        with self._connection() as connection:
            rows = connection.execute(query, tuple(params)).fetchall()
        return [evidence_from_dict(json.loads(row["payload_json"])) for row in rows]

    def update_evidence_state(
        self,
        claim_id: str,
        expected_ledger_revision: int,
        ledger_state: str,
        source_availability: str | None = None,
    ) -> int:
        if ledger_state not in {"candidate", "attached", "contradicted", "discarded"}:
            raise ValueError("invalid_ledger_state")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT payload_json, ledger_revision FROM evidence WHERE claim_id=?",
                (claim_id,),
            ).fetchone()
            if not row:
                raise KeyError("evidence_not_found")
            if int(row["ledger_revision"]) != int(expected_ledger_revision):
                raise UserDistillationConflict("evidence_ledger_revision_conflict")
            payload = json.loads(row["payload_json"])
            payload["ledger_state"] = ledger_state
            if source_availability:
                payload["source_availability"] = source_availability
            payload["updated_at"] = now_iso()
            revision = int(row["ledger_revision"]) + 1
            payload_json = canonical_json(payload)
            connection.execute(
                "UPDATE evidence SET ledger_state=?, source_availability=?, payload_json=?, payload_hash=?, ledger_revision=?, updated_at=? WHERE claim_id=?",
                (
                    ledger_state,
                    payload.get("source_availability", "readable"),
                    payload_json,
                    sha256_text(payload_json),
                    revision,
                    payload["updated_at"],
                    claim_id,
                ),
            )
        self.json_store.write_json(self.evidence_path(payload["owner_user_id"], claim_id), payload)
        return revision

    def reconcile_evidence_source_availability(
        self,
        owner_user_id: str,
        resolver: Callable[..., str],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, int]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT claim_id, ledger_revision, ledger_state, payload_json
                FROM evidence
                WHERE owner_user_id=? AND ledger_state!='discarded'
                ORDER BY claim_id
                """,
                (owner_user_id,),
            ).fetchall()
        updated = 0
        checked = 0
        for row in rows:
            fence.force()
            claim = evidence_from_dict(json.loads(str(row["payload_json"])))
            # Explicit owner commands and canonical hydration have no cursor
            # retention contract; they remain durable until owner control
            # removes them.
            if claim.source_cursor_to < 1:
                self._materialize_evidence_payload(
                    claim.claim_id,
                    json.loads(str(row["payload_json"])),
                )
                continue
            checked += 1
            if claim.source_availability == "readable":
                availability = str(
                    resolver(
                        source_ref_id=claim.source_ref_id,
                        source_generation=claim.source_generation,
                        source_cursor_from=claim.source_cursor_from,
                        source_cursor_to=claim.source_cursor_to,
                    )
                )
                if availability not in {
                    "readable",
                    "pruned",
                    "missing",
                    "permission_lost",
                }:
                    raise ValueError("evidence_source_availability_invalid")
                if availability != "readable":
                    self.update_evidence_state(
                        claim.claim_id,
                        int(row["ledger_revision"]),
                        str(row["ledger_state"]),
                        availability,
                    )
                    updated += 1
            with self._connection() as connection:
                canonical = connection.execute(
                    "SELECT payload_json FROM evidence WHERE claim_id=?",
                    (claim.claim_id,),
                ).fetchone()
            if canonical is not None:
                self._materialize_evidence_payload(
                    claim.claim_id,
                    json.loads(str(canonical["payload_json"])),
                )
        fence.force()
        return {"checked": checked, "updated": updated}

    def upsert_candidate(
        self,
        value: dict[str, Any],
        *,
        processing_unit_id: str = "",
    ) -> None:
        candidate_id = str(value.get("candidate_id", ""))
        owner_user_id = str(value.get("owner_user_id", ""))
        evidence_refs = [str(item) for item in value.get("evidence_refs", [])]
        if not candidate_id or not owner_user_id:
            raise ValueError("candidate_identity_required")
        if any(not item for item in evidence_refs) or len(set(evidence_refs)) != len(
            evidence_refs
        ):
            raise ValueError("candidate_evidence_refs_invalid")
        payload = canonical_json(value)
        with self.transaction() as connection:
            if processing_unit_id:
                processing = self._require_processing_unit_active_locked(
                    connection,
                    processing_unit_id,
                    owner_user_id=owner_user_id,
                )
            if evidence_refs:
                placeholders = ",".join("?" for _ in evidence_refs)
                evidence_rows = connection.execute(
                    f"""
                    SELECT claim_id FROM evidence
                    WHERE owner_user_id=? AND ledger_state!='discarded'
                      AND claim_id IN ({placeholders})
                    """,
                    (owner_user_id, *evidence_refs),
                ).fetchall()
                if {str(row["claim_id"]) for row in evidence_rows} != set(
                    evidence_refs
                ):
                    raise UserDistillationConflict(
                        "candidate_evidence_owner_or_state_conflict"
                    )
            connection.execute(
                """
                INSERT INTO candidates(candidate_id, owner_user_id, candidate_anchor, card_type, state, payload_json, updated_at)
                VALUES(?,?,?,?,?,?,?)
                ON CONFLICT(candidate_id) DO UPDATE SET
                    state=excluded.state, payload_json=excluded.payload_json, updated_at=excluded.updated_at
                """,
                (
                    candidate_id,
                    owner_user_id,
                    str(value.get("candidate_anchor", "")),
                    str(value.get("card_type", "")),
                    str(value.get("state", "inferred")),
                    payload,
                    now_iso(),
                ),
            )
            connection.execute(
                "DELETE FROM candidate_evidence_refs WHERE candidate_id=?",
                (candidate_id,),
            )
            connection.executemany(
                """
                INSERT INTO candidate_evidence_refs(candidate_id, claim_id, created_at)
                VALUES(?,?,?)
                """,
                [(candidate_id, claim_id, now_iso()) for claim_id in evidence_refs],
            )
            if processing_unit_id:
                self._bind_processing_relations_locked(
                    connection,
                    processing_unit_id=processing_unit_id,
                    owner_user_id=str(processing["owner_user_id"]),
                    relation_refs={"candidate": [candidate_id]},
                )
            self.json_store.write_json(
                self.cache_root / "candidates" / f"{candidate_id}.json",
                value,
            )

    def get_candidate(self, candidate_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT payload_json FROM candidates WHERE candidate_id=?", (candidate_id,)
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def upsert_knowledge_candidate(
        self,
        value: dict[str, Any],
        *,
        processing_unit_id: str = "",
    ) -> dict[str, Any]:
        candidate_ref = str(value.get("candidate_ref", ""))
        owner_user_id = str(value.get("owner_user_id", ""))
        candidate_anchor = str(value.get("candidate_anchor", ""))
        candidate_label = str(value.get("candidate_label", "")).strip()
        work_domain = str(value.get("work_domain", ""))
        card_types = sorted(
            {str(item) for item in value.get("card_types", []) if str(item)}
        )
        missing_gaps = sorted(
            {str(item) for item in value.get("missing_evidence", []) if str(item)}
        )
        evidence_refs = sorted(
            {str(item) for item in value.get("evidence_refs", []) if str(item)}
        )
        semantic_match_terms = list(
            dict.fromkeys(
                str(item).strip()[:100]
                for item in value.get("semantic_match_terms", [])
                if str(item).strip()
            )
        )[:24]
        future_use_questions = list(
            dict.fromkeys(
                str(item).strip()[:240]
                for item in value.get("future_use_questions", [])
                if str(item).strip()
            )
        )[:10]
        if (
            not candidate_ref
            or not owner_user_id
            or not candidate_anchor
            or not candidate_label
            or not work_domain
            or not card_types
        ):
            raise ValueError("knowledge_candidate_identity_incomplete")
        if work_domain not in WORK_DOMAINS:
            raise ValueError("knowledge_candidate_work_domain_invalid")
        if not set(card_types).issubset(CARD_TYPES):
            raise ValueError("knowledge_candidate_card_type_invalid")
        if not set(missing_gaps).issubset(ADMISSION_EVIDENCE_GAPS):
            raise ValueError("knowledge_candidate_missing_gap_invalid")
        state = str(value.get("state", "unbound_work_candidate"))
        if state not in {
            "unbound_work_candidate",
            "insufficient_evidence",
            "ready_for_extraction",
            "formalizing",
            "formalized",
        }:
            raise ValueError("knowledge_candidate_state_invalid")
        payload_value = {
            **value,
            "candidate_ref": candidate_ref,
            "owner_user_id": owner_user_id,
            "candidate_anchor": candidate_anchor,
            "candidate_label": candidate_label[:160],
            "work_domain": work_domain,
            "card_types": card_types,
            "missing_evidence": missing_gaps,
            "evidence_refs": evidence_refs,
            "semantic_match_terms": semantic_match_terms,
            "future_use_questions": future_use_questions,
            "state": state,
            "created_at": str(value.get("created_at") or now_iso()),
            "updated_at": now_iso(),
        }
        payload = canonical_json(payload_value)
        with self.transaction() as connection:
            if processing_unit_id:
                processing = self._require_processing_unit_active_locked(
                    connection,
                    processing_unit_id,
                    owner_user_id=owner_user_id,
                )
            existing = connection.execute(
                """SELECT owner_user_id, candidate_anchor, payload_json
                FROM knowledge_candidates WHERE candidate_ref=?""",
                (candidate_ref,),
            ).fetchone()
            if existing and (
                str(existing["owner_user_id"]) != owner_user_id
                or str(existing["candidate_anchor"]) != candidate_anchor
            ):
                raise UserDistillationConflict(
                    "knowledge_candidate_identity_conflict"
                )
            existing_payload = (
                json.loads(str(existing["payload_json"]))
                if existing is not None
                else {}
            )
            existing_refs = {
                str(row["claim_id"])
                for row in connection.execute(
                    """SELECT claim_id
                    FROM knowledge_candidate_evidence_refs
                    WHERE candidate_ref=?""",
                    (candidate_ref,),
                ).fetchall()
            }
            evidence_refs = sorted(existing_refs | set(evidence_refs))
            card_types = sorted(
                {
                    *[
                        str(item)
                        for item in existing_payload.get("card_types", [])
                        if str(item)
                    ],
                    *card_types,
                }
            )
            semantic_match_terms = list(
                dict.fromkeys(
                    [
                        *[
                            str(item)
                            for item in existing_payload.get(
                                "semantic_match_terms", []
                            )
                            if str(item)
                        ],
                        *semantic_match_terms,
                    ]
                )
            )[:24]
            future_use_questions = list(
                dict.fromkeys(
                    [
                        *[
                            str(item)
                            for item in existing_payload.get(
                                "future_use_questions", []
                            )
                            if str(item)
                        ],
                        *future_use_questions,
                    ]
                )
            )[:10]
            if existing is not None:
                missing_gaps = sorted(
                    set(missing_gaps)
                    & {
                        str(item)
                        for item in existing_payload.get(
                            "missing_evidence", []
                        )
                        if str(item)
                    }
                )
            state_order = {
                "unbound_work_candidate": 0,
                "insufficient_evidence": 1,
                "ready_for_extraction": 2,
                "formalizing": 3,
                "formalized": 4,
            }
            existing_state = str(existing_payload.get("state", ""))
            if state_order.get(existing_state, -1) > state_order[state]:
                state = existing_state
            payload_value.update(
                {
                    "candidate_label": str(
                        existing_payload.get("candidate_label")
                        or candidate_label
                    )[:160],
                    "card_types": card_types,
                    "missing_evidence": missing_gaps,
                    "evidence_refs": evidence_refs,
                    "semantic_match_terms": semantic_match_terms,
                    "future_use_questions": future_use_questions,
                    "state": state,
                    "created_at": str(
                        existing_payload.get("created_at")
                        or payload_value["created_at"]
                    ),
                    "updated_at": now_iso(),
                }
            )
            payload = canonical_json(payload_value)
            if evidence_refs:
                placeholders = ",".join("?" for _ in evidence_refs)
                rows = connection.execute(
                    f"""
                    SELECT claim_id FROM evidence
                    WHERE owner_user_id=? AND ledger_state!='discarded'
                      AND claim_id IN ({placeholders})
                    """,
                    (owner_user_id, *evidence_refs),
                ).fetchall()
                if {str(row["claim_id"]) for row in rows} != set(
                    evidence_refs
                ):
                    raise UserDistillationConflict(
                        "knowledge_candidate_evidence_conflict"
                    )
            connection.execute(
                """
                INSERT INTO knowledge_candidates(
                    candidate_ref, owner_user_id, candidate_anchor,
                    candidate_label, work_domain, state, payload_json,
                    created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,?,?)
                ON CONFLICT(candidate_ref) DO UPDATE SET
                    candidate_label=excluded.candidate_label,
                    work_domain=excluded.work_domain,
                    state=excluded.state,
                    payload_json=excluded.payload_json,
                    updated_at=excluded.updated_at
                """,
                (
                    candidate_ref,
                    owner_user_id,
                    candidate_anchor,
                    candidate_label[:160],
                    work_domain,
                    state,
                    payload,
                    payload_value["created_at"],
                    payload_value["updated_at"],
                ),
            )
            connection.executemany(
                """
                INSERT OR IGNORE INTO knowledge_candidate_evidence_refs(
                    candidate_ref, claim_id, created_at
                ) VALUES(?,?,?)
                """,
                [
                    (candidate_ref, claim_id, now_iso())
                    for claim_id in evidence_refs
                ],
            )
            if processing_unit_id:
                self._bind_processing_relations_locked(
                    connection,
                    processing_unit_id=processing_unit_id,
                    owner_user_id=str(processing["owner_user_id"]),
                    relation_refs={"candidate": [candidate_ref]},
                )
        self.json_store.write_json(
            self.cache_root
            / "knowledge-candidates"
            / f"{candidate_ref}.json",
            payload_value,
        )
        return payload_value

    def get_knowledge_candidate(
        self,
        candidate_ref: str,
        *,
        owner_user_id: str = "",
    ) -> dict[str, Any] | None:
        query = "SELECT payload_json FROM knowledge_candidates WHERE candidate_ref=?"
        params: tuple[Any, ...] = (candidate_ref,)
        if owner_user_id:
            query += " AND owner_user_id=?"
            params = (candidate_ref, owner_user_id)
        with self._connection() as connection:
            row = connection.execute(query, params).fetchone()
            if row is None:
                return None
            value = json.loads(str(row["payload_json"]))
            evidence_rows = connection.execute(
                """
                SELECT relation.claim_id
                FROM knowledge_candidate_evidence_refs relation
                JOIN evidence ON evidence.claim_id=relation.claim_id
                WHERE relation.candidate_ref=?
                  AND evidence.ledger_state!='discarded'
                ORDER BY relation.claim_id
                """,
                (candidate_ref,),
            ).fetchall()
        value["evidence_refs"] = [
            str(item["claim_id"]) for item in evidence_rows
        ]
        return value

    def list_knowledge_candidates(
        self,
        owner_user_id: str,
        *,
        limit: int = 40,
    ) -> list[dict[str, Any]]:
        page_limit = max(1, min(int(limit), 40))
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT payload_json FROM knowledge_candidates
                WHERE owner_user_id=?
                ORDER BY CASE state
                    WHEN 'unbound_work_candidate' THEN 0
                    WHEN 'insufficient_evidence' THEN 1
                    WHEN 'ready_for_extraction' THEN 2
                    WHEN 'formalizing' THEN 3
                    ELSE 4
                END,
                updated_at DESC, candidate_ref
                LIMIT ?
                """,
                (owner_user_id, page_limit),
            ).fetchall()
            values: list[dict[str, Any]] = []
            for row in rows:
                value = json.loads(str(row["payload_json"]))
                evidence_rows = connection.execute(
                    """
                    SELECT relation.claim_id
                    FROM knowledge_candidate_evidence_refs relation
                    JOIN evidence ON evidence.claim_id=relation.claim_id
                    WHERE relation.candidate_ref=?
                      AND evidence.ledger_state!='discarded'
                    ORDER BY relation.claim_id
                    """,
                    (str(value.get("candidate_ref", "")),),
                ).fetchall()
                value["evidence_refs"] = [
                    str(item["claim_id"]) for item in evidence_rows
                ]
                values.append(value)
        return values

    def list_knowledge_candidates_for_evidence(
        self,
        owner_user_id: str,
        claim_ids: list[str],
    ) -> list[dict[str, Any]]:
        normalized = sorted({str(item) for item in claim_ids if str(item)})
        if not normalized:
            return []
        placeholders = ",".join("?" for _ in normalized)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT DISTINCT candidate.candidate_ref
                FROM knowledge_candidates candidate
                JOIN knowledge_candidate_evidence_refs relation
                  ON relation.candidate_ref=candidate.candidate_ref
                WHERE candidate.owner_user_id=?
                  AND relation.claim_id IN ({placeholders})
                ORDER BY candidate.candidate_ref
                """,
                (owner_user_id, *normalized),
            ).fetchall()
        refs = [str(row["candidate_ref"]) for row in rows]
        results: list[dict[str, Any]] = []
        for candidate_ref in refs:
            value = self.get_knowledge_candidate(
                candidate_ref,
                owner_user_id=owner_user_id,
            )
            if value is not None:
                results.append(value)
        return results

    def record_card_control(
        self,
        card: KnowledgeCardDraft,
        local_revision: int,
        local_content_hash: str,
        *,
        canonical_resource_id: str = "",
        accepted_canonical_revision: int = 0,
        accepted_canonical_content_hash: str = "",
        binding_status: str = "local_only",
    ) -> dict[str, Any]:
        card.validate()
        if binding_status not in CARD_BINDING_STATUSES:
            raise ValueError("invalid_binding_status")
        with self.transaction() as connection:
            control, evidence_payloads = self._record_card_control_locked(
                connection,
                card,
                local_revision,
                local_content_hash,
                canonical_resource_id=canonical_resource_id,
                accepted_canonical_revision=accepted_canonical_revision,
                accepted_canonical_content_hash=accepted_canonical_content_hash,
                binding_status=binding_status,
            )
            self._materialize_evidence_payloads_locked(evidence_payloads)
        return control

    def commit_processing_card_effect(
        self,
        *,
        processing_unit_id: str,
        card: KnowledgeCardDraft,
        append_effect: Callable[[], dict[str, Any]],
        canonical_resource_id: str = "",
        accepted_canonical_revision: int = 0,
        accepted_canonical_content_hash: str = "",
        binding_status: str = "local_only",
    ) -> dict[str, Any]:
        """Atomically fence delete against generated-card materialization.

        The SQLite write transaction is deliberately held while the generated
        repository appends its revision. Any evidence/card purge therefore
        runs either before this effect (and makes the unit non-active) or after
        both the generated revision and its exact local control are committed.
        """

        card.validate()
        if binding_status not in CARD_BINDING_STATUSES:
            raise ValueError("invalid_binding_status")
        with self.transaction() as connection:
            processing = self._require_processing_unit_active_locked(
                connection,
                processing_unit_id,
                owner_user_id=card.owner_user_id,
            )
            bound = connection.execute(
                """
                SELECT 1 FROM processing_resource_relations
                WHERE processing_unit_id=? AND relation_kind='local_resource'
                  AND relation_id=?
                """,
                (processing_unit_id, card.local_resource_id),
            ).fetchone()
            if bound is None:
                raise UserDistillationConflict(
                    "processing_card_relation_required"
                )
            self._require_live_card_evidence_locked(connection, card)
            generated = dict(append_effect())
            actual_local_id = str(generated.get("local_resource_id", ""))
            local_revision = int(generated.get("local_revision", 0) or 0)
            local_content_hash = str(generated.get("local_content_hash", ""))
            if (
                not actual_local_id
                or local_revision <= 0
                or local_content_hash != card.content_hash
            ):
                raise UserDistillationConflict(
                    "processing_generated_card_effect_invalid"
                )
            card.local_resource_id = actual_local_id
            self._bind_processing_relations_locked(
                connection,
                processing_unit_id=processing_unit_id,
                owner_user_id=str(processing["owner_user_id"]),
                relation_refs={"local_resource": [actual_local_id]},
            )
            control, evidence_payloads = self._record_card_control_locked(
                connection,
                card,
                local_revision,
                local_content_hash,
                canonical_resource_id=canonical_resource_id,
                accepted_canonical_revision=accepted_canonical_revision,
                accepted_canonical_content_hash=accepted_canonical_content_hash,
                binding_status=binding_status,
            )
            self._materialize_evidence_payloads_locked(evidence_payloads)
        return {"generated": generated, "card_control": control}

    def run_processing_effect(
        self,
        *,
        processing_unit_id: str,
        owner_user_id: str,
        effect: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        """Run one external semantic write while delete holds the same DB fence."""

        with self.transaction() as connection:
            self._require_processing_unit_active_locked(
                connection,
                processing_unit_id,
                owner_user_id=owner_user_id,
            )
            result = dict(effect())
            self._require_processing_unit_active_locked(
                connection,
                processing_unit_id,
                owner_user_id=owner_user_id,
            )
        return result

    @staticmethod
    def _require_live_card_evidence_locked(
        connection: sqlite3.Connection,
        card: KnowledgeCardDraft,
    ) -> None:
        evidence_refs = sorted(set(card.evidence_refs))
        placeholders = ",".join("?" for _ in evidence_refs)
        rows = connection.execute(
            f"""
            SELECT claim_id FROM evidence
            WHERE owner_user_id=? AND ledger_state!='discarded'
              AND claim_id IN ({placeholders})
            """,
            (card.owner_user_id, *evidence_refs),
        ).fetchall()
        if {str(row["claim_id"]) for row in rows} != set(evidence_refs):
            raise UserDistillationConflict(
                "card_evidence_owner_or_state_conflict"
            )

    def _record_card_control_locked(
        self,
        connection: sqlite3.Connection,
        card: KnowledgeCardDraft,
        local_revision: int,
        local_content_hash: str,
        *,
        canonical_resource_id: str,
        accepted_canonical_revision: int,
        accepted_canonical_content_hash: str,
        binding_status: str,
    ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
        self._require_live_card_evidence_locked(connection, card)
        evidence_payloads: list[dict[str, Any]] = []
        row = connection.execute(
            """
            SELECT local_revision, local_content_hash, head_generation,
                   lifecycle_epoch, control_revision
            FROM card_controls WHERE local_resource_id=?
            """,
            (card.local_resource_id,),
        ).fetchone()
        if row:
            if local_revision < int(row["local_revision"]):
                raise UserDistillationConflict("card_local_revision_regression")
            if (
                local_revision == int(row["local_revision"])
                and local_content_hash != row["local_content_hash"]
            ):
                raise UserDistillationConflict("card_local_revision_hash_conflict")
            current_refs = {
                str(item["claim_id"])
                for item in connection.execute(
                    """
                    SELECT claim_id FROM card_evidence_refs
                    WHERE local_resource_id=?
                    """,
                    (card.local_resource_id,),
                ).fetchall()
            }
            current_control = connection.execute(
                "SELECT * FROM card_controls WHERE local_resource_id=?",
                (card.local_resource_id,),
            ).fetchone()
            # A stable candidate identity may be materialized concurrently by
            # independent conversation projections.  Evidence is cumulative;
            # explicit evidence deletion has its own fenced cleanup path and
            # must not be simulated by a later revision that simply observed
            # a smaller subset.
            desired_refs = current_refs | set(card.evidence_refs)
            if (
                local_revision == int(row["local_revision"])
                and local_content_hash == row["local_content_hash"]
                and current_refs == desired_refs
                and current_control["canonical_resource_id"]
                == canonical_resource_id
                and int(current_control["accepted_canonical_revision"])
                == accepted_canonical_revision
                and current_control["accepted_canonical_content_hash"]
                == accepted_canonical_content_hash
                and current_control["binding_status"] == binding_status
                and current_control["confirmation_state"]
                == card.confirmation_state
                and current_control["maintenance_state"]
                == card.maintenance_state
                and current_control["lifecycle_status"]
                == card.lifecycle_status
            ):
                return dict(current_control), evidence_payloads
            head_generation = int(row["head_generation"]) + (
                1 if local_revision > int(row["local_revision"]) else 0
            )
            lifecycle_epoch = int(row["lifecycle_epoch"])
            control_revision = int(row["control_revision"]) + 1
        else:
            current_refs = set()
            head_generation = 1
            lifecycle_epoch = 1
            control_revision = 1
        connection.execute(
            """
            INSERT INTO card_controls(
                local_resource_id, owner_user_id, resource_type,
                candidate_anchor, candidate_identity, local_revision,
                local_content_hash, canonical_resource_id,
                accepted_canonical_revision, accepted_canonical_content_hash,
                binding_status, confirmation_state, maintenance_state,
                lifecycle_status, lifecycle_epoch, head_generation,
                control_revision, updated_at
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(local_resource_id) DO UPDATE SET
                local_revision=excluded.local_revision,
                local_content_hash=excluded.local_content_hash,
                canonical_resource_id=excluded.canonical_resource_id,
                accepted_canonical_revision=excluded.accepted_canonical_revision,
                accepted_canonical_content_hash=excluded.accepted_canonical_content_hash,
                binding_status=excluded.binding_status,
                confirmation_state=excluded.confirmation_state,
                maintenance_state=excluded.maintenance_state,
                lifecycle_status=excluded.lifecycle_status,
                lifecycle_epoch=excluded.lifecycle_epoch,
                head_generation=excluded.head_generation,
                control_revision=excluded.control_revision,
                updated_at=excluded.updated_at
            """,
            (
                card.local_resource_id,
                card.owner_user_id,
                card.resource_type,
                card.candidate_anchor,
                card.candidate_identity,
                local_revision,
                local_content_hash,
                canonical_resource_id,
                accepted_canonical_revision,
                accepted_canonical_content_hash,
                binding_status,
                card.confirmation_state,
                card.maintenance_state,
                card.lifecycle_status,
                lifecycle_epoch,
                head_generation,
                control_revision,
                now_iso(),
            ),
        )
        connection.execute(
            "DELETE FROM card_evidence_refs WHERE local_resource_id=?",
            (card.local_resource_id,),
        )
        desired_refs = current_refs | set(card.evidence_refs)
        connection.executemany(
            """
            INSERT INTO card_evidence_refs(local_resource_id, claim_id, created_at)
            VALUES(?,?,?)
            """,
            [
                (card.local_resource_id, claim_id, now_iso())
                for claim_id in sorted(desired_refs)
            ],
        )
        for claim_id in sorted(desired_refs):
            evidence_row = connection.execute(
                "SELECT * FROM evidence WHERE claim_id=? AND owner_user_id=?",
                (claim_id, card.owner_user_id),
            ).fetchone()
            if evidence_row is None or evidence_row["ledger_state"] == "discarded":
                raise UserDistillationConflict(
                    "card_evidence_owner_or_state_conflict"
                )
            payload = json.loads(evidence_row["payload_json"])
            count = int(
                connection.execute(
                    "SELECT COUNT(*) FROM card_evidence_refs WHERE claim_id=?",
                    (claim_id,),
                ).fetchone()[0]
            )
            state = "attached" if count else "candidate"
            if (
                int(payload.get("live_card_ref_count", 0) or 0) == count
                and payload.get("ledger_state") == state
            ):
                continue
            payload["live_card_ref_count"] = count
            payload["ledger_state"] = state
            payload["updated_at"] = now_iso()
            payload_json = canonical_json(payload)
            connection.execute(
                """
                UPDATE evidence SET ledger_state=?, payload_json=?, payload_hash=?,
                    ledger_revision=ledger_revision+1, updated_at=?
                WHERE claim_id=?
                """,
                (
                    state,
                    payload_json,
                    sha256_text(payload_json),
                    payload["updated_at"],
                    claim_id,
                ),
            )
            evidence_payloads.append(payload)
        control = connection.execute(
            "SELECT * FROM card_controls WHERE local_resource_id=?",
            (card.local_resource_id,),
        ).fetchone()
        if control is None:
            raise UserDistillationConflict("card_control_commit_missing")
        return dict(control), evidence_payloads

    def _materialize_evidence_payloads_locked(
        self,
        evidence_payloads: list[dict[str, Any]],
    ) -> None:
        for payload in evidence_payloads:
            self.json_store.write_json(
                self.evidence_path(
                    str(payload["owner_user_id"]),
                    str(payload["claim_id"]),
                ),
                payload,
            )

    def get_card_control(self, local_resource_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM card_controls WHERE local_resource_id=?",
                (local_resource_id,),
            ).fetchone()
        return dict(row) if row else None

    def project_generated_receipt(
        self,
        *,
        owner_user_id: str,
        local_resource_id: str,
        local_revision: int,
        local_content_hash: str,
        proposal_id: str,
        proposal_payload_hash: str,
        canonical_resource_id: str,
        accepted_canonical_revision: int,
        accepted_canonical_content_hash: str,
        receipt_cursor: int,
        outcome: str,
    ) -> dict[str, Any]:
        """CAS-project one terminal Generated receipt into the User read model.

        The generic Generated canonical-link remains authoritative.  This table
        only keeps the exact accepted base needed by the next distillation run.
        Replaying the same receipt is a no-op; older cursors never regress the
        base and equal cursors with different identities fail closed.
        """

        if not owner_user_id or not local_resource_id:
            raise ValueError("user_receipt_projection_identity_required")
        if int(local_revision) < 1 or not local_content_hash:
            raise ValueError("user_receipt_projection_local_revision_required")
        if not proposal_id or not proposal_payload_hash:
            raise ValueError("user_receipt_projection_proposal_required")
        if outcome not in {"completed", "review_required", "rejected"}:
            raise ValueError("user_receipt_projection_terminal_outcome_required")
        if outcome == "completed":
            if (
                not canonical_resource_id
                or int(accepted_canonical_revision) < 1
                or not accepted_canonical_content_hash
            ):
                raise ValueError(
                    "user_receipt_projection_canonical_base_required"
                )
        elif (
            canonical_resource_id
            or int(accepted_canonical_revision) != 0
            or accepted_canonical_content_hash
        ):
            raise ValueError(
                "user_receipt_projection_noncompleted_base_forbidden"
            )
        if int(receipt_cursor) < 1:
            raise ValueError("user_receipt_projection_cursor_required")

        with self.transaction() as connection:
            row = connection.execute(
                """
                SELECT * FROM card_controls
                WHERE local_resource_id=? AND owner_user_id=?
                """,
                (local_resource_id, owner_user_id),
            ).fetchone()
            if row is None:
                raise KeyError("user_receipt_projection_card_missing")
            if row["lifecycle_status"] != "active":
                raise UserDistillationConflict(
                    "user_receipt_projection_card_inactive"
                )
            current_local_revision = int(row["local_revision"])
            if current_local_revision < int(local_revision):
                raise UserDistillationConflict(
                    "user_receipt_projection_local_revision_ahead"
                )
            if (
                current_local_revision == int(local_revision)
                and row["local_content_hash"] != local_content_hash
            ):
                raise UserDistillationConflict(
                    "user_receipt_projection_local_hash_conflict"
                )

            current_cursor = int(row["binding_receipt_cursor"])
            if int(receipt_cursor) < current_cursor:
                return {
                    "status": "stale_receipt",
                    "local_resource_id": local_resource_id,
                    "binding_receipt_cursor": current_cursor,
                }
            exact_terminal = (
                row["binding_proposal_id"] == proposal_id
                and row["binding_proposal_payload_hash"]
                == proposal_payload_hash
                and row["binding_terminal_outcome"] == outcome
            )
            if outcome == "completed":
                exact_terminal = exact_terminal and (
                    row["canonical_resource_id"] == canonical_resource_id
                    and int(row["accepted_canonical_revision"])
                    == int(accepted_canonical_revision)
                    and row["accepted_canonical_content_hash"]
                    == accepted_canonical_content_hash
                )
            if int(receipt_cursor) == current_cursor:
                if current_cursor > 0 and exact_terminal:
                    return {
                        "status": "already_projected",
                        "local_resource_id": local_resource_id,
                        "binding_receipt_cursor": current_cursor,
                    }
                raise UserDistillationConflict(
                    "user_receipt_projection_cursor_conflict"
                )

            if outcome == "completed":
                current_canonical_id = str(row["canonical_resource_id"])
                current_canonical_revision = int(
                    row["accepted_canonical_revision"]
                )
                current_canonical_hash = str(
                    row["accepted_canonical_content_hash"]
                )
                if (
                    current_canonical_id
                    and current_canonical_id != canonical_resource_id
                ):
                    raise UserDistillationConflict(
                        "user_receipt_projection_canonical_identity_conflict"
                    )
                if current_canonical_revision > int(
                    accepted_canonical_revision
                ):
                    raise UserDistillationConflict(
                        "user_receipt_projection_canonical_revision_regression"
                    )
                if (
                    current_canonical_revision
                    == int(accepted_canonical_revision)
                    and current_canonical_hash
                    and current_canonical_hash
                    != accepted_canonical_content_hash
                ):
                    raise UserDistillationConflict(
                        "user_receipt_projection_canonical_hash_conflict"
                    )

            receipt_is_current_head = current_local_revision == int(
                local_revision
            )
            terminal_binding_status = {
                "completed": "bound",
                "review_required": "conflict",
                "rejected": "rejected",
            }[outcome]
            next_binding_status = str(row["binding_status"])
            if receipt_is_current_head:
                next_binding_status = terminal_binding_status
            next_canonical_resource_id = str(row["canonical_resource_id"])
            next_canonical_revision = int(row["accepted_canonical_revision"])
            next_canonical_hash = str(
                row["accepted_canonical_content_hash"]
            )
            if outcome == "completed":
                next_canonical_resource_id = canonical_resource_id
                next_canonical_revision = int(accepted_canonical_revision)
                next_canonical_hash = accepted_canonical_content_hash
            connection.execute(
                """
                UPDATE card_controls SET
                    canonical_resource_id=?,
                    accepted_canonical_revision=?,
                    accepted_canonical_content_hash=?,
                    binding_proposal_id=?,
                    binding_proposal_payload_hash=?,
                    binding_receipt_cursor=?,
                    binding_terminal_outcome=?,
                    binding_status=?,
                    control_revision=control_revision+1,
                    updated_at=?
                WHERE local_resource_id=? AND owner_user_id=?
                """,
                (
                    next_canonical_resource_id,
                    next_canonical_revision,
                    next_canonical_hash,
                    proposal_id,
                    proposal_payload_hash,
                    int(receipt_cursor),
                    outcome,
                    next_binding_status,
                    now_iso(),
                    local_resource_id,
                    owner_user_id,
                ),
            )
            return {
                "status": (
                    terminal_binding_status
                    if receipt_is_current_head
                    else (
                        "canonical_base_advanced"
                        if outcome == "completed"
                        else "historical_terminal_recorded"
                    )
                ),
                "local_resource_id": local_resource_id,
                "canonical_resource_id": next_canonical_resource_id,
                "accepted_canonical_revision": next_canonical_revision,
                "accepted_canonical_content_hash": next_canonical_hash,
                "binding_receipt_cursor": int(receipt_cursor),
                "binding_terminal_outcome": outcome,
            }

    def get_evidence_control(self, owner_user_id: str, claim_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM evidence WHERE owner_user_id=? AND claim_id=?",
                (owner_user_id, claim_id),
            ).fetchone()
        if not row:
            return None
        value = dict(row)
        value["payload"] = json.loads(value.pop("payload_json"))
        return value

    def get_owner_command_effect(self, command_id: str, effect_name: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM owner_command_effects WHERE command_id=? AND effect_name=?",
                (command_id, effect_name),
            ).fetchone()
        if not row:
            return None
        value = dict(row)
        value["result"] = json.loads(value.pop("result_json"))
        return value

    def record_owner_command_effect(
        self,
        command_id: str,
        command_payload_hash: str,
        effect_name: str,
        result: dict[str, Any],
    ) -> dict[str, Any]:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM owner_command_effects WHERE command_id=? AND effect_name=?",
                (command_id, effect_name),
            ).fetchone()
            if row:
                if row["command_payload_hash"] != command_payload_hash:
                    raise UserDistillationConflict("owner_command_effect_payload_conflict")
                return json.loads(row["result_json"])
            connection.execute(
                """
                INSERT INTO owner_command_effects(
                    command_id, effect_name, command_payload_hash, result_json, created_at
                ) VALUES(?,?,?,?,?)
                """,
                (command_id, effect_name, command_payload_hash, canonical_json(result), now_iso()),
            )
        return dict(result)

    def confirm_card_control(
        self,
        *,
        command_id: str,
        command_payload_hash: str,
        owner_user_id: str,
        local_resource_id: str,
        exact_revision: int,
        exact_content_hash: str,
        expected_head_generation: int,
        expected_lifecycle_epoch: int,
        applied_head_generation: int,
    ) -> dict[str, Any]:
        effect_name = "confirm_local_card"
        with self.transaction() as connection:
            effect = connection.execute(
                "SELECT * FROM owner_command_effects WHERE command_id=? AND effect_name=?",
                (command_id, effect_name),
            ).fetchone()
            if effect:
                if effect["command_payload_hash"] != command_payload_hash:
                    raise UserDistillationConflict("owner_command_effect_payload_conflict")
                return json.loads(effect["result_json"])
            row = connection.execute(
                "SELECT * FROM card_controls WHERE local_resource_id=? AND owner_user_id=?",
                (local_resource_id, owner_user_id),
            ).fetchone()
            if not row:
                raise KeyError("card_control_not_found")
            if row["lifecycle_status"] != "active":
                raise UserDistillationConflict("card_control_inactive")
            if int(row["lifecycle_epoch"]) != int(expected_lifecycle_epoch):
                raise UserDistillationConflict("card_lifecycle_epoch_conflict")
            if int(row["head_generation"]) != int(expected_head_generation):
                raise UserDistillationConflict("card_head_generation_conflict")
            current_revision = int(row["local_revision"])
            if int(exact_revision) > current_revision:
                raise UserDistillationConflict("card_exact_revision_conflict")
            confirms_current = int(exact_revision) == current_revision
            if confirms_current and row["local_content_hash"] != exact_content_hash:
                raise UserDistillationConflict("card_exact_revision_conflict")
            revision_confirmation = connection.execute(
                """
                SELECT * FROM card_revision_confirmations
                WHERE local_resource_id=? AND local_revision=?
                """,
                (local_resource_id, int(exact_revision)),
            ).fetchone()
            if revision_confirmation:
                if (
                    revision_confirmation["owner_user_id"] != owner_user_id
                    or revision_confirmation["local_content_hash"]
                    != exact_content_hash
                ):
                    raise UserDistillationConflict(
                        "card_revision_confirmation_conflict"
                    )
            else:
                connection.execute(
                    """
                    INSERT INTO card_revision_confirmations(
                        local_resource_id, local_revision, local_content_hash,
                        owner_user_id, first_command_id, confirmation_state,
                        confirmed_at
                    ) VALUES(?,?,?,?,?,'owner_confirmed',?)
                    """,
                    (
                        local_resource_id,
                        int(exact_revision),
                        exact_content_hash,
                        owner_user_id,
                        command_id,
                        now_iso(),
                    ),
                )
            current_confirmation_state = str(row["confirmation_state"])
            if confirms_current:
                current_confirmation_state = "owner_confirmed"
            if (
                int(row["head_generation"]) != int(applied_head_generation)
                or current_confirmation_state != row["confirmation_state"]
            ):
                connection.execute(
                    """
                    UPDATE card_controls SET confirmation_state=?,
                        head_generation=?, control_revision=control_revision+1,
                        updated_at=? WHERE local_resource_id=?
                    """,
                    (
                        current_confirmation_state,
                        int(applied_head_generation),
                        now_iso(),
                        local_resource_id,
                    ),
                )
            result = {
                "local_resource_id": local_resource_id,
                "applied_revision": int(exact_revision),
                "applied_content_hash": exact_content_hash,
                "applied_head_generation": int(applied_head_generation),
                "lifecycle_epoch": int(expected_lifecycle_epoch),
                "revision_confirmation_state": "owner_confirmed",
                "confirmation_state": current_confirmation_state,
                "current_local_revision": current_revision,
            }
            connection.execute(
                """
                INSERT INTO owner_command_effects(
                    command_id, effect_name, command_payload_hash, result_json, created_at
                ) VALUES(?,?,?,?,?)
                """,
                (command_id, effect_name, command_payload_hash, canonical_json(result), now_iso()),
            )
            return result

    def get_card_revision_confirmation(
        self,
        local_resource_id: str,
        local_revision: int,
    ) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT * FROM card_revision_confirmations
                WHERE local_resource_id=? AND local_revision=?
                """,
                (local_resource_id, int(local_revision)),
            ).fetchone()
        return dict(row) if row else None

    def list_card_revision_confirmations(
        self,
        local_resource_id: str,
    ) -> list[dict[str, Any]]:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM card_revision_confirmations
                WHERE local_resource_id=? ORDER BY local_revision
                """,
                (local_resource_id,),
            ).fetchall()
        return [dict(row) for row in rows]

    def tombstone_card_control(
        self,
        *,
        command_id: str,
        command_payload_hash: str,
        owner_user_id: str,
        local_resource_id: str,
        exact_revision: int,
        exact_content_hash: str,
        expected_head_generation: int,
        expected_lifecycle_epoch: int,
        applied_head_generation: int,
        applied_lifecycle_epoch: int,
        card_evidence_mode: str,
    ) -> dict[str, Any]:
        if card_evidence_mode not in {"detach_only", "delete_unreferenced"}:
            raise ValueError("invalid_card_evidence_mode")
        evidence_payloads: list[dict[str, Any]] = []
        candidate_ids: list[str] = []
        knowledge_candidate_refs: list[str] = []
        with self.transaction() as connection:
            effect = connection.execute(
                "SELECT * FROM card_tombstone_effects WHERE command_id=?",
                (command_id,),
            ).fetchone()
            if effect:
                if effect["command_payload_hash"] != command_payload_hash:
                    raise UserDistillationConflict("owner_command_effect_payload_conflict")
                result = json.loads(effect["result_json"])
            else:
                row = connection.execute(
                    "SELECT * FROM card_controls WHERE local_resource_id=? AND owner_user_id=?",
                    (local_resource_id, owner_user_id),
                ).fetchone()
                if not row:
                    raise KeyError("card_control_not_found")
                if row["lifecycle_status"] != "active":
                    raise UserDistillationConflict("card_control_inactive")
                if int(row["lifecycle_epoch"]) != int(expected_lifecycle_epoch):
                    raise UserDistillationConflict("card_lifecycle_epoch_conflict")
                if int(row["head_generation"]) != int(expected_head_generation):
                    raise UserDistillationConflict("card_head_generation_conflict")
                if (
                    int(row["local_revision"]) != int(exact_revision)
                    or row["local_content_hash"] != exact_content_hash
                ):
                    raise UserDistillationConflict("card_exact_revision_conflict")
                claim_ids = [
                    item["claim_id"]
                    for item in connection.execute(
                        "SELECT claim_id FROM card_evidence_refs WHERE local_resource_id=?",
                        (local_resource_id,),
                    ).fetchall()
                ]
                self._cancel_processing_for_relations_locked(
                    connection,
                    owner_user_id=owner_user_id,
                    relation_refs={"local_resource": [local_resource_id]},
                    reason="local_card_deleted",
                )
                candidate_rows = connection.execute(
                    """
                    SELECT candidate_id FROM candidates
                    WHERE owner_user_id=? AND candidate_anchor=? AND card_type=?
                    """,
                    (owner_user_id, row["candidate_anchor"], row["resource_type"]),
                ).fetchall()
                candidate_ids = [item["candidate_id"] for item in candidate_rows]
                connection.execute(
                    "DELETE FROM card_evidence_refs WHERE local_resource_id=?",
                    (local_resource_id,),
                )
                connection.execute(
                    "DELETE FROM candidates WHERE owner_user_id=? AND candidate_anchor=? AND card_type=?",
                    (owner_user_id, row["candidate_anchor"], row["resource_type"]),
                )
                connection.execute(
                    """
                    UPDATE card_controls SET candidate_anchor='', candidate_identity=?,
                        lifecycle_status='deleted_tombstone',
                        maintenance_state='needs_refresh', lifecycle_epoch=?, head_generation=?,
                        control_revision=control_revision+1, updated_at=?
                    WHERE local_resource_id=?
                    """,
                    (
                        stable_deleted_ref("candidate", local_resource_id),
                        int(applied_lifecycle_epoch),
                        int(applied_head_generation),
                        now_iso(),
                        local_resource_id,
                    ),
                )
                discarded_claim_ids: list[str] = []
                for claim_id in claim_ids:
                    evidence_row = connection.execute(
                        "SELECT * FROM evidence WHERE claim_id=? AND owner_user_id=?",
                        (claim_id, owner_user_id),
                    ).fetchone()
                    if not evidence_row:
                        continue
                    payload = json.loads(evidence_row["payload_json"])
                    count = int(
                        connection.execute(
                            "SELECT COUNT(*) FROM card_evidence_refs WHERE claim_id=?",
                            (claim_id,),
                        ).fetchone()[0]
                    )
                    payload["live_card_ref_count"] = count
                    payload["ledger_state"] = "attached" if count else "candidate"
                    if card_evidence_mode == "delete_unreferenced" and count == 0:
                        self._cancel_processing_for_relations_locked(
                            connection,
                            owner_user_id=owner_user_id,
                            relation_refs={"evidence_claim": [claim_id]},
                            reason="unreferenced_card_evidence_deleted",
                        )
                        payload = redact_evidence_semantics(payload, claim_id, now_iso())
                        discarded_claim_ids.append(claim_id)
                    payload["updated_at"] = now_iso()
                    payload_json = canonical_json(payload)
                    connection.execute(
                        """
                        UPDATE evidence SET candidate_anchor=?, cluster_id=?, ledger_state=?,
                            source_hmac_digest=?, source_availability=?,
                            payload_json=?, payload_hash=?, ledger_revision=ledger_revision+1, updated_at=?
                        WHERE claim_id=?
                        """,
                        (
                            payload["candidate_anchor"],
                            payload["cluster_id"],
                            payload["ledger_state"],
                            payload.get("source_hmac_digest", ""),
                            payload.get("source_availability", "readable"),
                            payload_json,
                            sha256_text(payload_json) if payload.get("safe_summary") else "",
                            payload["updated_at"],
                            claim_id,
                        ),
                    )
                    evidence_payloads.append(payload)
                knowledge_candidate_refs = (
                    self._remove_knowledge_candidates_for_evidence_locked(
                        connection,
                        owner_user_id=owner_user_id,
                        claim_ids=discarded_claim_ids,
                    )
                )
                result = {
                    "local_resource_id": local_resource_id,
                    "lifecycle_status": "deleted_tombstone",
                    "lifecycle_epoch": int(applied_lifecycle_epoch),
                    "head_generation": int(applied_head_generation),
                    "detached_claim_ids": claim_ids,
                    "removed_candidate_ids": candidate_ids,
                    "removed_knowledge_candidate_refs": (
                        knowledge_candidate_refs
                    ),
                }
                connection.execute(
                    """
                    INSERT INTO card_tombstone_effects(
                        command_id, command_payload_hash, result_json, created_at
                    ) VALUES(?,?,?,?)
                    """,
                    (command_id, command_payload_hash, canonical_json(result), now_iso()),
                )
            if not evidence_payloads:
                for claim_id in result.get("detached_claim_ids", []):
                    evidence_row = connection.execute(
                        "SELECT payload_json FROM evidence WHERE claim_id=? AND owner_user_id=?",
                        (claim_id, owner_user_id),
                    ).fetchone()
                    if evidence_row:
                        evidence_payloads.append(json.loads(evidence_row["payload_json"]))
            candidate_ids = list(result.get("removed_candidate_ids", candidate_ids))
        secure_checkpoint_after_concurrent_redaction(self.db_path)
        for payload in evidence_payloads:
            path = self.evidence_path(owner_user_id, str(payload["claim_id"]))
            if payload.get("ledger_state") == "discarded":
                self.json_store.write_json(
                    path,
                    {
                        "claim_id": payload["claim_id"],
                        "owner_user_id": owner_user_id,
                        "ledger_state": "discarded",
                        "source_availability": "pruned",
                        "semantic_content_deleted": True,
                        "updated_at": payload["updated_at"],
                    },
                )
            else:
                self.json_store.write_json(path, payload)
        for candidate_id in candidate_ids:
            try:
                (self.cache_root / "candidates" / f"{candidate_id}.json").unlink()
            except FileNotFoundError:
                pass
        for candidate_ref in result.get(
            "removed_knowledge_candidate_refs", []
        ):
            try:
                (
                    self.cache_root
                    / "knowledge-candidates"
                    / f"{candidate_ref}.json"
                ).unlink()
            except FileNotFoundError:
                pass
        return result

    def find_card_control_by_candidate(
        self,
        owner_user_id: str,
        candidate_identity: str,
        resource_type: str,
    ) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM card_controls WHERE owner_user_id=? AND candidate_identity=? AND resource_type=?",
                (owner_user_id, candidate_identity, resource_type),
            ).fetchone()
        return dict(row) if row else None

    def card_control_candidates(
        self,
        owner_user_id: str,
        candidate_anchor: str,
        resource_types: list[str],
        *,
        limit: int = 8,
    ) -> list[dict[str, Any]]:
        if not resource_types:
            return []
        placeholders = ",".join("?" for _ in resource_types)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT * FROM card_controls
                WHERE owner_user_id=? AND candidate_anchor=?
                  AND resource_type IN ({placeholders}) AND lifecycle_status='active'
                ORDER BY updated_at DESC, local_resource_id LIMIT ?
                """,
                (owner_user_id, candidate_anchor, *resource_types, max(1, min(int(limit), 20))),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_card_controls(self, owner_user_id: str, include_inactive: bool = False) -> list[dict[str, Any]]:
        query = "SELECT * FROM card_controls WHERE owner_user_id=?"
        params: tuple[Any, ...] = (owner_user_id,)
        if not include_inactive:
            query += " AND lifecycle_status='active'"
        query += " ORDER BY updated_at DESC"
        with self._connection() as connection:
            return [dict(row) for row in connection.execute(query, params).fetchall()]

    def card_catalog_state(self, owner_user_id: str) -> dict[str, Any]:
        """Return the trigger-maintained constant-time card catalog epoch."""

        with self._connection() as connection:
            row = connection.execute(
                """
                SELECT generation, updated_at
                FROM card_catalog_epochs WHERE owner_user_id=?
                """,
                (owner_user_id,),
            ).fetchone()
        return {
            "owner_user_id": owner_user_id,
            "generation": int(row["generation"] or 0) if row else 0,
            "updated_at": str(row["updated_at"] or "") if row else "",
        }

    def hold_local_revision(self, control: Mapping[str, Any]) -> None:
        with self.transaction() as connection:
            connection.execute(
                """
                UPDATE card_controls SET binding_status='quality_hold',
                    control_revision=control_revision+1, updated_at=?
                WHERE owner_user_id=? AND local_resource_id=? AND local_revision=?
                  AND local_content_hash=? AND control_revision=?
                  AND binding_status='local_only' AND lifecycle_status='active'
                """,
                (now_iso(), control["owner_user_id"], control["local_resource_id"],
                 control["local_revision"], control["local_content_hash"], control["control_revision"]),
            )

    def list_active_card_controls_by_binding(
        self,
        owner_user_id: str,
        binding_status: str,
        *,
        limit: int,
    ) -> list[dict[str, Any]]:
        if binding_status not in CARD_BINDING_STATUSES:
            raise ValueError("invalid_binding_status")
        page_limit = max(1, min(int(limit), 100))
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT * FROM card_controls
                WHERE owner_user_id=? AND lifecycle_status='active'
                  AND binding_status=?
                ORDER BY updated_at ASC, local_resource_id ASC
                LIMIT ?
                """,
                (owner_user_id, binding_status, page_limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def affected_card_controls(self, owner_user_id: str, claim_ids: list[str]) -> list[dict[str, Any]]:
        if not claim_ids:
            return []
        placeholders = ",".join("?" for _ in claim_ids)
        with self._connection() as connection:
            rows = connection.execute(
                f"""
                SELECT DISTINCT control.* FROM card_controls control
                JOIN card_evidence_refs relation ON relation.local_resource_id=control.local_resource_id
                WHERE control.owner_user_id=? AND relation.claim_id IN ({placeholders})
                ORDER BY control.local_resource_id
                """,
                (owner_user_id, *claim_ids),
            ).fetchall()
        return [dict(row) for row in rows]

    def preflight_delete_evidence_claims(
        self,
        *,
        owner_user_id: str,
        claim_ids: list[str],
        expected_ledger_revisions: list[int],
        expected_card_controls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """Validate the complete local delete CAS set without mutating the ledger."""

        with self._connection() as connection:
            affected, _ = self._preflight_delete_evidence_claims(
                connection,
                owner_user_id=owner_user_id,
                claim_ids=claim_ids,
                expected_ledger_revisions=expected_ledger_revisions,
                expected_card_controls=expected_card_controls,
            )
        return {
            "evidence_claim_ids": sorted(set(claim_ids)),
            "affected_local_resource_ids": [
                str(item["local_resource_id"]) for item in affected
            ],
        }

    @staticmethod
    def _preflight_delete_evidence_claims(
        connection: sqlite3.Connection,
        *,
        owner_user_id: str,
        claim_ids: list[str],
        expected_ledger_revisions: list[int],
        expected_card_controls: list[dict[str, Any]],
    ) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
        if len(claim_ids) != len(expected_ledger_revisions):
            raise ValueError("evidence_revision_contract_invalid")
        if (
            not claim_ids
            or any(not item for item in claim_ids)
            or len(set(claim_ids)) != len(claim_ids)
            or any(int(item) <= 0 for item in expected_ledger_revisions)
        ):
            raise ValueError("evidence_ledger_controls_invalid")
        expected_controls: dict[str, dict[str, Any]] = {}
        for item in expected_card_controls:
            local_id = str(item.get("local_resource_id", ""))
            if not local_id or local_id in expected_controls:
                raise ValueError("delete_evidence_local_control_identity_invalid")
            expected_controls[local_id] = {
                "exact_local_revision": int(
                    item.get("exact_local_revision", 0) or 0
                ),
                "exact_local_content_hash": str(
                    item.get("exact_local_content_hash", "")
                ),
                "expected_local_control_revision": int(
                    item.get("expected_local_control_revision", 0) or 0
                ),
                "expected_local_head_generation": int(
                    item.get("expected_local_head_generation", 0) or 0
                ),
                "expected_local_lifecycle_epoch": int(
                    item.get("expected_local_lifecycle_epoch", 0) or 0
                ),
                "canonical_control": item.get("canonical_control"),
            }
        placeholders = ",".join("?" for _ in claim_ids)
        affected = [
            dict(row)
            for row in connection.execute(
                f"""
                SELECT DISTINCT control.* FROM card_controls control
                JOIN card_evidence_refs relation
                  ON relation.local_resource_id=control.local_resource_id
                WHERE control.owner_user_id=? AND relation.claim_id IN ({placeholders})
                ORDER BY control.local_resource_id
                """,
                (owner_user_id, *claim_ids),
            ).fetchall()
        ]
        if {str(item["local_resource_id"]) for item in affected} != set(
            expected_controls
        ):
            raise UserDistillationConflict("affected_card_control_set_conflict")
        for claim_id, expected_revision in zip(
            claim_ids,
            expected_ledger_revisions,
            strict=True,
        ):
            row = connection.execute(
                "SELECT * FROM evidence WHERE claim_id=? AND owner_user_id=?",
                (claim_id, owner_user_id),
            ).fetchone()
            if not row:
                raise KeyError("evidence_claim_not_found")
            if int(row["ledger_revision"]) != int(expected_revision):
                raise UserDistillationConflict("evidence_ledger_revision_conflict")
            if str(row["ledger_state"]) == "discarded":
                raise UserDistillationConflict("evidence_claim_already_discarded")
        for control in affected:
            local_id = str(control["local_resource_id"])
            expected = expected_controls[local_id]
            if (
                int(control["control_revision"])
                != expected["expected_local_control_revision"]
            ):
                raise UserDistillationConflict("card_control_revision_conflict")
            if (
                int(control["local_revision"])
                != expected["exact_local_revision"]
                or str(control["local_content_hash"])
                != expected["exact_local_content_hash"]
            ):
                raise UserDistillationConflict("card_exact_local_revision_conflict")
            if (
                int(control["head_generation"])
                != expected["expected_local_head_generation"]
            ):
                raise UserDistillationConflict("card_local_head_generation_conflict")
            if (
                int(control["lifecycle_epoch"])
                != expected["expected_local_lifecycle_epoch"]
            ):
                raise UserDistillationConflict("card_local_lifecycle_epoch_conflict")
            if str(control["lifecycle_status"]) != "active":
                raise UserDistillationConflict("card_control_inactive")
            canonical_control = expected["canonical_control"]
            canonical_id = str(control["canonical_resource_id"])
            supplied_canonical_id = (
                str(canonical_control.get("canonical_resource_id", ""))
                if isinstance(canonical_control, dict)
                else ""
            )
            if canonical_id != supplied_canonical_id:
                raise UserDistillationConflict(
                    "delete_evidence_canonical_binding_conflict"
                )
        return affected, expected_controls

    def delete_evidence_claims(
        self,
        *,
        command_id: str,
        command_payload_hash: str,
        owner_user_id: str,
        claim_ids: list[str],
        expected_ledger_revisions: list[int],
        expected_card_controls: list[dict[str, Any]],
    ) -> dict[str, Any]:
        effect_name = "delete_evidence"
        updated_at = now_iso()
        affected: list[dict[str, Any]] = []
        candidate_ids: list[str] = []
        knowledge_candidate_refs: list[str] = []
        with self.transaction() as connection:
            effect = connection.execute(
                "SELECT * FROM owner_command_effects WHERE command_id=? AND effect_name=?",
                (command_id, effect_name),
            ).fetchone()
            if effect:
                if effect["command_payload_hash"] != command_payload_hash:
                    raise UserDistillationConflict("owner_command_effect_payload_conflict")
                result = json.loads(effect["result_json"])
            else:
                affected, expected_controls = self._preflight_delete_evidence_claims(
                    connection,
                    owner_user_id=owner_user_id,
                    claim_ids=claim_ids,
                    expected_ledger_revisions=expected_ledger_revisions,
                    expected_card_controls=expected_card_controls,
                )
                self._cancel_processing_for_relations_locked(
                    connection,
                    owner_user_id=owner_user_id,
                    relation_refs={"evidence_claim": claim_ids},
                    reason="owner_evidence_deleted",
                )
                placeholders = ",".join("?" for _ in claim_ids)
                candidate_ids = [
                    str(row["candidate_id"])
                    for row in connection.execute(
                        f"""
                        SELECT DISTINCT candidate.candidate_id
                        FROM candidates candidate
                        JOIN candidate_evidence_refs relation
                          ON relation.candidate_id=candidate.candidate_id
                        WHERE candidate.owner_user_id=?
                          AND relation.claim_id IN ({placeholders})
                        ORDER BY candidate.candidate_id
                        """,
                        (owner_user_id, *claim_ids),
                    ).fetchall()
                ]
                connection.executemany(
                    "DELETE FROM candidates WHERE candidate_id=?",
                    [(candidate_id,) for candidate_id in candidate_ids],
                )
                knowledge_candidate_refs = (
                    self._remove_knowledge_candidates_for_evidence_locked(
                        connection,
                        owner_user_id=owner_user_id,
                        claim_ids=claim_ids,
                    )
                )
                for claim_id in claim_ids:
                    row = connection.execute(
                        "SELECT * FROM evidence WHERE claim_id=? AND owner_user_id=?",
                        (claim_id, owner_user_id),
                    ).fetchone()
                    if not row:
                        raise KeyError("evidence_claim_not_found")
                    payload = json.loads(row["payload_json"])
                    payload = redact_evidence_semantics(payload, claim_id, updated_at)
                    payload_json = canonical_json(payload)
                    connection.execute(
                        """
                        UPDATE evidence SET candidate_anchor=?, cluster_id=?, ledger_state='discarded',
                            source_hmac_digest='', source_availability='pruned', payload_json=?, payload_hash='',
                            ledger_revision=ledger_revision+1, updated_at=? WHERE claim_id=?
                        """,
                        (payload["candidate_anchor"], payload["cluster_id"], payload_json, updated_at, claim_id),
                    )
                connection.execute(
                    f"DELETE FROM card_evidence_refs WHERE claim_id IN ({placeholders})",
                    tuple(claim_ids),
                )
                resulting_states: dict[str, str] = {}
                for control in affected:
                    local_id = str(control["local_resource_id"])
                    remaining = [
                        evidence_from_dict(json.loads(row["payload_json"]))
                        for row in connection.execute(
                            """
                            SELECT evidence.payload_json FROM evidence
                            JOIN card_evidence_refs relation
                              ON relation.claim_id=evidence.claim_id
                            WHERE relation.local_resource_id=?
                              AND evidence.ledger_state!='discarded'
                            ORDER BY evidence.created_at, evidence.claim_id
                            """,
                            (local_id,),
                        ).fetchall()
                    ]
                    maintenance_state = (
                        "clean"
                        if evidence_threshold(str(control["resource_type"]), remaining)
                        else "needs_refresh"
                    )
                    resulting_states[local_id] = maintenance_state
                    connection.execute(
                        """
                        UPDATE card_controls SET maintenance_state=?,
                            control_revision=control_revision+1,
                            head_generation=head_generation+?,
                            updated_at=? WHERE local_resource_id=?
                        """,
                        (
                            maintenance_state,
                            1 if maintenance_state == "needs_refresh" else 0,
                            updated_at,
                            local_id,
                        ),
                    )
                result = {
                    "deleted_claim_ids": sorted(set(claim_ids)),
                    "affected_local_resource_ids": [item["local_resource_id"] for item in affected],
                    "card_maintenance_states": resulting_states,
                    "maintenance_state": (
                        "needs_refresh"
                        if "needs_refresh" in set(resulting_states.values())
                        else "clean"
                    ),
                    "requires_attestation_republish": True,
                    "removed_candidate_ids": candidate_ids,
                    "removed_knowledge_candidate_refs": (
                        knowledge_candidate_refs
                    ),
                }
                connection.execute(
                    """
                    INSERT INTO owner_command_effects(
                        command_id, effect_name, command_payload_hash, result_json, created_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (command_id, effect_name, command_payload_hash, canonical_json(result), now_iso()),
                )
        secure_checkpoint_after_concurrent_redaction(self.db_path)
        for claim_id in result["deleted_claim_ids"]:
            path = self.evidence_path(owner_user_id, claim_id)
            self.json_store.write_json(
                path,
                {
                    "claim_id": claim_id,
                    "owner_user_id": owner_user_id,
                    "ledger_state": "discarded",
                    "source_availability": "pruned",
                    "semantic_content_deleted": True,
                    "updated_at": updated_at,
                },
            )
        for candidate_id in result.get("removed_candidate_ids", []):
            try:
                (self.cache_root / "candidates" / f"{candidate_id}.json").unlink()
            except FileNotFoundError:
                pass
        for candidate_ref in result.get(
            "removed_knowledge_candidate_refs", []
        ):
            try:
                (
                    self.cache_root
                    / "knowledge-candidates"
                    / f"{candidate_ref}.json"
                ).unlink()
            except FileNotFoundError:
                pass
        return result

    def record_llm_effect(
        self,
        *,
        operation_key: str,
        owner_user_id: str,
        operation: str,
        reservation_id: str,
        input_tokens: int,
        output_tokens: int,
        result: Mapping[str, Any],
        processing_unit_ids: list[str],
    ) -> dict[str, Any]:
        if not all(
            (operation_key, owner_user_id, operation, reservation_id)
        ):
            raise ValueError("user_llm_effect_identity_incomplete")
        normalized_processing_ids = sorted(
            {str(item) for item in processing_unit_ids if str(item)}
        )
        if (
            not normalized_processing_ids
            or len(normalized_processing_ids) != len(processing_unit_ids)
        ):
            raise ValueError("user_llm_effect_processing_units_invalid")
        payload_json = canonical_json(dict(result))
        payload_hash = sha256_text(payload_json)
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM llm_effects WHERE operation_key=?",
                (operation_key,),
            ).fetchone()
            if existing:
                if (
                    existing["owner_user_id"] != owner_user_id
                    or existing["operation"] != operation
                    or existing["reservation_id"] != reservation_id
                    or int(existing["input_tokens"]) != int(input_tokens)
                    or int(existing["output_tokens"]) != int(output_tokens)
                    or existing["result_hash"] != payload_hash
                ):
                    raise UserDistillationConflict(
                        "user_llm_effect_payload_conflict"
                    )
                bound_processing_ids = {
                    str(row["processing_unit_id"])
                    for row in connection.execute(
                        """
                        SELECT processing_unit_id FROM processing_llm_effects
                        WHERE operation_key=?
                        """,
                        (operation_key,),
                    ).fetchall()
                }
                if bound_processing_ids != set(normalized_processing_ids):
                    raise UserDistillationConflict(
                        "user_llm_effect_processing_relation_conflict"
                    )
                return llm_effect_from_row(existing)
            for processing_unit_id in normalized_processing_ids:
                self._require_processing_unit_active_locked(
                    connection,
                    processing_unit_id,
                    owner_user_id=owner_user_id,
                )
            created_at = now_iso()
            connection.execute(
                """
                INSERT INTO llm_effects(
                    operation_key, owner_user_id, operation, reservation_id,
                    input_tokens, output_tokens, result_json, result_hash,
                    payload_state, compacted_at, created_at
                ) VALUES(?,?,?,?,?,?,?,?,?,'',?)
                """,
                (
                    operation_key,
                    owner_user_id,
                    operation,
                    reservation_id,
                    max(1, int(input_tokens)),
                    max(1, int(output_tokens)),
                    payload_json,
                    payload_hash,
                    "replayable",
                    created_at,
                ),
            )
            connection.executemany(
                """
                INSERT INTO processing_llm_effects(
                    processing_unit_id, operation_key, created_at
                ) VALUES(?,?,?)
                """,
                [
                    (processing_unit_id, operation_key, created_at)
                    for processing_unit_id in normalized_processing_ids
                ],
            )
        return self.get_llm_effect(operation_key) or {}

    def compact_llm_effect(
        self,
        operation_key: str,
        *,
        owner_user_id: str,
        expected_result_hash: str,
    ) -> dict[str, Any]:
        """Keep the immutable LLM/budget receipt while deleting model output."""

        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM llm_effects WHERE operation_key=?",
                (operation_key,),
            ).fetchone()
            if row is None:
                raise KeyError("user_llm_effect_not_found")
            if row["owner_user_id"] != owner_user_id:
                raise PermissionError("user_llm_effect_owner_mismatch")
            if row["result_hash"] != expected_result_hash:
                raise UserDistillationConflict("user_llm_effect_result_hash_conflict")
            if row["payload_state"] == "replayable":
                connection.execute(
                    """
                    UPDATE llm_effects SET result_json='{}', payload_state='compacted',
                        compacted_at=? WHERE operation_key=? AND payload_state='replayable'
                    """,
                    (now_iso(), operation_key),
                )
            elif row["payload_state"] != "compacted":
                raise UserDistillationConflict("user_llm_effect_payload_state_invalid")
        secure_checkpoint_after_concurrent_redaction(self.db_path)
        return self.get_llm_effect(operation_key) or {}

    def prune_replay_payloads(
        self,
        *,
        now: datetime | None = None,
    ) -> dict[str, Any]:
        """Bound crash-replay copies independently of route execution frequency."""

        current = now or datetime.now(timezone.utc)
        cutoff = (current - timedelta(days=REPLAY_PAYLOAD_RETENTION_DAYS)).isoformat(
            timespec="seconds"
        )
        cancelled_at = current.isoformat(timespec="seconds")
        with self.transaction() as connection:
            journals = connection.execute(
                """
                SELECT processing_unit_id FROM processing_journal
                WHERE stage NOT IN ('completed','cancelled') AND updated_at<?
                """,
                (cutoff,),
            ).fetchall()
            for row in journals:
                connection.execute(
                    """
                    UPDATE processing_journal SET stage='cancelled',
                        stage_revision=stage_revision+1, payload_json=?, updated_at=?
                    WHERE processing_unit_id=? AND stage NOT IN ('completed','cancelled')
                    """,
                    (
                        canonical_json(
                            {
                                "reason": "replay_retention_expired",
                                "cancelled_at": cancelled_at,
                                "semantic_replay_payload_compacted": True,
                            }
                        ),
                        cancelled_at,
                        row["processing_unit_id"],
                    ),
                )
            effects = connection.execute(
                """
                UPDATE llm_effects SET result_json='{}', payload_state='compacted',
                    compacted_at=?
                WHERE payload_state='replayable' AND created_at<?
                """,
                (cancelled_at, cutoff),
            ).rowcount
        if journals or effects:
            secure_checkpoint_after_concurrent_redaction(self.db_path)
        return {
            "status": "ok",
            "cancelled_processing_units": len(journals),
            "compacted_llm_effects": int(effects),
            "retention_days": REPLAY_PAYLOAD_RETENTION_DAYS,
        }

    def get_llm_effect(self, operation_key: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM llm_effects WHERE operation_key=?",
                (operation_key,),
            ).fetchone()
        return llm_effect_from_row(row) if row else None

    def list_llm_effects_for_processing_unit(
        self,
        processing_unit_id: str,
        *,
        owner_user_id: str,
        operation: str,
        payload_state: str = "replayable",
    ) -> list[dict[str, Any]]:
        """Return exact durable LLM effects bound to one processing unit.

        Admission packing may finish one projection across several bounded
        calls.  This relation is the durable cursor: a retry reconstructs the
        already-decided anchors from effects instead of recalling the model.
        """

        if not processing_unit_id or not owner_user_id or not operation:
            raise ValueError("user_llm_effect_query_identity_incomplete")
        if payload_state not in {"replayable", "compacted", "all"}:
            raise ValueError("user_llm_effect_query_payload_state_invalid")
        with self._connection() as connection:
            processing = connection.execute(
                "SELECT owner_user_id FROM processing_journal "
                "WHERE processing_unit_id=?",
                (processing_unit_id,),
            ).fetchone()
            if processing is None:
                raise KeyError("user_processing_unit_not_found")
            if str(processing["owner_user_id"]) != owner_user_id:
                raise PermissionError("user_processing_unit_owner_mismatch")
            state_clause = "" if payload_state == "all" else "AND effect.payload_state=?"
            parameters: tuple[Any, ...] = (
                (processing_unit_id, owner_user_id, operation)
                if payload_state == "all"
                else (
                    processing_unit_id,
                    owner_user_id,
                    operation,
                    payload_state,
                )
            )
            rows = connection.execute(
                f"""
                SELECT effect.*
                FROM llm_effects effect
                JOIN processing_llm_effects relation
                  ON relation.operation_key=effect.operation_key
                WHERE relation.processing_unit_id=?
                  AND effect.owner_user_id=?
                  AND effect.operation=?
                  {state_clause}
                ORDER BY effect.created_at, effect.operation_key
                """,
                parameters,
            ).fetchall()
        return [llm_effect_from_row(row) for row in rows]

    def list_llm_effect_processing_units(
        self,
        operation_key: str,
        *,
        owner_user_id: str,
    ) -> list[dict[str, Any]]:
        """List the projections that must be durable before effect compaction."""

        if not operation_key or not owner_user_id:
            raise ValueError("user_llm_effect_relation_identity_incomplete")
        with self._connection() as connection:
            effect = connection.execute(
                "SELECT owner_user_id FROM llm_effects WHERE operation_key=?",
                (operation_key,),
            ).fetchone()
            if effect is None:
                raise KeyError("user_llm_effect_not_found")
            if str(effect["owner_user_id"]) != owner_user_id:
                raise PermissionError("user_llm_effect_owner_mismatch")
            rows = connection.execute(
                """
                SELECT journal.processing_unit_id, journal.projection_digest,
                       journal.stage
                FROM processing_llm_effects relation
                JOIN processing_journal journal
                  ON journal.processing_unit_id=relation.processing_unit_id
                WHERE relation.operation_key=?
                ORDER BY journal.processing_unit_id
                """,
                (operation_key,),
            ).fetchall()
        return [dict(row) for row in rows]

    def reserve_budget(
        self,
        owner_user_id: str,
        operation: str,
        reservation_id: str,
        cycle_id: str,
        estimated_input_tokens: int,
        estimated_output_tokens: int,
        *,
        max_calls_per_day: int,
        max_input_tokens_per_day: int,
        max_output_tokens_per_day: int,
        max_calls_per_cycle: int,
        max_input_tokens_per_cycle: int,
        max_output_tokens_per_cycle: int,
        budget_enabled: bool | None = None,
    ) -> dict[str, Any]:
        if not cycle_id:
            raise ValueError("user_distillation_cycle_id_required")
        day = datetime.now(timezone.utc).date().isoformat()
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM budget_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if existing:
                if (
                    existing["owner_user_id"] != owner_user_id
                    or existing["operation"] != operation
                    or existing["cycle_id"] != cycle_id
                    or int(existing["reserved_input_tokens"])
                    != max(0, int(estimated_input_tokens))
                    or int(existing["reserved_output_tokens"])
                    != max(0, int(estimated_output_tokens))
                ):
                    raise UserDistillationConflict(
                        "budget_reservation_payload_conflict"
                    )
                return dict(existing)
            aggregate = connection.execute(
                """
                SELECT COUNT(*) calls,
                       COALESCE(SUM(
                           CASE WHEN state='settled' THEN actual_input_tokens
                                ELSE reserved_input_tokens END
                       ),0) input_tokens,
                       COALESCE(SUM(
                           CASE WHEN state='settled' THEN actual_output_tokens
                                ELSE reserved_output_tokens END
                       ),0) output_tokens
                FROM budget_reservations
                WHERE owner_user_id=? AND budget_day=?
                  AND state IN ('reserved','inflight','settled','unknown')
                """,
                (owner_user_id, day),
            ).fetchone()
            cycle_usage = connection.execute(
                """
                SELECT COALESCE(SUM(CASE WHEN operation=? THEN 1 ELSE 0 END),0)
                           operation_calls,
                       COALESCE(SUM(
                           CASE WHEN state='settled' THEN actual_input_tokens
                                ELSE reserved_input_tokens END
                       ),0) input_tokens,
                       COALESCE(SUM(
                           CASE WHEN state='settled' THEN actual_output_tokens
                                ELSE reserved_output_tokens END
                       ),0) output_tokens
                FROM budget_reservations
                WHERE owner_user_id=? AND cycle_id=?
                  AND state IN ('reserved','inflight','settled','unknown')
                """,
                (operation, owner_user_id, cycle_id),
            ).fetchone()
            limits_enabled = (
                bool(budget_enabled)
                if budget_enabled is not None
                else bool(
                    llm_budget_config(load_runtime_config(self.paths))["enabled"]
                )
            )
            if limits_enabled and (
                int(aggregate["calls"]) + 1 > max_calls_per_day
                or int(aggregate["input_tokens"]) + estimated_input_tokens > max_input_tokens_per_day
                or int(aggregate["output_tokens"]) + estimated_output_tokens > max_output_tokens_per_day
            ):
                raise UserDistillationBudgetExceeded("user_distillation_daily_budget_exhausted")
            if limits_enabled and (
                int(cycle_usage["operation_calls"]) + 1
                > max(1, int(max_calls_per_cycle))
                or int(cycle_usage["input_tokens"]) + estimated_input_tokens
                > max(1, int(max_input_tokens_per_cycle))
                or int(cycle_usage["output_tokens"]) + estimated_output_tokens
                > max(1, int(max_output_tokens_per_cycle))
            ):
                raise UserDistillationBudgetExceeded(
                    "user_distillation_cycle_budget_exhausted"
                )
            created_at = now_iso()
            connection.execute(
                """
                INSERT INTO budget_reservations(
                    reservation_id, owner_user_id, operation, cycle_id, budget_day,
                    reserved_input_tokens, reserved_output_tokens, actual_input_tokens,
                    actual_output_tokens, state, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,0,0,'reserved',?,?)
                """,
                (
                    reservation_id,
                    owner_user_id,
                    operation,
                    cycle_id,
                    day,
                    max(0, int(estimated_input_tokens)),
                    max(0, int(estimated_output_tokens)),
                    created_at,
                    created_at,
                ),
            )
        return {
            "reservation_id": reservation_id,
            "owner_user_id": owner_user_id,
            "operation": operation,
            "state": "reserved",
        }

    def mark_budget_inflight(self, reservation_id: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM budget_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if not row:
                raise KeyError("budget_reservation_not_found")
            if row["state"] == "inflight":
                return
            if row["state"] != "reserved":
                raise UserDistillationConflict(
                    "budget_reservation_already_closed"
                )
            connection.execute(
                "UPDATE budget_reservations SET state='inflight', updated_at=? WHERE reservation_id=?",
                (now_iso(), reservation_id),
            )

    def settle_budget(
        self,
        reservation_id: str,
        actual_input_tokens: int,
        actual_output_tokens: int,
        state: str = "settled",
    ) -> None:
        if state not in {"settled", "cancelled", "unknown"}:
            raise ValueError("invalid_budget_settlement_state")
        actual_input = 0 if state == "cancelled" else max(0, int(actual_input_tokens))
        actual_output = 0 if state == "cancelled" else max(0, int(actual_output_tokens))
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM budget_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if not row:
                raise KeyError("budget_reservation_not_found")
            if (
                actual_input > int(row["reserved_input_tokens"])
                or actual_output > int(row["reserved_output_tokens"])
            ):
                raise UserDistillationConflict(
                    "budget_settlement_exceeds_reservation"
                )
            if row["state"] not in {"reserved", "inflight"}:
                if (
                    row["state"] == state
                    and int(row["actual_input_tokens"]) == actual_input
                    and int(row["actual_output_tokens"]) == actual_output
                ):
                    return
                raise UserDistillationConflict("budget_reservation_already_closed")
            connection.execute(
                "UPDATE budget_reservations SET actual_input_tokens=?, actual_output_tokens=?, state=?, updated_at=? WHERE reservation_id=?",
                (actual_input, actual_output, state, now_iso(), reservation_id),
            )

    def get_budget_reservation(self, reservation_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM budget_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
        return dict(row) if row else None

    def reserve_explicit_owner_call(
        self,
        *,
        owner_user_id: str,
        command_id: str,
        operation: str,
        reservation_id: str,
        estimated_input_tokens: int,
        estimated_output_tokens: int,
        max_calls_per_day: int,
        max_input_tokens_per_day: int,
        max_output_tokens_per_day: int,
        budget_enabled: bool | None = None,
    ) -> dict[str, Any]:
        """Reserve one call from the owner-only drafting lane.

        This table is intentionally independent from automatic history/admission
        budgets, so background work can never consume the owner's explicit
        drafting allowance.
        """

        if not owner_user_id or not command_id or not operation or not reservation_id:
            raise ValueError("explicit_owner_call_identity_incomplete")
        reserved_input = max(1, int(estimated_input_tokens))
        reserved_output = max(1, int(estimated_output_tokens))
        call_limit = max(1, int(max_calls_per_day))
        input_limit = max(1, int(max_input_tokens_per_day))
        output_limit = max(1, int(max_output_tokens_per_day))
        day = datetime.now(timezone.utc).date().isoformat()
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM explicit_owner_call_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if existing:
                if (
                    existing["owner_user_id"] != owner_user_id
                    or existing["command_id"] != command_id
                    or existing["operation"] != operation
                    or int(existing["reserved_input_tokens"])
                    != reserved_input
                    or int(existing["reserved_output_tokens"])
                    != reserved_output
                ):
                    raise UserDistillationConflict("explicit_owner_call_reservation_conflict")
                return dict(existing)
            usage = connection.execute(
                """
                SELECT COUNT(*) calls,
                       COALESCE(SUM(
                           CASE WHEN state IN ('succeeded','failed')
                                THEN actual_input_tokens
                                ELSE reserved_input_tokens END
                       ),0) input_tokens,
                       COALESCE(SUM(
                           CASE WHEN state IN ('succeeded','failed')
                                THEN actual_output_tokens
                                ELSE reserved_output_tokens END
                       ),0) output_tokens
                FROM explicit_owner_call_reservations
                WHERE owner_user_id=? AND budget_day=?
                  AND state IN ('reserved','inflight','succeeded','failed','unknown')
                """,
                (owner_user_id, day),
            ).fetchone()
            limits_enabled = (
                bool(budget_enabled)
                if budget_enabled is not None
                else bool(
                    llm_budget_config(load_runtime_config(self.paths))["enabled"]
                )
            )
            if limits_enabled and (
                int(usage["calls"]) + 1 > call_limit
                or int(usage["input_tokens"]) + reserved_input > input_limit
                or int(usage["output_tokens"]) + reserved_output > output_limit
            ):
                raise UserDistillationBudgetExceeded(
                    "explicit_owner_draft_daily_budget_exhausted"
                )
            created_at = now_iso()
            connection.execute(
                """
                INSERT INTO explicit_owner_call_reservations(
                    reservation_id, owner_user_id, command_id, operation,
                    budget_day, reserved_input_tokens, reserved_output_tokens,
                    actual_input_tokens, actual_output_tokens, state,
                    failure_reason, created_at, updated_at
                ) VALUES(?,?,?,?,?,?,?,0,0,'reserved','',?,?)
                """,
                (
                    reservation_id,
                    owner_user_id,
                    command_id,
                    operation,
                    day,
                    reserved_input,
                    reserved_output,
                    created_at,
                    created_at,
                ),
            )
            return dict(
                connection.execute(
                    "SELECT * FROM explicit_owner_call_reservations WHERE reservation_id=?",
                    (reservation_id,),
                ).fetchone()
            )

    def mark_explicit_owner_call_inflight(self, reservation_id: str) -> None:
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT state FROM explicit_owner_call_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if not row:
                raise KeyError("explicit_owner_call_reservation_not_found")
            if row["state"] == "inflight":
                return
            if row["state"] != "reserved":
                raise UserDistillationConflict(
                    "explicit_owner_call_already_settled"
                )
            connection.execute(
                """
                UPDATE explicit_owner_call_reservations
                SET state='inflight', updated_at=? WHERE reservation_id=?
                """,
                (now_iso(), reservation_id),
            )

    def settle_explicit_owner_call(
        self,
        reservation_id: str,
        state: str,
        actual_input_tokens: int,
        actual_output_tokens: int,
        failure_reason: str = "",
    ) -> None:
        if state not in {"succeeded", "failed", "unknown", "cancelled"}:
            raise ValueError("explicit_owner_call_settlement_state_invalid")
        actual_input = (
            0 if state == "cancelled" else max(0, int(actual_input_tokens))
        )
        actual_output = (
            0 if state == "cancelled" else max(0, int(actual_output_tokens))
        )
        normalized_reason = failure_reason[:300]
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM explicit_owner_call_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
            if not row:
                raise KeyError("explicit_owner_call_reservation_not_found")
            if (
                actual_input > int(row["reserved_input_tokens"])
                or actual_output > int(row["reserved_output_tokens"])
            ):
                raise UserDistillationConflict(
                    "explicit_owner_call_settlement_exceeds_reservation"
                )
            if row["state"] not in {"reserved", "inflight"}:
                if (
                    row["state"] == state
                    and int(row["actual_input_tokens"]) == actual_input
                    and int(row["actual_output_tokens"]) == actual_output
                    and str(row["failure_reason"]) == normalized_reason
                ):
                    return
                raise UserDistillationConflict("explicit_owner_call_already_settled")
            connection.execute(
                """
                UPDATE explicit_owner_call_reservations
                SET state=?, actual_input_tokens=?, actual_output_tokens=?,
                    failure_reason=?, updated_at=? WHERE reservation_id=?
                """,
                (
                    state,
                    actual_input,
                    actual_output,
                    normalized_reason,
                    now_iso(),
                    reservation_id,
                ),
            )

    def get_explicit_owner_call(self, reservation_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute(
                "SELECT * FROM explicit_owner_call_reservations WHERE reservation_id=?",
                (reservation_id,),
            ).fetchone()
        return dict(row) if row else None

    def list_explicit_owner_calls(self, command_id: str = "") -> list[dict[str, Any]]:
        with self._connection() as connection:
            if command_id:
                rows = connection.execute(
                    """
                    SELECT * FROM explicit_owner_call_reservations
                    WHERE command_id=? ORDER BY created_at, reservation_id
                    """,
                    (command_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    """
                    SELECT * FROM explicit_owner_call_reservations
                    ORDER BY created_at, reservation_id
                    """
                ).fetchall()
        return [dict(row) for row in rows]

    def submit_owner_command(self, command: OwnerKnowledgeCommand) -> dict[str, Any]:
        command.validate()
        body = to_plain(command)
        calculated = sha256_text(canonical_json({key: value for key, value in body.items() if key != "command_payload_hash"}))
        if command.command_payload_hash != calculated:
            raise ValueError("command_payload_hash_mismatch")
        existing_result: dict[str, Any] | None = None
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT * FROM owner_commands WHERE command_id=?",
                (command.command_id,),
            ).fetchone()
            if row:
                if row["payload_hash"] != command.command_payload_hash:
                    raise UserDistillationConflict("owner_command_id_conflict")
                if row["terminal_receipt_json"]:
                    existing_result = {**json.loads(row["terminal_receipt_json"]), "idempotent": True}
                else:
                    existing_result = {
                        "command_id": command.command_id,
                        "command_payload_hash": command.command_payload_hash,
                        "phase": row["phase"],
                        "status_cursor": int(row["status_cursor"]),
                        "reason": row["reason"],
                        "updated_at": row["updated_at"],
                        "idempotent": True,
                    }
            else:
                connection.execute(
                    """
                    INSERT INTO owner_commands(command_id, payload_hash, operation, owner_user_id, phase, status_cursor, payload_json, created_at, updated_at)
                    VALUES(?,?,?,?, 'submitted', 1, ?, ?, ?)
                    """,
                    (
                        command.command_id,
                        command.command_payload_hash,
                        command.operation,
                        command.owner_user_id,
                        canonical_json(body),
                        command.created_at,
                        command.created_at,
                    ),
                )
        if existing_result and existing_result.get("outcome"):
            terminal_receipt = {key: value for key, value in existing_result.items() if key != "idempotent"}
            self.json_store.write_json(self.receipt_root / f"{command.command_id}.json", terminal_receipt)
            try:
                (self.command_status_root / f"{command.command_id}.json").unlink()
            except FileNotFoundError:
                pass
            for terminal_path in self.command_outbox.glob(f"{command.command_id}-*.json"):
                try:
                    terminal_path.unlink()
                except FileNotFoundError:
                    pass
            return existing_result
        path = self.command_outbox / f"{command.command_id}-{digest_suffix(command.command_payload_hash)}.json"
        self.json_store.write_json(path, body)
        if existing_result:
            self.json_store.write_json(self.command_status_root / f"{command.command_id}.json", existing_result)
            return existing_result
        status = {
            "command_id": command.command_id,
            "command_payload_hash": command.command_payload_hash,
            "phase": "submitted",
            "status_cursor": 1,
            "updated_at": now_iso(),
        }
        self.json_store.write_json(self.command_status_root / f"{command.command_id}.json", status)
        return status

    def set_command_status(
        self,
        command_id: str,
        expected_status_cursor: int,
        phase: str,
        reason: str = "",
    ) -> dict[str, Any]:
        if phase not in {"submitted", "queued", "pending_draft", "deleting", "retryable"}:
            raise ValueError("invalid_owner_command_phase")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT status_cursor, terminal_receipt_json FROM owner_commands WHERE command_id=?",
                (command_id,),
            ).fetchone()
            if not row:
                raise KeyError("owner_command_not_found")
            if int(row["status_cursor"]) != int(expected_status_cursor):
                raise UserDistillationConflict("owner_command_status_cursor_conflict")
            if row["terminal_receipt_json"]:
                raise UserDistillationConflict("owner_command_already_terminal")
            cursor = int(row["status_cursor"]) + 1
            updated_at = now_iso()
            connection.execute(
                "UPDATE owner_commands SET phase=?, status_cursor=?, reason=?, updated_at=? WHERE command_id=?",
                (phase, cursor, reason, updated_at, command_id),
            )
        status = {"command_id": command_id, "phase": phase, "status_cursor": cursor, "reason": reason, "updated_at": updated_at}
        self.json_store.write_json(self.command_status_root / f"{command_id}.json", status)
        return status

    def complete_owner_command(self, command_id: str, receipt: dict[str, Any]) -> dict[str, Any]:
        outcome = str(receipt.get("outcome", ""))
        if outcome not in {"completed", "review_required", "rejected"}:
            raise ValueError("invalid_owner_command_outcome")
        with self.transaction() as connection:
            row = connection.execute(
                "SELECT payload_hash, terminal_receipt_json FROM owner_commands WHERE command_id=?",
                (command_id,),
            ).fetchone()
            if not row:
                raise KeyError("owner_command_not_found")
            if row["terminal_receipt_json"]:
                receipt_payload = json.loads(row["terminal_receipt_json"])
            else:
                receipt_payload = dict(receipt)
                receipt_payload["command_id"] = command_id
                receipt_payload.setdefault("command_payload_hash", row["payload_hash"])
                receipt_payload.setdefault("completed_at", now_iso())
                connection.execute(
                    "UPDATE owner_commands SET phase='terminal', terminal_receipt_json=?, updated_at=? WHERE command_id=?",
                    (canonical_json(receipt_payload), receipt_payload["completed_at"], command_id),
                )
        self.json_store.write_json(self.receipt_root / f"{command_id}.json", receipt_payload)
        try:
            (self.command_status_root / f"{command_id}.json").unlink()
        except FileNotFoundError:
            pass
        for terminal_path in self.command_outbox.glob(f"{command_id}-*.json"):
            try:
                terminal_path.unlink()
            except FileNotFoundError:
                pass
        return receipt_payload

    def get_owner_command(self, command_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT * FROM owner_commands WHERE command_id=?", (command_id,)).fetchone()
        if not row:
            return None
        result = dict(row)
        result["payload"] = json.loads(result.pop("payload_json"))
        if result.get("terminal_receipt_json"):
            result["receipt"] = json.loads(result["terminal_receipt_json"])
        return result

    def list_owner_commands(
        self,
        *,
        owner_user_id: str,
        endpoint_id: str,
        phases: list[str],
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        normalized = sorted({str(item) for item in phases if str(item)})
        if not owner_user_id or not endpoint_id or not normalized:
            return []
        placeholders = ",".join("?" for _ in normalized)
        with self._connection() as connection:
            rows = connection.execute(
                f"""SELECT * FROM owner_commands
                    WHERE owner_user_id=? AND phase IN ({placeholders})
                      AND terminal_receipt_json=''
                    ORDER BY created_at, command_id LIMIT ?""",
                (owner_user_id, *normalized, max(1, min(int(limit), 500))),
            ).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            value = dict(row)
            payload = json.loads(value.pop("payload_json"))
            if str(payload.get("endpoint_id", "")) != endpoint_id:
                continue
            value["payload"] = payload
            result.append(value)
        return result

    def record_deletion_status(self, command_id: str, status: dict[str, Any]) -> None:
        payload = dict(status)
        payload["command_id"] = command_id
        payload.setdefault("updated_at", now_iso())
        self.json_store.write_json(self.deletion_root / f"{command_id}.json", payload)
        with self.transaction() as connection:
            connection.execute(
                """
                INSERT INTO deletions(command_id, payload_json, updated_at)
                VALUES(?,?,?)
                ON CONFLICT(command_id) DO UPDATE SET payload_json=excluded.payload_json, updated_at=excluded.updated_at
                """,
                (command_id, canonical_json(payload), payload["updated_at"]),
            )

    def deletion_status(self, command_id: str) -> dict[str, Any] | None:
        with self._connection() as connection:
            row = connection.execute("SELECT payload_json FROM deletions WHERE command_id=?", (command_id,)).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def purge_evidence_from_directive(
        self,
        *,
        command_id: str,
        directive_digest: str,
        owner_user_id: str,
        claim_ids: list[str],
    ) -> dict[str, Any]:
        normalized_claim_ids = sorted(set(str(item) for item in claim_ids if str(item)))
        if not normalized_claim_ids:
            raise ValueError("purge_evidence_claim_ids_required")
        payload_hash = sha256_text(canonical_json(normalized_claim_ids))
        updated_at = now_iso()
        candidate_ids: list[str] = []
        knowledge_candidate_refs: list[str] = []
        with self.transaction() as connection:
            existing = connection.execute(
                "SELECT * FROM purge_directive_effects WHERE command_id=? AND directive_digest=?",
                (command_id, directive_digest),
            ).fetchone()
            if existing:
                if existing["payload_hash"] != payload_hash:
                    raise UserDistillationConflict("purge_directive_effect_conflict")
                result = json.loads(existing["result_json"])
            else:
                self._cancel_processing_for_relations_locked(
                    connection,
                    owner_user_id=owner_user_id,
                    relation_refs={"evidence_claim": normalized_claim_ids},
                    reason="central_evidence_purged",
                )
                affected_ids: set[str] = set()
                deleted_claim_ids: list[str] = []
                absent_claim_ids: list[str] = []
                resulting_states: dict[str, str] = {}
                for claim_id in normalized_claim_ids:
                    row = connection.execute(
                        "SELECT * FROM evidence WHERE claim_id=?",
                        (claim_id,),
                    ).fetchone()
                    if not row:
                        absent_claim_ids.append(claim_id)
                        continue
                    if row["owner_user_id"] != owner_user_id:
                        raise PermissionError("purge_evidence_claim_owner_mismatch")
                    deleted_claim_ids.append(claim_id)
                    affected_ids.update(
                        item["local_resource_id"]
                        for item in connection.execute(
                            "SELECT local_resource_id FROM card_evidence_refs WHERE claim_id=?",
                            (claim_id,),
                        ).fetchall()
                    )
                    payload = json.loads(row["payload_json"])
                    payload = redact_evidence_semantics(payload, claim_id, updated_at)
                    connection.execute(
                        """
                        UPDATE evidence SET candidate_anchor=?, cluster_id=?, ledger_state='discarded',
                            source_hmac_digest='', source_availability='pruned', payload_json=?,
                            payload_hash='', ledger_revision=ledger_revision+1, updated_at=?
                        WHERE claim_id=?
                        """,
                        (
                            payload["candidate_anchor"],
                            payload["cluster_id"],
                            canonical_json(payload),
                            updated_at,
                            claim_id,
                        ),
                    )
                placeholders = ",".join("?" for _ in normalized_claim_ids)
                connection.execute(
                    f"DELETE FROM card_evidence_refs WHERE claim_id IN ({placeholders})",
                    tuple(normalized_claim_ids),
                )
                for local_id in sorted(affected_ids):
                    control = connection.execute(
                        """
                        SELECT * FROM card_controls
                        WHERE local_resource_id=? AND owner_user_id=?
                        """,
                        (local_id, owner_user_id),
                    ).fetchone()
                    if not control or str(control["lifecycle_status"]) != "active":
                        raise UserDistillationConflict(
                            "purge_evidence_affected_card_inactive"
                        )
                    remaining = [
                        evidence_from_dict(json.loads(row["payload_json"]))
                        for row in connection.execute(
                            """
                            SELECT evidence.payload_json FROM evidence
                            JOIN card_evidence_refs relation
                              ON relation.claim_id=evidence.claim_id
                            WHERE relation.local_resource_id=?
                              AND evidence.ledger_state!='discarded'
                            ORDER BY evidence.created_at, evidence.claim_id
                            """,
                            (local_id,),
                        ).fetchall()
                    ]
                    maintenance_state = (
                        "clean"
                        if evidence_threshold(str(control["resource_type"]), remaining)
                        else "needs_refresh"
                    )
                    resulting_states[local_id] = maintenance_state
                    connection.execute(
                        """
                        UPDATE card_controls SET maintenance_state=?,
                            control_revision=control_revision+1,
                            head_generation=head_generation+?,
                            updated_at=? WHERE local_resource_id=? AND owner_user_id=?
                        """,
                        (
                            maintenance_state,
                            1 if maintenance_state == "needs_refresh" else 0,
                            updated_at,
                            local_id,
                            owner_user_id,
                        ),
                    )
                candidate_ids = [
                    str(row["candidate_id"])
                    for row in connection.execute(
                        f"""
                        SELECT DISTINCT candidate.candidate_id
                        FROM candidates candidate
                        JOIN candidate_evidence_refs relation
                          ON relation.candidate_id=candidate.candidate_id
                        WHERE candidate.owner_user_id=?
                          AND relation.claim_id IN ({placeholders})
                        ORDER BY candidate.candidate_id
                        """,
                        (owner_user_id, *normalized_claim_ids),
                    ).fetchall()
                ]
                connection.executemany(
                    "DELETE FROM candidates WHERE candidate_id=?",
                    [(item,) for item in candidate_ids],
                )
                knowledge_candidate_refs = (
                    self._remove_knowledge_candidates_for_evidence_locked(
                        connection,
                        owner_user_id=owner_user_id,
                        claim_ids=normalized_claim_ids,
                    )
                )
                result = {
                    "deleted_claim_ids": deleted_claim_ids,
                    "absent_claim_ids": absent_claim_ids,
                    "affected_local_resource_ids": sorted(affected_ids),
                    "removed_candidate_ids": sorted(candidate_ids),
                    "removed_knowledge_candidate_refs": sorted(
                        knowledge_candidate_refs
                    ),
                    "card_maintenance_states": resulting_states,
                    "maintenance_state": (
                        "needs_refresh"
                        if "needs_refresh" in set(resulting_states.values())
                        else "clean"
                    ),
                }
                connection.execute(
                    """
                    INSERT INTO purge_directive_effects(
                        command_id, directive_digest, payload_hash, result_json, created_at
                    ) VALUES(?,?,?,?,?)
                    """,
                    (command_id, directive_digest, payload_hash, canonical_json(result), updated_at),
                )
        secure_checkpoint_after_concurrent_redaction(self.db_path)
        for claim_id in [*result["deleted_claim_ids"], *result.get("absent_claim_ids", [])]:
            self.json_store.write_json(
                self.evidence_path(owner_user_id, claim_id),
                {
                    "claim_id": claim_id,
                    "owner_user_id": owner_user_id,
                    "ledger_state": "discarded",
                    "source_availability": "pruned",
                    "semantic_content_deleted": True,
                    "updated_at": updated_at,
                },
            )
        for candidate_id in result.get("removed_candidate_ids", []):
            try:
                (self.cache_root / "candidates" / f"{candidate_id}.json").unlink()
            except FileNotFoundError:
                pass
        for candidate_ref in result.get(
            "removed_knowledge_candidate_refs", []
        ):
            try:
                (
                    self.cache_root
                    / "knowledge-candidates"
                    / f"{candidate_ref}.json"
                ).unlink()
            except FileNotFoundError:
                pass
        return result

    def redact_owner_commands_for_local_resource(
        self,
        owner_user_id: str,
        local_resource_id: str,
        *,
        excluding_command_id: str,
    ) -> dict[str, Any]:
        redacted: list[dict[str, Any]] = []
        cancellation: dict[str, list[str]] = {
            "cancelled_processing_unit_ids": [],
            "compacted_llm_effect_operation_keys": [],
        }
        with self.transaction() as connection:
            cancellation = self._cancel_processing_for_relations_locked(
                connection,
                owner_user_id=owner_user_id,
                relation_refs={"local_resource": [local_resource_id]},
                reason="owner_command_semantics_redacted",
            )
            rows = connection.execute(
                "SELECT * FROM owner_commands WHERE owner_user_id=?",
                (owner_user_id,),
            ).fetchall()
            for row in rows:
                command_id = str(row["command_id"])
                if command_id == excluding_command_id:
                    continue
                payload = json.loads(row["payload_json"])
                receipt = json.loads(row["terminal_receipt_json"]) if row["terminal_receipt_json"] else {}
                effects = [
                    json.loads(item["result_json"])
                    for item in connection.execute(
                        "SELECT result_json FROM owner_command_effects WHERE command_id=?",
                        (command_id,),
                    ).fetchall()
                ]
                if not any(
                    contains_local_resource(item, local_resource_id)
                    for item in (payload, receipt, *effects)
                ):
                    continue
                minimal_payload = {
                    "command_id": command_id,
                    "command_payload_hash": row["payload_hash"],
                    "operation": row["operation"],
                    "owner_user_id": owner_user_id,
                    "endpoint_id": payload.get("endpoint_id", ""),
                    "created_at": payload.get("created_at", row["created_at"]),
                    "target_resource_ref": sanitize_resource_ref(payload.get("target_resource_ref", {})),
                    "requested_resource_type": payload.get("requested_resource_type", ""),
                    "expected_revision": int(payload.get("expected_revision", 0) or 0),
                    "expected_content_hash": payload.get("expected_content_hash", ""),
                    "expected_head_generation": int(payload.get("expected_head_generation", 0) or 0),
                    "expected_lifecycle_epoch": int(payload.get("expected_lifecycle_epoch", 0) or 0),
                    "scope_ref": payload.get("scope_ref", ""),
                    "expected_acl_version": int(payload.get("expected_acl_version", 0) or 0),
                    "expected_scope_lifecycle_epoch": int(
                        payload.get("expected_scope_lifecycle_epoch", 0) or 0
                    ),
                    "structured_patch_or_owner_text": "",
                    "evidence_claim_ids": list(payload.get("evidence_claim_ids", [])),
                    "expected_ledger_revisions": list(payload.get("expected_ledger_revisions", [])),
                    "affected_card_controls": [
                        sanitize_affected_card_control(item)
                        for item in payload.get("affected_card_controls", [])
                        if isinstance(item, dict)
                    ],
                    "card_evidence_mode": payload.get("card_evidence_mode", "detach_only"),
                    "semantic_payload_deleted": True,
                }
                minimal_receipt: dict[str, Any] = {}
                if receipt:
                    minimal_receipt = {
                        "command_id": command_id,
                        "command_payload_hash": row["payload_hash"],
                        "operation": row["operation"],
                        "outcome": receipt.get("outcome", "completed"),
                        "reason": "semantic_payload_deleted",
                        "allocated_local_resource_id": local_resource_id,
                        "applied_revision": receipt.get("applied_revision", 0),
                        "applied_content_hash": receipt.get("applied_content_hash", ""),
                        "completed_at": receipt.get("completed_at", row["updated_at"]),
                    }
                connection.execute(
                    "UPDATE owner_commands SET payload_json=?, terminal_receipt_json=? WHERE command_id=?",
                    (
                        canonical_json(minimal_payload),
                        canonical_json(minimal_receipt) if minimal_receipt else "",
                        command_id,
                    ),
                )
                redacted.append({"command_id": command_id, "receipt": minimal_receipt})
        if redacted or cancellation["cancelled_processing_unit_ids"]:
            secure_checkpoint_after_concurrent_redaction(self.db_path)
        for item in redacted:
            command_id = item["command_id"]
            for path in self.command_outbox.glob(f"{command_id}-*.json"):
                try:
                    path.unlink()
                except FileNotFoundError:
                    pass
            receipt = item["receipt"]
            if receipt:
                self.json_store.write_json(self.receipt_root / f"{command_id}.json", receipt)
        return {"local_resource_id": local_resource_id, "redacted_command_ids": [item["command_id"] for item in redacted]}

    def write_negative_cache(self, projection_digest: str, reason: str, scope_digest: str) -> None:
        with self.json_store.lock():
            self.json_store.append_jsonl(
                self.cache_root / "admission-negative-cache.jsonl",
                {
                    "admission_version": ADMISSION_VERSION,
                    "projection_digest": projection_digest,
                    "reason": reason,
                    "scope_digest": scope_digest,
                    "created_at": now_iso(),
                },
            )

    def append_review_hint(self, value: dict[str, Any]) -> None:
        with self.json_store.lock():
            self.json_store.append_jsonl(self.review_hint_path, sanitize_audit(value))

    def append_route_hint(self, value: dict[str, Any]) -> None:
        with self.json_store.lock():
            self.json_store.append_jsonl(self.route_hint_path, sanitize_audit(value))

    def audit(self, event: str, value: dict[str, Any]) -> None:
        with self.json_store.lock():
            self.json_store.append_jsonl(
                self.audit_path,
                {
                    "event": event,
                    "payload": sanitize_audit(value),
                    "created_at": now_iso(),
                },
            )

    def source_hmac_digest(
        self,
        *,
        owner_user_id: str,
        source_ref_id: str,
        source_generation: int,
        cursor_range: str,
        projection_digest: str,
    ) -> tuple[str, str]:
        key_id, key = self._secret()
        canonical = "\n".join(
            [
                "user-evidence-hmac.v1",
                owner_user_id,
                source_ref_id,
                str(source_generation),
                cursor_range,
                projection_digest,
            ]
        )
        digest = hmac.new(key, canonical.encode("utf-8"), hashlib.sha256).hexdigest()
        return key_id, f"hmac-sha256:{digest}"

    def evidence_subject_ref(
        self,
        *,
        owner_user_id: str,
        subject_kind: str,
        semantic_value: str,
    ) -> str:
        if not owner_user_id or not subject_kind or not semantic_value:
            raise ValueError("evidence_subject_identity_incomplete")
        with self.json_store.lock():
            keyring = self._keyring_locked()
            subject_key = unprotect_secret_bytes(
                keyring["subject_identity_key"]
            )
        return self._evidence_subject_ref_with_key(
            owner_user_id=owner_user_id,
            subject_kind=subject_kind,
            semantic_value=semantic_value,
            subject_key=subject_key,
        )

    @staticmethod
    def _evidence_subject_ref_with_key(
        *,
        owner_user_id: str,
        subject_kind: str,
        semantic_value: str,
        subject_key: bytes,
    ) -> str:
        canonical = "\n".join(
            [
                "user-evidence-subject.v1",
                owner_user_id,
                subject_kind,
                semantic_value,
            ]
        )
        digest = hmac.new(
            subject_key,
            canonical.encode("utf-8"),
            hashlib.sha256,
        ).hexdigest()
        return f"subject-hmac:{digest}"

    def evidence_path(self, owner_user_id: str, claim_id: str) -> Path:
        return self.evidence_root / owner_user_id / f"{claim_id}.json"

    def rotate_hmac_key(self, rotation_id: str) -> dict[str, Any]:
        if not rotation_id:
            raise ValueError("hmac_rotation_id_required")
        with self.json_store.lock():
            keyring = self._keyring_locked()
            if str(keyring.get("last_rotation_id", "")) != rotation_id:
                previous_id = str(keyring["active_key_id"])
                for item in keyring["keys"]:
                    if str(item.get("key_id", "")) == previous_id:
                        item["state"] = "retired"
                        item["retired_at"] = now_iso()
                active = self._new_secret_entry()
                keyring["keys"].append(active)
                keyring["active_key_id"] = active["key_id"]
                keyring["last_rotation_id"] = rotation_id
                keyring["updated_at"] = now_iso()
                self.json_store.write_json(self.secret_path, keyring)
                self._protect_secret_file()
            active_id = str(keyring["active_key_id"])
            active_entry = next(
                item
                for item in keyring["keys"]
                if str(item.get("key_id", "")) == active_id
            )
            active_key = unprotect_secret_bytes(active_entry)
            # Keep the key switch, all readable rehashes and formal resource
            # materialization inside the same cross-process lock.  A producer
            # holding the previous key either finishes before this point or is
            # rejected by append_evidence and retries with the new key.
            rehashed = self._rehash_readable_evidence(active_id, active_key)
        return {
            "rotation_id": rotation_id,
            "active_key_id": active_id,
            "rehashed_readable_claims": rehashed,
        }

    def rotate_hmac_key_if_due(self, max_age_days: int = 90) -> dict[str, Any]:
        key_id, _key = self._secret()
        with self.json_store.lock():
            keyring = self._keyring_locked()
            active = next(
                item
                for item in keyring["keys"]
                if str(item.get("key_id", "")) == key_id
            )
        created = datetime.fromisoformat(str(active["created_at"]).replace("Z", "+00:00"))
        due = datetime.now(timezone.utc) - created.astimezone(timezone.utc) >= timedelta(
            days=max(1, int(max_age_days))
        )
        if not due:
            return {"status": "not_due", "active_key_id": key_id}
        return {
            "status": "rotated",
            **self.rotate_hmac_key(f"scheduled:{key_id}"),
        }

    def _rehash_readable_evidence(self, key_id: str, key: bytes) -> int:
        with self._connection() as connection:
            rows = connection.execute(
                """
                SELECT claim_id, ledger_revision, payload_json
                FROM evidence
                WHERE ledger_state!='discarded'
                ORDER BY claim_id
                """,
            ).fetchall()
        updated = 0
        for row in rows:
            payload = json.loads(str(row["payload_json"]))
            cursor_from = int(payload.get("source_cursor_from", 0) or 0)
            cursor_to = int(payload.get("source_cursor_to", 0) or 0)
            projection_digest = str(payload.get("source_projection_digest", ""))
            should_rehash = (
                str(payload.get("source_availability", "")) == "readable"
                and str(payload.get("hmac_key_id", "")) != key_id
                and cursor_to > 0
                and bool(projection_digest)
            )
            if should_rehash:
                canonical = "\n".join(
                [
                    "user-evidence-hmac.v1",
                    str(payload["owner_user_id"]),
                    str(payload["source_ref_id"]),
                    str(int(payload["source_generation"])),
                    f"{cursor_from}:{cursor_to}",
                    projection_digest,
                ]
            )
                digest = "hmac-sha256:" + hmac.new(
                    key,
                    canonical.encode("utf-8"),
                    hashlib.sha256,
                ).hexdigest()
                payload["hmac_key_id"] = key_id
                payload["source_hmac_digest"] = digest
                payload["updated_at"] = now_iso()
                payload_json = canonical_json(payload)
                with self.transaction() as connection:
                    changed = connection.execute(
                    """
                    UPDATE evidence
                    SET source_hmac_digest=?, hmac_key_id=?, payload_json=?,
                        payload_hash=?, ledger_revision=ledger_revision+1,
                        updated_at=?
                    WHERE claim_id=? AND ledger_revision=?
                      AND source_availability='readable'
                    """,
                    (
                        digest,
                        key_id,
                        payload_json,
                        sha256_text(payload_json),
                        payload["updated_at"],
                        str(row["claim_id"]),
                        int(row["ledger_revision"]),
                    ),
                    ).rowcount
                if changed != 1:
                    raise UserDistillationConflict("evidence_hmac_rotation_conflict")
                updated += 1
            with self._connection() as connection:
                canonical_row = connection.execute(
                    "SELECT payload_json FROM evidence WHERE claim_id=?",
                    (str(row["claim_id"]),),
                ).fetchone()
            if canonical_row is not None:
                self._materialize_evidence_payload(
                    str(row["claim_id"]),
                    json.loads(str(canonical_row["payload_json"])),
                )
        return updated

    def _materialize_evidence_payload(
        self,
        claim_id: str,
        payload: Mapping[str, Any],
    ) -> None:
        self.json_store.write_json(
            self.evidence_path(str(payload["owner_user_id"]), claim_id),
            dict(payload),
        )

    def _secret(self, key_id: str = "") -> tuple[str, bytes]:
        with self.json_store.lock():
            keyring = self._keyring_locked()
            selected_id = key_id or str(keyring["active_key_id"])
            value = next(
                (
                    item
                    for item in keyring["keys"]
                    if str(item.get("key_id", "")) == selected_id
                ),
                None,
            )
        try:
            if value is None:
                raise KeyError(selected_id)
            key = unprotect_secret_bytes(value)
        except Exception as exc:
            raise UserDistillationSecretUnavailable("user_distillation_hmac_key_unavailable") from exc
        if len(key) < 32:
            raise UserDistillationSecretUnavailable("user_distillation_hmac_key_invalid")
        return selected_id, key

    def _keyring_locked(self) -> dict[str, Any]:
        if not self.secret_path.exists():
            active = self._new_secret_entry()
            subject_key = {
                "key_id": make_id("subject-key"),
                "created_at": now_iso(),
            }
            subject_key.update(protect_secret_bytes(secrets.token_bytes(32)))
            value = {
                "schema_version": "user-evidence-hmac-keyring.v2",
                "active_key_id": active["key_id"],
                "keys": [active],
                "subject_identity_key": subject_key,
                "last_rotation_id": "",
                "created_at": now_iso(),
                "updated_at": now_iso(),
            }
            self.json_store.write_json(self.secret_path, value)
            self._protect_secret_file()
        value = self.json_store.read_json(self.secret_path, {})
        if (
            value.get("schema_version") != "user-evidence-hmac-keyring.v2"
            or not value.get("active_key_id")
            or not isinstance(value.get("keys"), list)
            or not isinstance(value.get("subject_identity_key"), dict)
        ):
            raise UserDistillationSecretUnavailable(
                "user_distillation_hmac_keyring_schema_mismatch"
            )
        return value

    def _new_secret_entry(self) -> dict[str, Any]:
        value = {
            "key_id": make_id("hkey"),
            "state": "active",
            "created_at": now_iso(),
            "retired_at": "",
        }
        value.update(protect_secret_bytes(secrets.token_bytes(32)))
        return value

    def _protect_secret_file(self) -> None:
        try:
            os.chmod(self.secret_path, 0o600)
        except OSError:
            pass

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        connection = open_runtime_sqlite(self.db_path, foreign_keys=True)
        try:
            yield connection
        finally:
            connection.close()

    def _initialize(self) -> None:
        self.runtime_root.mkdir(parents=True, exist_ok=True)
        ensure_runtime_sqlite_wal(self.db_path)
        with self.transaction() as connection:
            schema = (
                """
                CREATE TABLE IF NOT EXISTS schema_meta(version INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS admissions(
                    admission_id TEXT PRIMARY KEY,
                    projection_digest TEXT NOT NULL,
                    source_projection_digest TEXT NOT NULL,
                    anchor_id TEXT NOT NULL,
                    safe_slice_ref TEXT NOT NULL,
                    admission_version TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    work_domain TEXT NOT NULL,
                    candidate_anchor TEXT NOT NULL,
                    card_types_json TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    expires_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS admissions_anchor_version
                    ON admissions(source_projection_digest, anchor_id, admission_version);
                CREATE TABLE IF NOT EXISTS evidence(
                    claim_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    candidate_anchor TEXT NOT NULL,
                    card_type TEXT NOT NULL,
                    cluster_id TEXT NOT NULL,
                    evidence_mode TEXT NOT NULL,
                    ledger_state TEXT NOT NULL,
                    source_hmac_digest TEXT NOT NULL,
                    hmac_key_id TEXT NOT NULL,
                    source_availability TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    ledger_revision INTEGER NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS evidence_source_anchor_card
                    ON evidence(owner_user_id, candidate_anchor, source_hmac_digest, card_type);
                CREATE INDEX IF NOT EXISTS evidence_anchor ON evidence(owner_user_id, candidate_anchor, card_type);
                CREATE TABLE IF NOT EXISTS processing_journal(
                    processing_unit_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    projection_digest TEXT NOT NULL,
                    stage TEXT NOT NULL,
                    stage_revision INTEGER NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS processing_projection_owner
                    ON processing_journal(owner_user_id, projection_digest);
                CREATE TABLE IF NOT EXISTS processing_resource_relations(
                    processing_unit_id TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    relation_kind TEXT NOT NULL CHECK(
                        relation_kind IN ('evidence_claim','local_resource','candidate')
                    ),
                    relation_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(processing_unit_id, relation_kind, relation_id),
                    FOREIGN KEY(processing_unit_id)
                        REFERENCES processing_journal(processing_unit_id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS processing_relation_target
                    ON processing_resource_relations(
                        owner_user_id, relation_kind, relation_id, processing_unit_id
                    );
                CREATE TABLE IF NOT EXISTS candidates(
                    candidate_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    candidate_anchor TEXT NOT NULL,
                    card_type TEXT NOT NULL,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS candidate_evidence_refs(
                    candidate_id TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(candidate_id, claim_id),
                    FOREIGN KEY(candidate_id) REFERENCES candidates(candidate_id)
                        ON DELETE CASCADE,
                    FOREIGN KEY(claim_id) REFERENCES evidence(claim_id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS candidate_evidence_claim
                    ON candidate_evidence_refs(claim_id, candidate_id);
                CREATE TABLE IF NOT EXISTS knowledge_candidates(
                    candidate_ref TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    candidate_anchor TEXT NOT NULL,
                    candidate_label TEXT NOT NULL,
                    work_domain TEXT NOT NULL,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS knowledge_candidates_owner
                    ON knowledge_candidates(owner_user_id, updated_at);
                CREATE UNIQUE INDEX IF NOT EXISTS knowledge_candidate_anchor
                    ON knowledge_candidates(owner_user_id, candidate_anchor);
                CREATE TABLE IF NOT EXISTS knowledge_candidate_evidence_refs(
                    candidate_ref TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(candidate_ref, claim_id),
                    FOREIGN KEY(candidate_ref)
                        REFERENCES knowledge_candidates(candidate_ref)
                        ON DELETE CASCADE,
                    FOREIGN KEY(claim_id) REFERENCES evidence(claim_id)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS knowledge_candidate_evidence_claim
                    ON knowledge_candidate_evidence_refs(claim_id, candidate_ref);
                CREATE TABLE IF NOT EXISTS card_controls(
                    local_resource_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    resource_type TEXT NOT NULL,
                    candidate_anchor TEXT NOT NULL,
                    candidate_identity TEXT NOT NULL,
                    local_revision INTEGER NOT NULL,
                    local_content_hash TEXT NOT NULL,
                    canonical_resource_id TEXT NOT NULL,
                    accepted_canonical_revision INTEGER NOT NULL,
                    accepted_canonical_content_hash TEXT NOT NULL,
                    binding_proposal_id TEXT NOT NULL DEFAULT '',
                    binding_proposal_payload_hash TEXT NOT NULL DEFAULT '',
                    binding_receipt_cursor INTEGER NOT NULL DEFAULT 0,
                    binding_terminal_outcome TEXT NOT NULL DEFAULT '',
                    binding_status TEXT NOT NULL,
                    confirmation_state TEXT NOT NULL,
                    maintenance_state TEXT NOT NULL,
                    lifecycle_status TEXT NOT NULL,
                    lifecycle_epoch INTEGER NOT NULL,
                    head_generation INTEGER NOT NULL,
                    control_revision INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE UNIQUE INDEX IF NOT EXISTS card_candidate_type
                    ON card_controls(owner_user_id, candidate_identity, resource_type);
                CREATE TABLE IF NOT EXISTS card_catalog_epochs(
                    owner_user_id TEXT PRIMARY KEY,
                    generation INTEGER NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TRIGGER IF NOT EXISTS card_catalog_epoch_insert
                AFTER INSERT ON card_controls
                BEGIN
                    INSERT INTO card_catalog_epochs(
                        owner_user_id, generation, updated_at
                    ) VALUES(NEW.owner_user_id, 1, NEW.updated_at)
                    ON CONFLICT(owner_user_id) DO UPDATE SET
                        generation=card_catalog_epochs.generation + 1,
                        updated_at=excluded.updated_at;
                END;
                CREATE TRIGGER IF NOT EXISTS card_catalog_epoch_update
                AFTER UPDATE ON card_controls
                BEGIN
                    INSERT INTO card_catalog_epochs(
                        owner_user_id, generation, updated_at
                    ) VALUES(NEW.owner_user_id, 1, NEW.updated_at)
                    ON CONFLICT(owner_user_id) DO UPDATE SET
                        generation=card_catalog_epochs.generation + 1,
                        updated_at=excluded.updated_at;
                END;
                CREATE TRIGGER IF NOT EXISTS card_catalog_epoch_delete
                AFTER DELETE ON card_controls
                BEGIN
                    INSERT INTO card_catalog_epochs(
                        owner_user_id, generation, updated_at
                    ) VALUES(
                        OLD.owner_user_id,
                        1,
                        strftime('%Y-%m-%dT%H:%M:%fZ', 'now')
                    )
                    ON CONFLICT(owner_user_id) DO UPDATE SET
                        generation=card_catalog_epochs.generation + 1,
                        updated_at=excluded.updated_at;
                END;
                CREATE TABLE IF NOT EXISTS card_revision_confirmations(
                    local_resource_id TEXT NOT NULL,
                    local_revision INTEGER NOT NULL,
                    local_content_hash TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    first_command_id TEXT NOT NULL,
                    confirmation_state TEXT NOT NULL,
                    confirmed_at TEXT NOT NULL,
                    PRIMARY KEY(local_resource_id, local_revision)
                );
                CREATE INDEX IF NOT EXISTS card_revision_confirmations_owner
                    ON card_revision_confirmations(owner_user_id, confirmed_at);
                CREATE TABLE IF NOT EXISTS budget_reservations(
                    reservation_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    cycle_id TEXT NOT NULL,
                    budget_day TEXT NOT NULL,
                    reserved_input_tokens INTEGER NOT NULL,
                    reserved_output_tokens INTEGER NOT NULL,
                    actual_input_tokens INTEGER NOT NULL,
                    actual_output_tokens INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS budget_owner_day ON budget_reservations(owner_user_id, budget_day);
                CREATE INDEX IF NOT EXISTS budget_owner_cycle
                    ON budget_reservations(owner_user_id, cycle_id, operation);
                CREATE TABLE IF NOT EXISTS llm_effects(
                    operation_key TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    reservation_id TEXT NOT NULL UNIQUE,
                    input_tokens INTEGER NOT NULL,
                    output_tokens INTEGER NOT NULL,
                    result_json TEXT NOT NULL,
                    result_hash TEXT NOT NULL,
                    payload_state TEXT NOT NULL,
                    compacted_at TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS processing_llm_effects(
                    processing_unit_id TEXT NOT NULL,
                    operation_key TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(processing_unit_id, operation_key),
                    FOREIGN KEY(processing_unit_id)
                        REFERENCES processing_journal(processing_unit_id)
                        ON DELETE CASCADE,
                    FOREIGN KEY(operation_key) REFERENCES llm_effects(operation_key)
                        ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS processing_llm_effect_operation
                    ON processing_llm_effects(operation_key, processing_unit_id);
                CREATE TABLE IF NOT EXISTS explicit_owner_call_reservations(
                    reservation_id TEXT PRIMARY KEY,
                    owner_user_id TEXT NOT NULL,
                    command_id TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    budget_day TEXT NOT NULL,
                    reserved_input_tokens INTEGER NOT NULL,
                    reserved_output_tokens INTEGER NOT NULL,
                    actual_input_tokens INTEGER NOT NULL,
                    actual_output_tokens INTEGER NOT NULL,
                    state TEXT NOT NULL,
                    failure_reason TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS explicit_owner_calls_owner_day
                    ON explicit_owner_call_reservations(owner_user_id, budget_day);
                CREATE INDEX IF NOT EXISTS explicit_owner_calls_command
                    ON explicit_owner_call_reservations(command_id, created_at);
                CREATE TABLE IF NOT EXISTS owner_commands(
                    command_id TEXT PRIMARY KEY,
                    payload_hash TEXT NOT NULL,
                    operation TEXT NOT NULL,
                    owner_user_id TEXT NOT NULL,
                    phase TEXT NOT NULL,
                    status_cursor INTEGER NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    payload_json TEXT NOT NULL,
                    terminal_receipt_json TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS owner_command_effects(
                    command_id TEXT NOT NULL,
                    effect_name TEXT NOT NULL,
                    command_payload_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(command_id, effect_name),
                    FOREIGN KEY(command_id) REFERENCES owner_commands(command_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS purge_directive_effects(
                    command_id TEXT NOT NULL,
                    directive_digest TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(command_id, directive_digest)
                );
                CREATE TABLE IF NOT EXISTS card_tombstone_effects(
                    command_id TEXT PRIMARY KEY,
                    command_payload_hash TEXT NOT NULL,
                    result_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS card_evidence_refs(
                    local_resource_id TEXT NOT NULL,
                    claim_id TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    PRIMARY KEY(local_resource_id, claim_id),
                    FOREIGN KEY(local_resource_id) REFERENCES card_controls(local_resource_id) ON DELETE CASCADE,
                    FOREIGN KEY(claim_id) REFERENCES evidence(claim_id) ON DELETE CASCADE
                );
                CREATE TABLE IF NOT EXISTS deletions(
                    command_id TEXT PRIMARY KEY,
                    payload_json TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                """
            )
            for statement in sqlite_schema_statements(schema):
                connection.execute(statement)
            row = connection.execute("SELECT version FROM schema_meta LIMIT 1").fetchone()
            if row is None:
                connection.execute("INSERT INTO schema_meta(version) VALUES(?)", (USER_DISTILLATION_SCHEMA_VERSION,))
            elif int(row[0]) != USER_DISTILLATION_SCHEMA_VERSION:
                raise RuntimeError(
                    f"user_distillation_schema_mismatch:{row[0]}:{USER_DISTILLATION_SCHEMA_VERSION}"
                )


def admission_from_dict(value: dict[str, Any]) -> AdmissionDecision:
    copied = dict(value)
    copied["scope_applications"] = [scope_from_dict(item) for item in copied.get("scope_applications", [])]
    return AdmissionDecision(**copied)


def evidence_from_dict(value: dict[str, Any]) -> EvidenceClaim:
    copied = dict(value)
    copied["scope_applications"] = [scope_from_dict(item) for item in copied.get("scope_applications", [])]
    return EvidenceClaim(**copied)


def scope_from_dict(value: dict[str, Any]) -> ScopeApplication:
    return ScopeApplication(**value)


def canonical_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stable_deleted_ref(kind: str, value: str) -> str:
    return f"deleted_{kind}_{sha256_text(value).removeprefix('sha256:')[:24]}"


def redact_evidence_semantics(payload: dict[str, Any], claim_id: str, updated_at: str) -> dict[str, Any]:
    redacted = dict(payload)
    redacted.update(
        {
            "candidate_anchor": stable_deleted_ref("anchor", claim_id),
            "safe_summary": "",
            "claim_basis": "",
            "reuse_basis": "insufficient",
            "cluster_id": stable_deleted_ref("cluster", claim_id),
            "episode_id": stable_deleted_ref("episode", claim_id),
            "episode_boundary_ref": "",
            "episode_slice_ref": "",
            "source_ref_id": "",
            "source_hmac_digest": "",
            "ledger_state": "discarded",
            "source_availability": "pruned",
            "coverage": {},
            "contradiction_refs": [],
            "correction_refs": [],
            "updated_at": updated_at,
        }
    )
    return redacted


def contains_local_resource(value: Any, local_resource_id: str) -> bool:
    if isinstance(value, dict):
        return any(contains_local_resource(item, local_resource_id) for item in value.values())
    if isinstance(value, list):
        return any(contains_local_resource(item, local_resource_id) for item in value)
    return isinstance(value, str) and value == local_resource_id


def sanitize_resource_ref(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        return {}
    return {
        key: value[key]
        for key in ("identity_kind", "local_resource_id", "canonical_resource_id")
        if key in value and isinstance(value[key], str)
    }


def sanitize_affected_card_control(value: dict[str, Any]) -> dict[str, Any]:
    result = {
        key: value[key]
        for key in (
            "local_resource_id",
            "exact_local_revision",
            "exact_local_content_hash",
            "expected_local_control_revision",
            "expected_local_head_generation",
            "expected_local_lifecycle_epoch",
        )
        if key in value
    }
    canonical = value.get("canonical_control")
    if isinstance(canonical, dict):
        result["canonical_control"] = {
            "canonical_resource_id": str(
                canonical.get("canonical_resource_id", "")
            ),
            "exact_canonical_revision": int(
                canonical.get("exact_canonical_revision", 0) or 0
            ),
            "exact_canonical_content_hash": str(
                canonical.get("exact_canonical_content_hash", "")
            ),
            "expected_canonical_head_generation": int(
                canonical.get("expected_canonical_head_generation", 0) or 0
            ),
            "expected_canonical_lifecycle_epoch": int(
                canonical.get("expected_canonical_lifecycle_epoch", 0) or 0
            ),
            "revoked_attestation_refs": [
                str(item)
                for item in canonical.get("revoked_attestation_refs", [])
                if str(item)
            ],
        }
    return result


def secure_checkpoint_after_concurrent_redaction(
    db_path: Path,
    *,
    timeout_seconds: float = 5.0,
) -> None:
    """Finish WAL removal after sibling projection transactions become idle."""

    deadline = time.monotonic() + max(0.1, float(timeout_seconds))
    while True:
        try:
            secure_checkpoint_runtime_sqlite(db_path)
            return
        except RuntimeError as exc:
            if (
                str(exc) != "sqlite_secure_checkpoint_busy"
                or time.monotonic() >= deadline
            ):
                raise
            time.sleep(0.02)


def processing_state_from_row(row: sqlite3.Row) -> dict[str, Any]:
    value = dict(row)
    value["payload"] = json.loads(value.pop("payload_json") or "{}")
    return value


def llm_effect_from_row(row: sqlite3.Row) -> dict[str, Any]:
    value = dict(row)
    value["result"] = json.loads(value.pop("result_json") or "{}")
    return value


def digest_suffix(value: str) -> str:
    return value.split(":", 1)[-1][:24]


def scope_digest(scopes: list[ScopeApplication]) -> str:
    return sha256_text(canonical_json([asdict(item) for item in scopes]))


def sanitize_audit(value: dict[str, Any]) -> dict[str, Any]:
    forbidden = {
        "raw_text",
        "raw_chat",
        "prompt",
        "response",
        "reasoning",
        "tool_result",
        "shell_command",
        "absolute_path",
        "source_hmac_digest",
    }
    result: dict[str, Any] = {}
    for key, item in value.items():
        if key in forbidden:
            continue
        if isinstance(item, str) and len(item) > 1000:
            result[key] = item[:1000]
        else:
            result[key] = item
    return result


def protect_secret_bytes(value: bytes) -> dict[str, str]:
    if os.name != "nt":
        return {"protection": "file_mode_0600", "ciphertext_b64": base64.b64encode(value).decode("ascii")}
    try:
        import ctypes
        from ctypes import wintypes

        class DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        buffer = ctypes.create_string_buffer(value)
        input_blob = DataBlob(len(value), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
        output_blob = DataBlob()
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        if not crypt32.CryptProtectData(
            ctypes.byref(input_blob),
            "shared-context user evidence key",
            None,
            None,
            None,
            0,
            ctypes.byref(output_blob),
        ):
            raise OSError("CryptProtectData failed")
        try:
            protected = ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            kernel32.LocalFree(output_blob.pbData)
        return {"protection": "windows_dpapi_current_user", "ciphertext_b64": base64.b64encode(protected).decode("ascii")}
    except Exception as exc:
        raise UserDistillationSecretUnavailable("windows_dpapi_protect_failed") from exc


def unprotect_secret_bytes(value: dict[str, Any]) -> bytes:
    protection = str(value.get("protection", ""))
    protected = base64.b64decode(str(value.get("ciphertext_b64", "")).encode("ascii"), validate=True)
    if protection == "file_mode_0600" and os.name != "nt":
        return protected
    if protection != "windows_dpapi_current_user" or os.name != "nt":
        raise UserDistillationSecretUnavailable("unsupported_hmac_key_protection")
    try:
        import ctypes
        from ctypes import wintypes

        class DataBlob(ctypes.Structure):
            _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]

        buffer = ctypes.create_string_buffer(protected)
        input_blob = DataBlob(len(protected), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte)))
        output_blob = DataBlob()
        crypt32 = ctypes.windll.crypt32
        kernel32 = ctypes.windll.kernel32
        if not crypt32.CryptUnprotectData(
            ctypes.byref(input_blob),
            None,
            None,
            None,
            None,
            0,
            ctypes.byref(output_blob),
        ):
            raise OSError("CryptUnprotectData failed")
        try:
            return ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            kernel32.LocalFree(output_blob.pbData)
    except Exception as exc:
        raise UserDistillationSecretUnavailable("windows_dpapi_unprotect_failed") from exc
