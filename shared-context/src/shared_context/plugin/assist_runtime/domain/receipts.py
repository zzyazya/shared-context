from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Mapping, TypeAlias

from ._validation import (
    AssistDomainError,
    MAX_OUTPUT_TARGET_LENGTH,
    boolean,
    bounded_text,
    bounded_token,
    ensure_json_value,
    json_mapping,
    opaque_id,
    positive_int,
    require_exact_fields,
    require_mapping,
    string_tuple,
    workspace_identifier,
)
from .ledger import timestamp
from .output_use import ASSIST_OUTPUT_USES
from .verification_outcome import VerificationOutcome


USAGE_RECEIPT_SCHEMA = "assist_usage_receipt.v3"
RESUME_RECEIPT_SCHEMA = "assist_resume_receipt.v1"
MUTATION_SUMMARY_SCHEMA = "assist_mutation_summary.v1"


@dataclass(frozen=True)
class MutationSummary:
    outcome: str
    binding_ids: tuple[str, ...] = ()
    mode_instance_ids: tuple[str, ...] = ()
    application_cursor_ids: tuple[str, ...] = ()
    ledger_entry_ids: tuple[str, ...] = ()
    task_receipt_ids: tuple[str, ...] = ()
    result_payload: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        bounded_token(self.outcome, "mutation_outcome")
        for label, values in (
            ("mutation_binding_ids", self.binding_ids),
            ("mutation_mode_instance_ids", self.mode_instance_ids),
            ("mutation_application_cursor_ids", self.application_cursor_ids),
            ("mutation_ledger_entry_ids", self.ledger_entry_ids),
            ("mutation_task_receipt_ids", self.task_receipt_ids),
        ):
            string_tuple(values, label, maximum_items=512)
        object.__setattr__(
            self,
            "result_payload",
            ensure_json_value(
                require_mapping(self.result_payload, "mutation_result_payload"),
                "mutation_result_payload",
                max_bytes=256_000,
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": MUTATION_SUMMARY_SCHEMA,
            "outcome": self.outcome,
            "binding_ids": list(self.binding_ids),
            "mode_instance_ids": list(self.mode_instance_ids),
            "application_cursor_ids": list(self.application_cursor_ids),
            "ledger_entry_ids": list(self.ledger_entry_ids),
            "task_receipt_ids": list(self.task_receipt_ids),
            "result_payload": ensure_json_value(
                self.result_payload,
                "mutation_result_payload",
                max_bytes=256_000,
            ),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "MutationSummary":
        data = require_mapping(value, "mutation_summary")
        require_exact_fields(
            data,
            {
                "schema",
                "outcome",
                "binding_ids",
                "mode_instance_ids",
                "application_cursor_ids",
                "ledger_entry_ids",
                "task_receipt_ids",
                "result_payload",
            },
            "mutation_summary",
        )
        if data["schema"] != MUTATION_SUMMARY_SCHEMA:
            raise AssistDomainError("mutation_summary_schema_invalid")
        return cls(
            outcome=bounded_token(data["outcome"], "mutation_outcome"),
            binding_ids=string_tuple(
                data["binding_ids"], "mutation_binding_ids", maximum_items=512
            ),
            mode_instance_ids=string_tuple(
                data["mode_instance_ids"],
                "mutation_mode_instance_ids",
                maximum_items=512,
            ),
            application_cursor_ids=string_tuple(
                data["application_cursor_ids"],
                "mutation_application_cursor_ids",
                maximum_items=512,
            ),
            ledger_entry_ids=string_tuple(
                data["ledger_entry_ids"],
                "mutation_ledger_entry_ids",
                maximum_items=512,
            ),
            task_receipt_ids=string_tuple(
                data["task_receipt_ids"],
                "mutation_task_receipt_ids",
                maximum_items=512,
            ),
            result_payload=ensure_json_value(
                require_mapping(
                    data["result_payload"], "mutation_result_payload"
                ),
                "mutation_result_payload",
                max_bytes=256_000,
            ),
        )


@dataclass(frozen=True)
class UsageReceipt:
    receipt_id: str
    task_id: str
    task_generation: int
    aggregate_revision: int
    evidence_claim_refs: tuple[str, ...]
    consumption_capabilities: tuple[str, ...]
    output_targets: tuple[str, ...]
    output_uses: tuple[str, ...]
    mode_instance_ids: tuple[str, ...]
    application_cursor_ids: tuple[str, ...]
    verification_outcome: VerificationOutcome
    verification_summary: str
    created_at: str

    @property
    def receipt_kind(self) -> str:
        return "usage"

    def __post_init__(self) -> None:
        _validate_task_receipt_identity(
            self.receipt_id,
            self.task_id,
            self.task_generation,
            self.aggregate_revision,
            self.created_at,
        )
        for label, values, maximum, item_maximum in (
            ("usage_evidence_claim_refs", self.evidence_claim_refs, 512, 192),
            (
                "usage_consumption_capabilities",
                self.consumption_capabilities,
                32,
                192,
            ),
            (
                "usage_output_targets",
                self.output_targets,
                64,
                MAX_OUTPUT_TARGET_LENGTH,
            ),
            ("usage_output_uses", self.output_uses, 16, 64),
            ("usage_mode_instance_ids", self.mode_instance_ids, 128, 192),
            (
                "usage_application_cursor_ids",
                self.application_cursor_ids,
                128,
                192,
            ),
        ):
            string_tuple(
                values,
                label,
                maximum_items=maximum,
                item_maximum=item_maximum,
            )
        if not set(self.output_uses).issubset(ASSIST_OUTPUT_USES):
            raise AssistDomainError("usage_output_use_invalid")
        if not isinstance(self.verification_outcome, VerificationOutcome):
            raise AssistDomainError("usage_verification_outcome_invalid")
        bounded_text(
            self.verification_summary,
            "verification_summary",
            maximum=4000,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": USAGE_RECEIPT_SCHEMA,
            "receipt_id": self.receipt_id,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "aggregate_revision": self.aggregate_revision,
            "evidence_claim_refs": list(self.evidence_claim_refs),
            "consumption_capabilities": list(self.consumption_capabilities),
            "output_targets": list(self.output_targets),
            "output_uses": list(self.output_uses),
            "mode_instance_ids": list(self.mode_instance_ids),
            "application_cursor_ids": list(self.application_cursor_ids),
            "verification_outcome": self.verification_outcome.to_dict(),
            "verification_summary": self.verification_summary,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "UsageReceipt":
        data = require_mapping(value, "usage_receipt")
        require_exact_fields(
            data,
            {
                "schema",
                "receipt_id",
                "task_id",
                "task_generation",
                "aggregate_revision",
                "evidence_claim_refs",
                "consumption_capabilities",
                "output_targets",
                "output_uses",
                "mode_instance_ids",
                "application_cursor_ids",
                "verification_outcome",
                "verification_summary",
                "created_at",
            },
            "usage_receipt",
        )
        if data["schema"] != USAGE_RECEIPT_SCHEMA:
            raise AssistDomainError("usage_receipt_schema_invalid")
        return cls(
            receipt_id=opaque_id(data["receipt_id"], "receipt_id"),
            task_id=opaque_id(data["task_id"], "task_id"),
            task_generation=positive_int(data["task_generation"], "task_generation"),
            aggregate_revision=positive_int(
                data["aggregate_revision"], "aggregate_revision"
            ),
            evidence_claim_refs=string_tuple(
                data["evidence_claim_refs"],
                "usage_evidence_claim_refs",
                maximum_items=512,
            ),
            consumption_capabilities=string_tuple(
                data["consumption_capabilities"],
                "usage_consumption_capabilities",
                maximum_items=32,
            ),
            output_targets=string_tuple(
                data["output_targets"],
                "usage_output_targets",
                maximum_items=64,
                item_maximum=MAX_OUTPUT_TARGET_LENGTH,
            ),
            output_uses=string_tuple(
                data["output_uses"],
                "usage_output_uses",
                maximum_items=16,
                item_maximum=64,
            ),
            mode_instance_ids=string_tuple(
                data["mode_instance_ids"],
                "usage_mode_instance_ids",
                maximum_items=128,
            ),
            application_cursor_ids=string_tuple(
                data["application_cursor_ids"],
                "usage_application_cursor_ids",
                maximum_items=128,
            ),
            verification_outcome=VerificationOutcome.from_dict(
                require_mapping(
                    data["verification_outcome"],
                    "usage_verification_outcome",
                )
            ),
            verification_summary=bounded_text(
                data["verification_summary"],
                "verification_summary",
                maximum=4000,
            ),
            created_at=timestamp(data["created_at"], "created_at"),
        )


@dataclass(frozen=True)
class ResumeReceipt:
    receipt_id: str
    task_id: str
    task_generation: int
    aggregate_revision: int
    goal_summary: str
    task_phase: str
    workspace_id: str
    branch_ref: str
    head_ref: str
    modified_files: tuple[str, ...]
    completed_items: tuple[str, ...]
    remaining_items: tuple[str, ...]
    verification_summary: str
    exact_selectors: tuple[dict[str, Any], ...]
    mode_instance_ids: tuple[str, ...]
    application_cursor_ids: tuple[str, ...]
    blockers: tuple[str, ...]
    next_steps: tuple[str, ...]
    recheck_conditions: tuple[str, ...]
    pinned: bool
    expires_at: str
    created_at: str

    @property
    def receipt_kind(self) -> str:
        return "resume"

    def __post_init__(self) -> None:
        _validate_task_receipt_identity(
            self.receipt_id,
            self.task_id,
            self.task_generation,
            self.aggregate_revision,
            self.created_at,
        )
        bounded_text(self.goal_summary, "resume_goal_summary", maximum=2000, required=True)
        bounded_token(self.task_phase, "task_phase")
        workspace_identifier(self.workspace_id)
        bounded_text(self.branch_ref, "branch_ref", maximum=512)
        bounded_text(self.head_ref, "head_ref", maximum=512)
        for label, values, maximum, item_maximum in (
            ("resume_modified_files", self.modified_files, 256, 1024),
            ("resume_completed_items", self.completed_items, 128, 1000),
            ("resume_remaining_items", self.remaining_items, 128, 1000),
            ("resume_mode_instance_ids", self.mode_instance_ids, 128, 192),
            ("resume_application_cursor_ids", self.application_cursor_ids, 128, 192),
            ("resume_blockers", self.blockers, 64, 1000),
            ("resume_next_steps", self.next_steps, 64, 1000),
            ("resume_recheck_conditions", self.recheck_conditions, 64, 512),
        ):
            string_tuple(
                values,
                label,
                maximum_items=maximum,
                item_maximum=item_maximum,
            )
        bounded_text(
            self.verification_summary,
            "verification_summary",
            maximum=4000,
        )
        if len(self.exact_selectors) > 256:
            raise AssistDomainError("resume_exact_selectors_too_many")
        for selector in self.exact_selectors:
            json_mapping(
                selector,
                "resume_exact_selector",
                max_bytes=32_000,
                allow_empty=False,
            )
        boolean(self.pinned, "resume_pinned")
        timestamp(self.expires_at, "expires_at")
        if _instant(self.expires_at) <= _instant(self.created_at):
            raise AssistDomainError("resume_expiry_not_after_creation")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": RESUME_RECEIPT_SCHEMA,
            "receipt_id": self.receipt_id,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "aggregate_revision": self.aggregate_revision,
            "goal_summary": self.goal_summary,
            "task_phase": self.task_phase,
            "workspace_id": self.workspace_id,
            "branch_ref": self.branch_ref,
            "head_ref": self.head_ref,
            "modified_files": list(self.modified_files),
            "completed_items": list(self.completed_items),
            "remaining_items": list(self.remaining_items),
            "verification_summary": self.verification_summary,
            "exact_selectors": [
                json_mapping(
                    item,
                    "resume_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                )
                for item in self.exact_selectors
            ],
            "mode_instance_ids": list(self.mode_instance_ids),
            "application_cursor_ids": list(self.application_cursor_ids),
            "blockers": list(self.blockers),
            "next_steps": list(self.next_steps),
            "recheck_conditions": list(self.recheck_conditions),
            "pinned": self.pinned,
            "expires_at": self.expires_at,
            "created_at": self.created_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ResumeReceipt":
        data = require_mapping(value, "resume_receipt")
        require_exact_fields(
            data,
            {
                "schema",
                "receipt_id",
                "task_id",
                "task_generation",
                "aggregate_revision",
                "goal_summary",
                "task_phase",
                "workspace_id",
                "branch_ref",
                "head_ref",
                "modified_files",
                "completed_items",
                "remaining_items",
                "verification_summary",
                "exact_selectors",
                "mode_instance_ids",
                "application_cursor_ids",
                "blockers",
                "next_steps",
                "recheck_conditions",
                "pinned",
                "expires_at",
                "created_at",
            },
            "resume_receipt",
        )
        if data["schema"] != RESUME_RECEIPT_SCHEMA:
            raise AssistDomainError("resume_receipt_schema_invalid")
        selectors = data["exact_selectors"]
        if isinstance(selectors, (str, bytes)) or not isinstance(selectors, (list, tuple)):
            raise AssistDomainError("resume_exact_selectors_array_required")
        return cls(
            receipt_id=opaque_id(data["receipt_id"], "receipt_id"),
            task_id=opaque_id(data["task_id"], "task_id"),
            task_generation=positive_int(data["task_generation"], "task_generation"),
            aggregate_revision=positive_int(
                data["aggregate_revision"], "aggregate_revision"
            ),
            goal_summary=bounded_text(
                data["goal_summary"], "resume_goal_summary", maximum=2000, required=True
            ),
            task_phase=bounded_token(data["task_phase"], "task_phase"),
            workspace_id=workspace_identifier(data["workspace_id"]),
            branch_ref=bounded_text(data["branch_ref"], "branch_ref", maximum=512),
            head_ref=bounded_text(data["head_ref"], "head_ref", maximum=512),
            modified_files=string_tuple(
                data["modified_files"],
                "resume_modified_files",
                maximum_items=256,
                item_maximum=1024,
            ),
            completed_items=string_tuple(
                data["completed_items"],
                "resume_completed_items",
                maximum_items=128,
                item_maximum=1000,
            ),
            remaining_items=string_tuple(
                data["remaining_items"],
                "resume_remaining_items",
                maximum_items=128,
                item_maximum=1000,
            ),
            verification_summary=bounded_text(
                data["verification_summary"],
                "verification_summary",
                maximum=4000,
            ),
            exact_selectors=tuple(
                json_mapping(
                    item,
                    "resume_exact_selector",
                    max_bytes=32_000,
                    allow_empty=False,
                )
                for item in selectors
            ),
            mode_instance_ids=string_tuple(
                data["mode_instance_ids"],
                "resume_mode_instance_ids",
                maximum_items=128,
            ),
            application_cursor_ids=string_tuple(
                data["application_cursor_ids"],
                "resume_application_cursor_ids",
                maximum_items=128,
            ),
            blockers=string_tuple(
                data["blockers"],
                "resume_blockers",
                maximum_items=64,
                item_maximum=1000,
            ),
            next_steps=string_tuple(
                data["next_steps"],
                "resume_next_steps",
                maximum_items=64,
                item_maximum=1000,
            ),
            recheck_conditions=string_tuple(
                data["recheck_conditions"],
                "resume_recheck_conditions",
                maximum_items=64,
                item_maximum=512,
            ),
            pinned=boolean(data["pinned"], "resume_pinned"),
            expires_at=timestamp(data["expires_at"], "expires_at"),
            created_at=timestamp(data["created_at"], "created_at"),
        )


TaskReceipt: TypeAlias = UsageReceipt | ResumeReceipt


def task_receipt_from_dict(value: Mapping[str, Any]) -> TaskReceipt:
    schema = value.get("schema")
    if schema == USAGE_RECEIPT_SCHEMA:
        return UsageReceipt.from_dict(value)
    if schema == RESUME_RECEIPT_SCHEMA:
        return ResumeReceipt.from_dict(value)
    raise AssistDomainError("task_receipt_schema_invalid")


def _validate_task_receipt_identity(
    receipt_id: str,
    task_id: str,
    task_generation: int,
    aggregate_revision: int,
    created_at: str,
) -> None:
    opaque_id(receipt_id, "receipt_id")
    opaque_id(task_id, "task_id")
    positive_int(task_generation, "task_generation")
    positive_int(aggregate_revision, "aggregate_revision")
    timestamp(created_at, "created_at")


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


__all__ = [
    "RESUME_RECEIPT_SCHEMA",
    "USAGE_RECEIPT_SCHEMA",
    "MutationSummary",
    "ResumeReceipt",
    "TaskReceipt",
    "UsageReceipt",
    "task_receipt_from_dict",
]
