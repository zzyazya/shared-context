from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping

from ._validation import (
    AssistDomainError,
    boolean,
    bounded_text,
    bounded_token,
    require_exact_fields,
    require_mapping,
    sha256_digest,
)
from .attention_policy import NOTICE_KINDS, REQUIRED_NOTICE_KINDS


NOTIFICATION_DECISION_SCHEMA = "assist_notification_decision.v1"
NOTIFICATION_DELIVERIES = frozenset({"none", "deliver", "suppressed"})
MAX_NOTIFICATION_ITEMS = 16


@dataclass(frozen=True)
class NotificationOpportunity:
    """One typed opportunity considered by the task-local attention policy.

    ``notice_key`` is the exact semantic identity used for deduplication.  The
    kind, rather than a free-form error string, declares whether the signal is
    mandatory.  Adapters and completion policy construct these objects at the
    point where they still understand the underlying authority result.
    """

    notice_key: str
    notice_kind: str
    message: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "notice_key",
            sha256_digest(self.notice_key, "notification_notice_key"),
        )
        kind = bounded_token(self.notice_kind, "notification_notice_kind")
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("notification_notice_kind_invalid")
        object.__setattr__(self, "notice_kind", kind)
        object.__setattr__(
            self,
            "message",
            bounded_text(
                self.message,
                "notification_opportunity_message",
                maximum=2000,
                required=True,
            ),
        )

    @property
    def required(self) -> bool:
        return self.notice_kind in REQUIRED_NOTICE_KINDS


@dataclass(frozen=True)
class NotificationNoticeItem:
    notice_key: str
    notice_kind: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "notice_key",
            sha256_digest(self.notice_key, "notification_notice_key"),
        )
        kind = bounded_token(self.notice_kind, "notification_notice_kind")
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("notification_notice_kind_invalid")
        object.__setattr__(self, "notice_kind", kind)

    def to_dict(self) -> dict[str, str]:
        return {
            "notice_key": self.notice_key,
            "notice_kind": self.notice_kind,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "NotificationNoticeItem":
        data = require_mapping(value, "notification_notice_item")
        require_exact_fields(
            data,
            {"notice_key", "notice_kind"},
            "notification_notice_item",
        )
        return cls(
            notice_key=data["notice_key"],
            notice_kind=data["notice_kind"],
        )


@dataclass(frozen=True)
class NotificationDecision:
    delivery: str
    required: bool
    reason: str
    message: str
    notice_items: tuple[NotificationNoticeItem, ...]

    @property
    def schema(self) -> str:
        return NOTIFICATION_DECISION_SCHEMA

    def __post_init__(self) -> None:
        delivery = bounded_token(
            self.delivery,
            "notification_delivery",
        )
        if delivery not in NOTIFICATION_DELIVERIES:
            raise AssistDomainError("notification_delivery_invalid")
        object.__setattr__(self, "delivery", delivery)
        required = boolean(self.required, "notification_required")
        object.__setattr__(self, "required", required)
        object.__setattr__(
            self,
            "reason",
            bounded_token(self.reason, "notification_reason"),
        )
        message = bounded_text(
            self.message,
            "notification_message",
            maximum=4000,
        )
        object.__setattr__(self, "message", message)
        if not isinstance(self.notice_items, (list, tuple)):
            raise AssistDomainError("notification_notice_items_array_required")
        items = tuple(self.notice_items)
        if len(items) > MAX_NOTIFICATION_ITEMS:
            raise AssistDomainError("notification_notice_items_too_many")
        if any(not isinstance(item, NotificationNoticeItem) for item in items):
            raise AssistDomainError("notification_notice_item_invalid")
        keys = [item.notice_key for item in items]
        if len(keys) != len(set(keys)):
            raise AssistDomainError("notification_notice_key_duplicate")
        object.__setattr__(self, "notice_items", items)

        if delivery == "none":
            if items or message or required:
                raise AssistDomainError("notification_none_field_matrix_invalid")
            return
        if not items:
            raise AssistDomainError("notification_notice_items_required")
        derived_required = any(
            item.notice_kind in REQUIRED_NOTICE_KINDS for item in items
        )
        if required != derived_required:
            raise AssistDomainError("notification_required_mismatch")
        if delivery == "deliver" and not message:
            raise AssistDomainError("notification_delivery_message_required")
        if delivery == "suppressed" and message:
            raise AssistDomainError("notification_suppressed_message_forbidden")

    @classmethod
    def none(cls, reason: str = "no_user_notification_needed") -> "NotificationDecision":
        return cls(
            delivery="none",
            required=False,
            reason=reason,
            message="",
            notice_items=(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": NOTIFICATION_DECISION_SCHEMA,
            "delivery": self.delivery,
            "required": self.required,
            "reason": self.reason,
            "message": self.message,
            "notice_items": [item.to_dict() for item in self.notice_items],
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "NotificationDecision":
        data = require_mapping(value, "notification_decision")
        require_exact_fields(
            data,
            {
                "schema",
                "delivery",
                "required",
                "reason",
                "message",
                "notice_items",
            },
            "notification_decision",
        )
        if data["schema"] != NOTIFICATION_DECISION_SCHEMA:
            raise AssistDomainError("notification_decision_schema_invalid")
        raw_items = data["notice_items"]
        if not isinstance(raw_items, (list, tuple)):
            raise AssistDomainError("notification_notice_items_array_required")
        return cls(
            delivery=data["delivery"],
            required=data["required"],
            reason=data["reason"],
            message=data["message"],
            notice_items=tuple(
                NotificationNoticeItem.from_dict(item) for item in raw_items
            ),
        )


__all__ = [
    "MAX_NOTIFICATION_ITEMS",
    "NOTIFICATION_DECISION_SCHEMA",
    "NOTIFICATION_DELIVERIES",
    "NotificationDecision",
    "NotificationNoticeItem",
    "NotificationOpportunity",
]
