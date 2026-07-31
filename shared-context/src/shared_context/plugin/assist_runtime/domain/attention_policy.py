from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Mapping

from ._validation import (
    AssistDomainError,
    bounded_text,
    bounded_token,
    nonnegative_int,
    require_exact_fields,
    require_mapping,
    sha256_digest,
    string_tuple,
)
from .ledger import timestamp


ATTENTION_POLICY_SCHEMA = "assist_task_attention_policy.v1"
DELIVERY_MODES = frozenset({"standard", "critical_only", "allowlist"})
SUPPRESSIBLE_NOTICE_KINDS = frozenset(
    {
        "project_context_delta",
        "design_delta",
        "professional_lens",
        "work_delta",
        "general_context_suggestion",
    }
)
REQUIRED_NOTICE_KINDS = frozenset(
    {
        "authority_conflict",
        "permission_boundary",
        "safety_boundary",
        "completion_gate",
    }
)
NOTICE_KINDS = SUPPRESSIBLE_NOTICE_KINDS | REQUIRED_NOTICE_KINDS
NOTICE_STATES = frozenset({"delivered", "dismissed"})
MAX_NOTICE_RECORDS = 512
MAX_CADENCE_INTERVAL = 8


@dataclass(frozen=True)
class AttentionNoticeRecord:
    notice_key: str
    notice_kind: str
    state: str
    delivered_at: str
    dismissed_at: str

    def __post_init__(self) -> None:
        object.__setattr__(
            self,
            "notice_key",
            sha256_digest(self.notice_key, "attention_notice_key"),
        )
        kind = bounded_token(self.notice_kind, "attention_notice_kind")
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("attention_notice_kind_invalid")
        object.__setattr__(self, "notice_kind", kind)
        state = bounded_token(self.state, "attention_notice_state")
        if state not in NOTICE_STATES:
            raise AssistDomainError("attention_notice_state_invalid")
        object.__setattr__(self, "state", state)
        delivered_at = timestamp(
            self.delivered_at,
            "attention_notice_delivered_at",
        )
        object.__setattr__(self, "delivered_at", delivered_at)
        dismissed_at = bounded_text(
            self.dismissed_at,
            "attention_notice_dismissed_at",
            maximum=64,
        )
        if dismissed_at:
            dismissed_at = timestamp(
                dismissed_at,
                "attention_notice_dismissed_at",
            )
            if _instant(dismissed_at) < _instant(delivered_at):
                raise AssistDomainError(
                    "attention_notice_dismissed_before_delivery"
                )
        if kind in REQUIRED_NOTICE_KINDS and (
            state == "dismissed" or dismissed_at
        ):
            raise AssistDomainError(
                "attention_required_notice_dismissal_forbidden"
            )
        if state == "dismissed" and not dismissed_at:
            raise AssistDomainError("attention_notice_dismissed_at_required")
        if state == "delivered" and dismissed_at:
            raise AssistDomainError(
                "attention_notice_delivered_dismissed_at_forbidden"
            )
        object.__setattr__(self, "dismissed_at", dismissed_at)

    def to_dict(self) -> dict[str, Any]:
        return {
            "notice_key": self.notice_key,
            "kind": self.notice_kind,
            "state": self.state,
            "delivered_at": self.delivered_at,
            "dismissed_at": self.dismissed_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AttentionNoticeRecord":
        data = require_mapping(value, "attention_notice_record")
        require_exact_fields(
            data,
            {
                "notice_key",
                "kind",
                "state",
                "delivered_at",
                "dismissed_at",
            },
            "attention_notice_record",
        )
        return cls(
            notice_key=sha256_digest(
                data["notice_key"],
                "attention_notice_key",
            ),
            notice_kind=bounded_token(
                data["kind"],
                "attention_notice_kind",
            ),
            state=bounded_token(
                data["state"],
                "attention_notice_state",
            ),
            delivered_at=timestamp(
                data["delivered_at"],
                "attention_notice_delivered_at",
            ),
            dismissed_at=bounded_text(
                data["dismissed_at"],
                "attention_notice_dismissed_at",
                maximum=64,
            ),
        )


@dataclass(frozen=True)
class AttentionCadenceCounter:
    notice_kind: str
    opportunity_count: int

    def __post_init__(self) -> None:
        kind = bounded_token(
            self.notice_kind,
            "attention_cadence_notice_kind",
        )
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("attention_cadence_notice_kind_invalid")
        object.__setattr__(self, "notice_kind", kind)
        object.__setattr__(
            self,
            "opportunity_count",
            nonnegative_int(
                self.opportunity_count,
                "attention_cadence_opportunity_count",
            ),
        )


@dataclass(frozen=True)
class TaskAttentionPolicy:
    delivery_mode: str
    allowed_notice_kinds: tuple[str, ...]
    notice_records: tuple[AttentionNoticeRecord, ...]
    cadence_counters: tuple[AttentionCadenceCounter, ...]

    @property
    def schema(self) -> str:
        return ATTENTION_POLICY_SCHEMA

    def __post_init__(self) -> None:
        mode = bounded_token(self.delivery_mode, "attention_delivery_mode")
        if mode not in DELIVERY_MODES:
            raise AssistDomainError("attention_delivery_mode_invalid")
        object.__setattr__(self, "delivery_mode", mode)

        allowed = string_tuple(
            self.allowed_notice_kinds,
            "attention_allowed_notice_kinds",
            maximum_items=len(SUPPRESSIBLE_NOTICE_KINDS),
            item_maximum=64,
        )
        if not set(allowed).issubset(SUPPRESSIBLE_NOTICE_KINDS):
            raise AssistDomainError("attention_allowed_notice_kind_invalid")
        if mode == "allowlist" and not allowed:
            raise AssistDomainError("attention_allowlist_notice_kind_required")
        if mode != "allowlist" and allowed:
            raise AssistDomainError(
                "attention_allowed_notice_kinds_require_allowlist"
            )
        object.__setattr__(self, "allowed_notice_kinds", tuple(sorted(allowed)))

        if not isinstance(self.notice_records, (list, tuple)):
            raise AssistDomainError("attention_notice_records_array_required")
        records = tuple(self.notice_records)
        if len(records) > MAX_NOTICE_RECORDS:
            raise AssistDomainError("attention_notice_records_too_many")
        if any(not isinstance(item, AttentionNoticeRecord) for item in records):
            raise AssistDomainError("attention_notice_record_invalid")
        keys = [item.notice_key for item in records]
        if len(keys) != len(set(keys)):
            raise AssistDomainError("attention_notice_key_duplicate")
        object.__setattr__(self, "notice_records", records)

        if not isinstance(self.cadence_counters, (list, tuple)):
            raise AssistDomainError("attention_cadence_counters_array_required")
        counters = tuple(self.cadence_counters)
        if any(not isinstance(item, AttentionCadenceCounter) for item in counters):
            raise AssistDomainError("attention_cadence_counter_invalid")
        counter_kinds = [item.notice_kind for item in counters]
        if (
            len(counter_kinds) != len(set(counter_kinds))
            or set(counter_kinds) != NOTICE_KINDS
        ):
            raise AssistDomainError("attention_cadence_counter_set_invalid")
        object.__setattr__(
            self,
            "cadence_counters",
            tuple(sorted(counters, key=lambda item: item.notice_kind)),
        )
        current_counts = {
            kind: sum(
                1
                for item in records
                if item.notice_kind == kind and item.state == "dismissed"
            )
            for kind in SUPPRESSIBLE_NOTICE_KINDS
        }
        for item in counters:
            if (
                item.notice_kind in REQUIRED_NOTICE_KINDS
                and item.opportunity_count != 0
            ):
                raise AssistDomainError(
                    "attention_required_notice_cadence_forbidden"
                )
            if item.notice_kind in SUPPRESSIBLE_NOTICE_KINDS:
                interval = min(
                    MAX_CADENCE_INTERVAL,
                    2 ** current_counts[item.notice_kind],
                )
                if item.opportunity_count >= interval:
                    raise AssistDomainError(
                        "attention_cadence_counter_state_invalid"
                    )

    @classmethod
    def default(cls) -> "TaskAttentionPolicy":
        return cls(
            delivery_mode="standard",
            allowed_notice_kinds=(),
            notice_records=(),
            cadence_counters=_zero_counters(),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ATTENTION_POLICY_SCHEMA,
            "delivery_mode": self.delivery_mode,
            "allowed_notice_kinds": list(self.allowed_notice_kinds),
            "notice_records": [item.to_dict() for item in self.notice_records],
            "cadence_counters": {
                item.notice_kind: item.opportunity_count
                for item in self.cadence_counters
            },
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TaskAttentionPolicy":
        data = require_mapping(value, "task_attention_policy")
        require_exact_fields(
            data,
            {
                "schema",
                "delivery_mode",
                "allowed_notice_kinds",
                "notice_records",
                "cadence_counters",
            },
            "task_attention_policy",
        )
        if data["schema"] != ATTENTION_POLICY_SCHEMA:
            raise AssistDomainError("attention_policy_schema_invalid")
        raw_records = data["notice_records"]
        if isinstance(raw_records, (str, bytes)) or not isinstance(
            raw_records,
            (list, tuple),
        ):
            raise AssistDomainError("attention_notice_records_array_required")
        raw_counters = require_mapping(
            data["cadence_counters"],
            "attention_cadence_counters",
        )
        if set(raw_counters) != NOTICE_KINDS:
            raise AssistDomainError("attention_cadence_counter_set_invalid")
        return cls(
            delivery_mode=bounded_token(
                data["delivery_mode"],
                "attention_delivery_mode",
            ),
            allowed_notice_kinds=string_tuple(
                data["allowed_notice_kinds"],
                "attention_allowed_notice_kinds",
                maximum_items=len(SUPPRESSIBLE_NOTICE_KINDS),
                item_maximum=64,
            ),
            notice_records=tuple(
                AttentionNoticeRecord.from_dict(
                    require_mapping(item, "attention_notice_record")
                )
                for item in raw_records
            ),
            cadence_counters=tuple(
                AttentionCadenceCounter(
                    notice_kind=kind,
                    opportunity_count=nonnegative_int(
                        raw_counters[kind],
                        "attention_cadence_opportunity_count",
                    ),
                )
                for kind in sorted(NOTICE_KINDS)
            ),
        )

    def set_policy(
        self,
        delivery_mode: str,
        allowed_notice_kinds: tuple[str, ...] = (),
    ) -> "TaskAttentionPolicy":
        """Apply explicit user policy and restart cadence measurement."""

        return replace(
            self,
            delivery_mode=delivery_mode,
            allowed_notice_kinds=allowed_notice_kinds,
            cadence_counters=_zero_counters(),
        )

    def reset(self) -> "TaskAttentionPolicy":
        """Restore standard delivery without replaying historic notices."""

        records = tuple(
            replace(item, state="delivered", dismissed_at="")
            if item.state == "dismissed"
            else item
            for item in self.notice_records
        )
        return replace(
            self,
            delivery_mode="standard",
            allowed_notice_kinds=(),
            notice_records=records,
            cadence_counters=_zero_counters(),
        )

    def dismiss_notice(
        self,
        notice_key: str,
        *,
        dismissed_at: str,
    ) -> "TaskAttentionPolicy":
        key = sha256_digest(notice_key, "attention_notice_key")
        at = timestamp(dismissed_at, "attention_notice_dismissed_at")
        index, record = self._notice_record(key)
        if record is None or record.state != "delivered":
            raise AssistDomainError("attention_notice_not_delivered")
        if record.notice_kind not in SUPPRESSIBLE_NOTICE_KINDS:
            raise AssistDomainError("attention_required_notice_not_dismissible")
        if _instant(at) < _instant(record.delivered_at) or (
            record.dismissed_at
            and _instant(at) < _instant(record.dismissed_at)
        ):
            raise AssistDomainError("attention_notice_dismissed_at_regressed")
        records = list(self.notice_records)
        records[index] = replace(
            record,
            state="dismissed",
            dismissed_at=at,
        )
        return replace(
            self,
            notice_records=tuple(records),
            cadence_counters=self._set_counter(record.notice_kind, 0),
        )

    def restore_notice(self, notice_key: str) -> "TaskAttentionPolicy":
        key = sha256_digest(notice_key, "attention_notice_key")
        index, record = self._notice_record(key)
        if record is None or record.state != "dismissed":
            raise AssistDomainError("attention_notice_not_dismissed")
        if record.notice_kind not in SUPPRESSIBLE_NOTICE_KINDS:
            raise AssistDomainError("attention_required_notice_not_restorable")
        records = list(self.notice_records)
        # The retained notice_key prevents replay after the current dismissal
        # is cleared. The control request receipt carries feedback history.
        records[index] = replace(
            record,
            state="delivered",
            dismissed_at="",
        )
        return replace(
            self,
            notice_records=tuple(records),
            cadence_counters=self._set_counter(record.notice_kind, 0),
        )

    def evaluate_notification_opportunity(
        self,
        *,
        notice_key: str,
        notice_kind: str,
        observed_at: str,
    ) -> tuple["TaskAttentionPolicy", bool, str]:
        """Atomically evaluate and record one task-local notification chance."""

        key = sha256_digest(notice_key, "attention_notice_key")
        kind = bounded_token(notice_kind, "attention_notice_kind")
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("attention_notice_kind_invalid")
        at = timestamp(observed_at, "attention_notice_delivered_at")

        _index, existing = self._notice_record(key)
        if existing is not None:
            if existing.notice_kind != kind:
                raise AssistDomainError("attention_notice_key_kind_conflict")
            return (
                self,
                False,
                (
                    "notice_dismissed"
                    if existing.state == "dismissed"
                    else "notice_already_delivered"
                ),
            )

        if kind in SUPPRESSIBLE_NOTICE_KINDS:
            if self.delivery_mode == "critical_only":
                return self, False, "attention_mode_critical_only"
            if (
                self.delivery_mode == "allowlist"
                and kind not in self.allowed_notice_kinds
            ):
                return self, False, "attention_kind_not_allowed"

        if kind in REQUIRED_NOTICE_KINDS:
            current = self
            if len(current.notice_records) >= MAX_NOTICE_RECORDS:
                # Mandatory boundaries may never be muted by a full history.
                # Evict one oldest record to preserve the hard 512-item bound;
                # exact-key deduplication above still prevents repeat notices
                # while that identity remains in the bounded task history.
                eviction_index = next(
                    (
                        index
                        for index, item in enumerate(current.notice_records)
                        if item.notice_kind in SUPPRESSIBLE_NOTICE_KINDS
                    ),
                    0,
                )
                current = replace(
                    current,
                    notice_records=tuple(
                        item
                        for index, item in enumerate(current.notice_records)
                        if index != eviction_index
                    ),
                )
            return (
                current._record_delivery(key, kind, at),
                True,
                "required_notice_delivered",
            )

        if len(self.notice_records) >= MAX_NOTICE_RECORDS:
            return self, False, "attention_notice_capacity_exhausted"

        interval = self.cadence_interval(kind)
        opportunity_count = self.cadence_counter(kind) + 1
        if opportunity_count < interval:
            return (
                replace(
                    self,
                    cadence_counters=self._set_counter(
                        kind,
                        opportunity_count,
                    ),
                ),
                False,
                "attention_cadence_throttled",
            )
        delivered = self._record_delivery(key, kind, at)
        return delivered, True, "notice_delivered"

    def record_notification_opportunity(
        self,
        *,
        notice_key: str,
        notice_kind: str,
        observed_at: str,
    ) -> tuple["TaskAttentionPolicy", bool, str]:
        return self.evaluate_notification_opportunity(
            notice_key=notice_key,
            notice_kind=notice_kind,
            observed_at=observed_at,
        )

    def dismissed_count(self, notice_kind: str) -> int:
        kind = bounded_token(notice_kind, "attention_notice_kind")
        if kind not in SUPPRESSIBLE_NOTICE_KINDS:
            raise AssistDomainError("attention_cadence_notice_kind_invalid")
        return sum(
            1
            for item in self.notice_records
            if item.notice_kind == kind and item.state == "dismissed"
        )

    def cadence_interval(self, notice_kind: str) -> int:
        count = self.dismissed_count(notice_kind)
        return min(MAX_CADENCE_INTERVAL, 2**count)

    def cadence_counter(self, notice_kind: str) -> int:
        kind = bounded_token(notice_kind, "attention_notice_kind")
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("attention_cadence_notice_kind_invalid")
        for item in self.cadence_counters:
            if item.notice_kind == kind:
                return item.opportunity_count
        raise AssistDomainError("attention_cadence_notice_kind_invalid")

    def _notice_record(
        self,
        notice_key: str,
    ) -> tuple[int, AttentionNoticeRecord | None]:
        for index, item in enumerate(self.notice_records):
            if item.notice_key == notice_key:
                return index, item
        return -1, None

    def _set_counter(
        self,
        notice_kind: str,
        opportunity_count: int,
    ) -> tuple[AttentionCadenceCounter, ...]:
        kind = bounded_token(notice_kind, "attention_notice_kind")
        count = nonnegative_int(
            opportunity_count,
            "attention_cadence_opportunity_count",
        )
        if kind not in NOTICE_KINDS:
            raise AssistDomainError("attention_cadence_notice_kind_invalid")
        return tuple(
            replace(item, opportunity_count=count)
            if item.notice_kind == kind
            else item
            for item in self.cadence_counters
        )

    def _record_delivery(
        self,
        notice_key: str,
        notice_kind: str,
        delivered_at: str,
    ) -> "TaskAttentionPolicy":
        record = AttentionNoticeRecord(
            notice_key=notice_key,
            notice_kind=notice_kind,
            state="delivered",
            delivered_at=delivered_at,
            dismissed_at="",
        )
        counters = (
            self._set_counter(notice_kind, 0)
            if notice_kind in SUPPRESSIBLE_NOTICE_KINDS
            else self.cadence_counters
        )
        return replace(
            self,
            notice_records=(*self.notice_records, record),
            cadence_counters=counters,
        )


def _zero_counters() -> tuple[AttentionCadenceCounter, ...]:
    return tuple(
        AttentionCadenceCounter(kind, 0)
        for kind in sorted(NOTICE_KINDS)
    )


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


__all__ = [
    "ATTENTION_POLICY_SCHEMA",
    "DELIVERY_MODES",
    "MAX_CADENCE_INTERVAL",
    "MAX_NOTICE_RECORDS",
    "NOTICE_KINDS",
    "NOTICE_STATES",
    "REQUIRED_NOTICE_KINDS",
    "SUPPRESSIBLE_NOTICE_KINDS",
    "AttentionCadenceCounter",
    "AttentionNoticeRecord",
    "TaskAttentionPolicy",
]
