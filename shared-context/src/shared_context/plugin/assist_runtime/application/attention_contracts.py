from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ..domain._validation import (
    AssistDomainError,
    bounded_token,
    opaque_id,
    positive_int,
    require_exact_fields,
    require_mapping,
    sha256_digest,
    string_tuple,
)
from ..domain.attention_policy import (
    ATTENTION_POLICY_SCHEMA,
    DELIVERY_MODES,
    SUPPRESSIBLE_NOTICE_KINDS,
    TaskAttentionPolicy,
)
from ..domain.ledger import timestamp


ATTENTION_COMMAND_SCHEMA = "assist_task_attention_command.v1"
ATTENTION_COMMAND_OPERATIONS = frozenset(
    {"set_policy", "dismiss_notice", "restore_notice", "reset"}
)
ATTENTION_CONTROL_SOURCES = frozenset({"explicit_user_request"})


@dataclass(frozen=True)
class TaskAttentionCommand:
    schema: str
    request_id: str
    task_id: str
    task_generation: int
    expected_task_revision: int
    directive_nonce: str
    operation: str
    delivery_mode: str
    allowed_notice_kinds: tuple[str, ...]
    notice_key: str
    control_source: str
    control_evidence_ref: str

    def __post_init__(self) -> None:
        if self.schema != ATTENTION_COMMAND_SCHEMA:
            raise AssistDomainError("attention_command_schema_invalid")
        object.__setattr__(
            self,
            "request_id",
            opaque_id(self.request_id, "attention_request_id"),
        )
        object.__setattr__(
            self,
            "task_id",
            opaque_id(self.task_id, "attention_task_id"),
        )
        object.__setattr__(
            self,
            "task_generation",
            positive_int(self.task_generation, "attention_task_generation"),
        )
        object.__setattr__(
            self,
            "expected_task_revision",
            positive_int(
                self.expected_task_revision,
                "attention_expected_task_revision",
            ),
        )
        object.__setattr__(
            self,
            "directive_nonce",
            opaque_id(self.directive_nonce, "attention_directive_nonce"),
        )
        operation = bounded_token(
            self.operation,
            "attention_command_operation",
        )
        if operation not in ATTENTION_COMMAND_OPERATIONS:
            raise AssistDomainError("attention_command_operation_invalid")
        object.__setattr__(self, "operation", operation)
        mode = bounded_token(
            self.delivery_mode,
            "attention_command_delivery_mode",
            required=False,
        )
        if mode and mode not in DELIVERY_MODES:
            raise AssistDomainError("attention_command_delivery_mode_invalid")
        object.__setattr__(self, "delivery_mode", mode)
        allowed = string_tuple(
            self.allowed_notice_kinds,
            "attention_command_allowed_notice_kinds",
            maximum_items=len(SUPPRESSIBLE_NOTICE_KINDS),
            item_maximum=64,
        )
        if not set(allowed).issubset(SUPPRESSIBLE_NOTICE_KINDS):
            raise AssistDomainError(
                "attention_command_allowed_notice_kind_invalid"
            )
        object.__setattr__(
            self,
            "allowed_notice_kinds",
            tuple(sorted(allowed)),
        )
        object.__setattr__(
            self,
            "notice_key",
            sha256_digest(
                self.notice_key,
                "attention_command_notice_key",
                required=False,
            ),
        )
        source = bounded_token(
            self.control_source,
            "attention_control_source",
        )
        if source not in ATTENTION_CONTROL_SOURCES:
            raise AssistDomainError("attention_control_source_invalid")
        object.__setattr__(self, "control_source", source)
        object.__setattr__(
            self,
            "control_evidence_ref",
            opaque_id(
                self.control_evidence_ref,
                "attention_control_evidence_ref",
            ),
        )
        self._validate_operation_fields()

    def _validate_operation_fields(self) -> None:
        if self.operation == "set_policy":
            if not self.delivery_mode or self.notice_key:
                raise AssistDomainError(
                    "attention_set_policy_field_matrix_invalid"
                )
            if self.delivery_mode == "allowlist":
                if not self.allowed_notice_kinds:
                    raise AssistDomainError(
                        "attention_set_policy_allowlist_required"
                    )
            elif self.allowed_notice_kinds:
                raise AssistDomainError(
                    "attention_set_policy_allowed_kinds_invalid"
                )
            return
        if self.operation in {"dismiss_notice", "restore_notice"}:
            if (
                self.delivery_mode
                or self.allowed_notice_kinds
                or not self.notice_key
            ):
                raise AssistDomainError(
                    f"attention_{self.operation}_field_matrix_invalid"
                )
            return
        if (
            self.delivery_mode
            or self.allowed_notice_kinds
            or self.notice_key
        ):
            raise AssistDomainError("attention_reset_field_matrix_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ATTENTION_COMMAND_SCHEMA,
            "request_id": self.request_id,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "expected_task_revision": self.expected_task_revision,
            "directive_nonce": self.directive_nonce,
            "operation": self.operation,
            "delivery_mode": self.delivery_mode,
            "allowed_notice_kinds": list(self.allowed_notice_kinds),
            "notice_key": self.notice_key,
            "control_source": self.control_source,
            "control_evidence_ref": self.control_evidence_ref,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TaskAttentionCommand":
        data = require_mapping(value, "task_attention_command")
        require_exact_fields(
            data,
            {
                "schema",
                "request_id",
                "task_id",
                "task_generation",
                "expected_task_revision",
                "directive_nonce",
                "operation",
                "delivery_mode",
                "allowed_notice_kinds",
                "notice_key",
                "control_source",
                "control_evidence_ref",
            },
            "task_attention_command",
        )
        return cls(
            schema=data["schema"],
            request_id=data["request_id"],
            task_id=data["task_id"],
            task_generation=data["task_generation"],
            expected_task_revision=data["expected_task_revision"],
            directive_nonce=data["directive_nonce"],
            operation=data["operation"],
            delivery_mode=data["delivery_mode"],
            allowed_notice_kinds=string_tuple(
                data["allowed_notice_kinds"],
                "attention_command_allowed_notice_kinds",
                maximum_items=len(SUPPRESSIBLE_NOTICE_KINDS),
                item_maximum=64,
            ),
            notice_key=data["notice_key"],
            control_source=data["control_source"],
            control_evidence_ref=data["control_evidence_ref"],
        )

    def apply(
        self,
        policy: TaskAttentionPolicy,
        *,
        changed_at: str,
    ) -> TaskAttentionPolicy:
        if not isinstance(policy, TaskAttentionPolicy):
            raise AssistDomainError("attention_policy_required")
        timestamp(changed_at, "attention_control_changed_at")
        if self.operation == "set_policy":
            return policy.set_policy(
                self.delivery_mode,
                self.allowed_notice_kinds,
            )
        if self.operation == "dismiss_notice":
            return policy.dismiss_notice(
                self.notice_key,
                dismissed_at=changed_at,
            )
        if self.operation == "restore_notice":
            return policy.restore_notice(self.notice_key)
        return policy.reset()


__all__ = [
    "ATTENTION_COMMAND_OPERATIONS",
    "ATTENTION_COMMAND_SCHEMA",
    "ATTENTION_CONTROL_SOURCES",
    "ATTENTION_POLICY_SCHEMA",
    "TaskAttentionCommand",
]
