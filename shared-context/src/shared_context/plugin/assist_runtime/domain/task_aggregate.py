from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import datetime
from typing import Any, Mapping

from shared_context.contracts.utils import make_id

from ._validation import (
    AssistDomainError,
    boolean,
    bounded_token,
    nonnegative_int,
    opaque_id,
    positive_int,
    public_project_id,
    require_exact_fields,
    require_mapping,
    sha256_digest,
    workspace_identifier,
)
from .application_cursor import (
    ApplicationCursor,
    PublicWorkPulseCursorPayload,
    VerificationSweepCursorPayload,
)
from .attention_policy import TaskAttentionPolicy
from .evidence_binding import ContextLease
from .ledger import timestamp
from .mode_instance import (
    ModeInstance,
    ProfessionalLensModePayload,
    ProjectContextGuardModePayload,
    professional_lens_identity,
)


ASSIST_TICKET_SCHEMA = "assist_ticket.v1"
ASSIST_TASK_AGGREGATE_SCHEMA = "assist_task_aggregate.v8"
ADAPTER_FAILURE_INVALIDATION_PREFIX = "adapter_failure:"
TASK_STATUSES = frozenset({"active", "resumable", "closed"})
PENDING_CHECKPOINTS = frozenset({"", "plan", "replan", "verify"})
TASK_PHASES = frozenset(
    {
        "unknown",
        "understand",
        "plan",
        "implement",
        "debug",
        "review",
        "verify",
        "handoff",
        "resume",
        "complete",
    }
)
_TASK_STATUS_TRANSITIONS = {
    "active": frozenset({"active", "resumable", "closed"}),
    "resumable": frozenset({"resumable", "active", "closed"}),
    "closed": frozenset({"closed"}),
}
_MODE_EVIDENCE_ROUTES = {
    "project_context_guard": (
        "project_context.v1",
        "project_context_assets",
    ),
    "professional_lens": (
        "user_professional_lens.v1",
        "user_distillation",
    ),
}


@dataclass(frozen=True)
class AssistTicket:
    task_id: str
    task_generation: int
    expected_task_revision: int
    directive_nonce: str
    checkpoint_required: bool

    @property
    def assist_ticket_schema(self) -> str:
        return ASSIST_TICKET_SCHEMA

    def __post_init__(self) -> None:
        opaque_id(self.task_id, "task_id")
        positive_int(self.task_generation, "task_generation")
        positive_int(self.expected_task_revision, "expected_task_revision")
        opaque_id(self.directive_nonce, "directive_nonce")
        boolean(self.checkpoint_required, "checkpoint_required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "assist_ticket_schema": ASSIST_TICKET_SCHEMA,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "expected_task_revision": self.expected_task_revision,
            "directive_nonce": self.directive_nonce,
            "checkpoint_required": self.checkpoint_required,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AssistTicket":
        data = require_mapping(value, "assist_ticket")
        require_exact_fields(
            data,
            {
                "assist_ticket_schema",
                "task_id",
                "task_generation",
                "expected_task_revision",
                "directive_nonce",
                "checkpoint_required",
            },
            "assist_ticket",
        )
        if data["assist_ticket_schema"] != ASSIST_TICKET_SCHEMA:
            raise AssistDomainError("assist_ticket_schema_invalid")
        return cls(
            task_id=opaque_id(data["task_id"], "task_id"),
            task_generation=positive_int(data["task_generation"], "task_generation"),
            expected_task_revision=positive_int(
                data["expected_task_revision"], "expected_task_revision"
            ),
            directive_nonce=opaque_id(data["directive_nonce"], "directive_nonce"),
            checkpoint_required=boolean(
                data["checkpoint_required"], "checkpoint_required"
            ),
        )


@dataclass(frozen=True)
class AssistTaskAggregate:
    task_id: str
    task_generation: int
    task_revision: int
    agent_name: str
    session_ref: str
    window_ref: str
    workspace_id: str
    workspace_path_fingerprint: str
    project_id: str
    task_phase: str
    intent_fingerprint: str
    entity_fingerprint: str
    context_lease: ContextLease
    mode_instances: tuple[ModeInstance, ...]
    application_cursors: tuple[ApplicationCursor, ...]
    attention_policy: TaskAttentionPolicy
    ledger_watermark: int
    pending_checkpoint: str
    status: str
    created_at: str
    updated_at: str

    @property
    def schema(self) -> str:
        return ASSIST_TASK_AGGREGATE_SCHEMA

    def __post_init__(self) -> None:
        opaque_id(self.task_id, "task_id")
        positive_int(self.task_generation, "task_generation")
        positive_int(self.task_revision, "task_revision")
        bounded_token(self.agent_name, "agent_name")
        opaque_id(self.session_ref, "session_ref")
        opaque_id(self.window_ref, "window_ref")
        workspace_identifier(self.workspace_id)
        sha256_digest(
            self.workspace_path_fingerprint,
            "workspace_path_fingerprint",
        )
        public_project_id(self.project_id, required=False)
        if self.task_phase not in TASK_PHASES:
            raise AssistDomainError("task_phase_invalid")
        sha256_digest(self.intent_fingerprint, "intent_fingerprint", required=False)
        sha256_digest(self.entity_fingerprint, "entity_fingerprint", required=False)
        if not isinstance(self.context_lease, ContextLease):
            raise AssistDomainError("context_lease_invalid")
        if any(not isinstance(item, ModeInstance) for item in self.mode_instances):
            raise AssistDomainError("mode_instance_invalid")
        if any(
            not isinstance(item, ApplicationCursor)
            for item in self.application_cursors
        ):
            raise AssistDomainError("application_cursor_invalid")
        if not isinstance(self.attention_policy, TaskAttentionPolicy):
            raise AssistDomainError("attention_policy_invalid")
        _require_unique_ids(
            (item.mode_instance_id for item in self.mode_instances),
            "mode_instance_duplicate",
        )
        _require_unique_ids(
            (
                (
                    (
                        "professional_lens",
                        *professional_lens_identity(
                            item.payload.subject_user_id,
                            item.payload.focus_identity,
                        ),
                    )
                    if isinstance(item.payload, ProfessionalLensModePayload)
                    else (
                        "project_context_guard",
                        item.payload.workspace_id,
                    )
                )
                for item in self.mode_instances
                if item.state != "closed"
            ),
            "mode_semantic_identity_duplicate",
        )
        _require_unique_ids(
            (item.cursor_id for item in self.application_cursors),
            "application_cursor_duplicate",
        )
        nonnegative_int(self.ledger_watermark, "ledger_watermark")
        if self.pending_checkpoint not in PENDING_CHECKPOINTS:
            raise AssistDomainError("pending_checkpoint_invalid")
        if self.status not in TASK_STATUSES:
            raise AssistDomainError("task_status_invalid")
        created = timestamp(self.created_at, "created_at")
        updated = timestamp(self.updated_at, "updated_at")
        if _instant(updated) < _instant(created):
            raise AssistDomainError("task_updated_before_created")
        self._validate_references()
        self._validate_terminal_state()

    @classmethod
    def new(
        cls,
        *,
        agent_name: str,
        session_ref: str,
        window_ref: str,
        workspace_id: str,
        workspace_path_fingerprint: str,
        now: str,
        project_id: str = "",
        task_id: str = "",
        task_generation: int = 1,
        task_phase: str = "unknown",
        intent_fingerprint: str = "",
        entity_fingerprint: str = "",
        context_lease: ContextLease | None = None,
        attention_policy: TaskAttentionPolicy | None = None,
        pending_checkpoint: str = "plan",
    ) -> "AssistTaskAggregate":
        actual_task_id = task_id or make_id("task")
        lease = context_lease or ContextLease.empty(make_id("lease"))
        return cls(
            task_id=actual_task_id,
            task_generation=task_generation,
            task_revision=1,
            agent_name=agent_name,
            session_ref=session_ref,
            window_ref=window_ref,
            workspace_id=workspace_id,
            workspace_path_fingerprint=workspace_path_fingerprint,
            project_id=project_id,
            task_phase=task_phase,
            intent_fingerprint=intent_fingerprint,
            entity_fingerprint=entity_fingerprint,
            context_lease=lease,
            mode_instances=(),
            application_cursors=(),
            attention_policy=(attention_policy or TaskAttentionPolicy.default()),
            ledger_watermark=0,
            pending_checkpoint=pending_checkpoint,
            status="active",
            created_at=now,
            updated_at=now,
        )

    def ticket(
        self,
        *,
        directive_nonce: str,
        checkpoint_required: bool,
    ) -> AssistTicket:
        return AssistTicket(
            task_id=self.task_id,
            task_generation=self.task_generation,
            expected_task_revision=self.task_revision,
            directive_nonce=directive_nonce,
            checkpoint_required=checkpoint_required,
        )

    def evolve(
        self,
        *,
        updated_at: str,
        task_phase: str | None = None,
        intent_fingerprint: str | None = None,
        entity_fingerprint: str | None = None,
        project_id: str | None = None,
        context_lease: ContextLease | None = None,
        mode_instances: tuple[ModeInstance, ...] | None = None,
        application_cursors: tuple[ApplicationCursor, ...] | None = None,
        attention_policy: TaskAttentionPolicy | None = None,
        ledger_watermark: int | None = None,
        pending_checkpoint: str | None = None,
        status: str | None = None,
    ) -> "AssistTaskAggregate":
        candidate = replace(
            self,
            task_revision=self.task_revision + 1,
            task_phase=self.task_phase if task_phase is None else task_phase,
            intent_fingerprint=(
                self.intent_fingerprint
                if intent_fingerprint is None
                else intent_fingerprint
            ),
            entity_fingerprint=(
                self.entity_fingerprint
                if entity_fingerprint is None
                else entity_fingerprint
            ),
            project_id=self.project_id if project_id is None else project_id,
            context_lease=self.context_lease if context_lease is None else context_lease,
            mode_instances=(
                self.mode_instances if mode_instances is None else mode_instances
            ),
            application_cursors=(
                self.application_cursors
                if application_cursors is None
                else application_cursors
            ),
            attention_policy=(
                self.attention_policy
                if attention_policy is None
                else attention_policy
            ),
            ledger_watermark=(
                self.ledger_watermark
                if ledger_watermark is None
                else ledger_watermark
            ),
            pending_checkpoint=(
                self.pending_checkpoint
                if pending_checkpoint is None
                else pending_checkpoint
            ),
            status=self.status if status is None else status,
            updated_at=updated_at,
        )
        self.validate_successor(candidate)
        return candidate

    def mark_dirty(
        self,
        invalidation_keys: tuple[str, ...],
        *,
        updated_at: str,
    ) -> "AssistTaskAggregate":
        dirty_keys = set(invalidation_keys)
        if not dirty_keys or any(not item for item in dirty_keys):
            raise AssistDomainError("dirty_invalidation_keys_required")
        failed_route_scopes = {
            item.removeprefix(ADAPTER_FAILURE_INVALIDATION_PREFIX)
            for item in dirty_keys
            if isinstance(item, str)
            and item.startswith(ADAPTER_FAILURE_INVALIDATION_PREFIX)
            and item.removeprefix(ADAPTER_FAILURE_INVALIDATION_PREFIX)
        }
        ordinary_dirty_keys = {
            item
            for item in dirty_keys
            if not (
                isinstance(item, str)
                and item.startswith(ADAPTER_FAILURE_INVALIDATION_PREFIX)
            )
        }
        bindings = tuple(
            item.transition("dirty")
            if item.state == "valid"
            and (
                item.route_scope in failed_route_scopes
                or ordinary_dirty_keys.intersection(item.invalidation_keys)
            )
            else item
            for item in self.context_lease.bindings
        )
        dirtied_binding_ids = {
            current.binding_id
            for current, updated in zip(self.context_lease.bindings, bindings)
            if current.state != updated.state and updated.state == "dirty"
        }
        modes = tuple(
            item.transition("dirty")
            if item.state == "active"
            and (
                ordinary_dirty_keys.intersection(item.expires_on)
                or dirtied_binding_ids.intersection(item.evidence_binding_ids)
            )
            else item
            for item in self.mode_instances
        )
        cursor_keys = {
            "public_work_pulse": {
                "work_view_token_changed",
                "permission_changed",
                "scope_changed",
            }
        }
        sweep_binding_dirtied = any(
            item.binding_id in dirtied_binding_ids
            and item.route_scope
            in {
                "project_context_assets",
                "design_thinking",
                "user_distillation",
            }
            for item in self.context_lease.bindings
        )
        cursors = tuple(
            item.transition("dirty")
            if item.state == "active"
            and (
                ordinary_dirty_keys.intersection(
                    cursor_keys.get(item.cursor_kind, set())
                )
                or (
                    item.cursor_kind == "public_work_pulse"
                    and "public_project_work_progress" in failed_route_scopes
                )
                or (
                    item.cursor_kind == "verification_sweep"
                    and (
                        sweep_binding_dirtied
                        or bool(
                            failed_route_scopes.intersection(
                                {
                                    "project_context_assets",
                                    "design_thinking",
                                    "user_distillation",
                                }
                            )
                        )
                        or bool(
                            ordinary_dirty_keys.intersection(
                                {
                                    "permission_changed",
                                    "scope_changed",
                                    "task_changed",
                                    "module_changed",
                                    "selector_stale",
                                    "conflict_changed",
                                }
                            )
                        )
                    )
                )
            )
            else item
            for item in self.application_cursors
        )
        if (
            bindings == self.context_lease.bindings
            and modes == self.mode_instances
            and cursors == self.application_cursors
        ):
            return self
        return self.evolve(
            updated_at=updated_at,
            context_lease=self.context_lease.replace_bindings(bindings),
            mode_instances=modes,
            application_cursors=cursors,
            pending_checkpoint="replan",
        )

    def make_resumable(self, *, updated_at: str) -> "AssistTaskAggregate":
        modes = tuple(
            item.transition("dirty") if item.state == "active" else item
            for item in self.mode_instances
        )
        cursors = tuple(
            item.transition("paused")
            if item.state in {"active", "dirty"}
            else item
            for item in self.application_cursors
        )
        return self.evolve(
            updated_at=updated_at,
            mode_instances=modes,
            application_cursors=cursors,
            pending_checkpoint=(
                "replan" if self.intent_fingerprint else "plan"
            ),
            status="resumable",
        )

    def close(self, *, updated_at: str) -> "AssistTaskAggregate":
        bindings = tuple(item.transition("closed") for item in self.context_lease.bindings)
        modes = tuple(item.transition("closed") for item in self.mode_instances)
        cursors = tuple(item.transition("closed") for item in self.application_cursors)
        return self.evolve(
            updated_at=updated_at,
            context_lease=self.context_lease.replace_bindings(bindings),
            mode_instances=modes,
            application_cursors=cursors,
            status="closed",
            task_phase="complete",
            pending_checkpoint="",
        )

    def validate_successor(self, successor: "AssistTaskAggregate") -> None:
        if not isinstance(successor, AssistTaskAggregate):
            raise AssistDomainError("aggregate_successor_invalid")
        immutable = (
            "task_id",
            "task_generation",
            "agent_name",
            "session_ref",
            "window_ref",
            "workspace_id",
            "workspace_path_fingerprint",
            "created_at",
        )
        if any(getattr(self, name) != getattr(successor, name) for name in immutable):
            raise AssistDomainError("aggregate_immutable_identity_changed")
        if successor.task_revision != self.task_revision + 1:
            raise AssistDomainError("aggregate_revision_not_monotonic")
        if successor.ledger_watermark < self.ledger_watermark:
            raise AssistDomainError("aggregate_ledger_watermark_regressed")
        if successor.context_lease.lease_id != self.context_lease.lease_id:
            raise AssistDomainError("context_lease_identity_changed")
        if successor.status not in _TASK_STATUS_TRANSITIONS[self.status]:
            raise AssistDomainError(
                f"task_status_transition_invalid:{self.status}:{successor.status}"
            )
        if _instant(successor.updated_at) < _instant(self.updated_at):
            raise AssistDomainError("aggregate_updated_at_regressed")
        _validate_child_state_transitions(
            self.context_lease.bindings,
            successor.context_lease.bindings,
            id_name="binding_id",
            transition=lambda before, after: before.transition(after.state),
            label="evidence_binding",
        )
        previous_bindings = {
            item.binding_id: item for item in self.context_lease.bindings
        }
        successor_bindings = {
            item.binding_id: item for item in successor.context_lease.bindings
        }
        for binding_id, before in previous_bindings.items():
            after = successor_bindings[binding_id]
            if replace(before, state=after.state) != after:
                raise AssistDomainError("evidence_binding_identity_changed")
        _validate_child_state_transitions(
            self.mode_instances,
            successor.mode_instances,
            id_name="mode_instance_id",
            transition=lambda before, after: before.transition(after.state),
            label="mode_instance",
        )
        previous_modes = {
            item.mode_instance_id: item for item in self.mode_instances
        }
        successor_modes = {
            item.mode_instance_id: item for item in successor.mode_instances
        }
        for mode_id, before in previous_modes.items():
            _validate_mode_successor_identity(before, successor_modes[mode_id])
        _validate_child_state_transitions(
            self.application_cursors,
            successor.application_cursors,
            id_name="cursor_id",
            transition=lambda before, after: before.transition(after.state),
            label="application_cursor",
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": ASSIST_TASK_AGGREGATE_SCHEMA,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "task_revision": self.task_revision,
            "agent_name": self.agent_name,
            "session_ref": self.session_ref,
            "window_ref": self.window_ref,
            "workspace_id": self.workspace_id,
            "workspace_path_fingerprint": self.workspace_path_fingerprint,
            "project_id": self.project_id,
            "task_phase": self.task_phase,
            "intent_fingerprint": self.intent_fingerprint,
            "entity_fingerprint": self.entity_fingerprint,
            "context_lease": self.context_lease.to_dict(),
            "mode_instances": [item.to_dict() for item in self.mode_instances],
            "application_cursors": [
                item.to_dict() for item in self.application_cursors
            ],
            "attention_policy": self.attention_policy.to_dict(),
            "ledger_watermark": self.ledger_watermark,
            "pending_checkpoint": self.pending_checkpoint,
            "status": self.status,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AssistTaskAggregate":
        data = require_mapping(value, "assist_task_aggregate")
        require_exact_fields(
            data,
            {
                "schema",
                "task_id",
                "task_generation",
                "task_revision",
                "agent_name",
                "session_ref",
                "window_ref",
                "workspace_id",
                "workspace_path_fingerprint",
                "project_id",
                "task_phase",
                "intent_fingerprint",
                "entity_fingerprint",
                "context_lease",
                "mode_instances",
                "application_cursors",
                "attention_policy",
                "ledger_watermark",
                "pending_checkpoint",
                "status",
                "created_at",
                "updated_at",
            },
            "assist_task_aggregate",
        )
        if data["schema"] != ASSIST_TASK_AGGREGATE_SCHEMA:
            raise AssistDomainError("assist_task_aggregate_schema_invalid")
        raw_modes = data["mode_instances"]
        raw_cursors = data["application_cursors"]
        if isinstance(raw_modes, (str, bytes)) or not isinstance(
            raw_modes, (list, tuple)
        ):
            raise AssistDomainError("mode_instances_array_required")
        if isinstance(raw_cursors, (str, bytes)) or not isinstance(
            raw_cursors, (list, tuple)
        ):
            raise AssistDomainError("application_cursors_array_required")
        if len(raw_modes) > 128 or len(raw_cursors) > 128:
            raise AssistDomainError("aggregate_children_too_many")
        return cls(
            task_id=opaque_id(data["task_id"], "task_id"),
            task_generation=positive_int(data["task_generation"], "task_generation"),
            task_revision=positive_int(data["task_revision"], "task_revision"),
            agent_name=bounded_token(data["agent_name"], "agent_name"),
            session_ref=opaque_id(data["session_ref"], "session_ref"),
            window_ref=opaque_id(data["window_ref"], "window_ref"),
            workspace_id=workspace_identifier(data["workspace_id"]),
            workspace_path_fingerprint=sha256_digest(
                data["workspace_path_fingerprint"],
                "workspace_path_fingerprint",
            ),
            project_id=public_project_id(data["project_id"], required=False),
            task_phase=bounded_token(data["task_phase"], "task_phase"),
            intent_fingerprint=sha256_digest(
                data["intent_fingerprint"], "intent_fingerprint", required=False
            ),
            entity_fingerprint=sha256_digest(
                data["entity_fingerprint"], "entity_fingerprint", required=False
            ),
            context_lease=ContextLease.from_dict(
                require_mapping(data["context_lease"], "context_lease")
            ),
            mode_instances=tuple(
                ModeInstance.from_dict(require_mapping(item, "mode_instance"))
                for item in raw_modes
            ),
            application_cursors=tuple(
                ApplicationCursor.from_dict(
                    require_mapping(item, "application_cursor")
                )
                for item in raw_cursors
            ),
            attention_policy=TaskAttentionPolicy.from_dict(
                require_mapping(data["attention_policy"], "attention_policy")
            ),
            ledger_watermark=nonnegative_int(
                data["ledger_watermark"], "ledger_watermark"
            ),
            pending_checkpoint=bounded_token(
                data["pending_checkpoint"],
                "pending_checkpoint",
                required=False,
            ),
            status=bounded_token(data["status"], "status"),
            created_at=timestamp(data["created_at"], "created_at"),
            updated_at=timestamp(data["updated_at"], "updated_at"),
        )

    def _validate_references(self) -> None:
        bindings = {item.binding_id: item for item in self.context_lease.bindings}
        for mode in self.mode_instances:
            missing = set(mode.evidence_binding_ids) - set(bindings)
            if missing:
                raise AssistDomainError("mode_evidence_binding_missing")
            expected_profile_id, expected_route_scope = _MODE_EVIDENCE_ROUTES[
                mode.mode_kind
            ]
            if mode.profile_id != expected_profile_id:
                raise AssistDomainError("mode_profile_mismatch")
            if any(
                bindings[binding_id].route_scope != expected_route_scope
                for binding_id in mode.evidence_binding_ids
            ):
                raise AssistDomainError("mode_evidence_route_mismatch")
            if mode.state == "active" and any(
                bindings[binding_id].state != "valid"
                for binding_id in mode.evidence_binding_ids
            ):
                raise AssistDomainError("active_mode_requires_valid_evidence")
            if isinstance(mode.payload, ProjectContextGuardModePayload):
                if (
                    mode.payload.workspace_id != self.workspace_id
                    or mode.payload.task_generation != self.task_generation
                ):
                    raise AssistDomainError("project_context_mode_task_mismatch")
        for cursor in self.application_cursors:
            if isinstance(cursor.payload, PublicWorkPulseCursorPayload):
                missing = set(cursor.payload.work_item_binding_ids) - set(bindings)
                if missing:
                    raise AssistDomainError("cursor_evidence_binding_missing")
                if any(
                    bindings[binding_id].route_scope
                    != "public_project_work_progress"
                    for binding_id in cursor.payload.work_item_binding_ids
                ):
                    raise AssistDomainError("cursor_evidence_route_mismatch")
                if cursor.state == "active" and any(
                    bindings[binding_id].state != "valid"
                    for binding_id in cursor.payload.work_item_binding_ids
                ):
                    raise AssistDomainError(
                        "active_cursor_requires_valid_evidence"
                    )
                if self.project_id and cursor.payload.project_id != self.project_id:
                    raise AssistDomainError("cursor_project_mismatch")
            elif isinstance(cursor.payload, VerificationSweepCursorPayload):
                if cursor.payload.task_generation != self.task_generation:
                    raise AssistDomainError(
                        "verification_sweep_cursor_generation_mismatch"
                    )

    def _validate_terminal_state(self) -> None:
        if self.status != "closed":
            return
        if self.pending_checkpoint:
            raise AssistDomainError("closed_task_checkpoint_pending")
        if self.context_lease.state not in {"empty", "closed"}:
            raise AssistDomainError("closed_task_lease_not_closed")
        if any(item.state != "closed" for item in self.mode_instances):
            raise AssistDomainError("closed_task_mode_not_closed")
        if any(item.state != "closed" for item in self.application_cursors):
            raise AssistDomainError("closed_task_cursor_not_closed")


def _require_unique_ids(values: Any, error: str) -> None:
    items = tuple(values)
    if len(items) != len(set(items)):
        raise AssistDomainError(error)


def _instant(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def _validate_child_state_transitions(
    before_items: tuple[Any, ...],
    after_items: tuple[Any, ...],
    *,
    id_name: str,
    transition: Any,
    label: str,
) -> None:
    before = {getattr(item, id_name): item for item in before_items}
    after = {getattr(item, id_name): item for item in after_items}
    if not set(before).issubset(after):
        raise AssistDomainError(f"{label}_removal_forbidden")
    for item_id, before_item in before.items():
        after_item = after[item_id]
        transition(before_item, after_item)


def _validate_mode_successor_identity(
    before: ModeInstance,
    after: ModeInstance,
) -> None:
    immutable = (
        "mode_kind",
        "profile_id",
        "activation_source",
        "allowed_outputs",
        "expires_on",
    )
    if any(getattr(before, name) != getattr(after, name) for name in immutable):
        raise AssistDomainError("mode_instance_identity_changed")

    if before.mode_kind == "professional_lens":
        if before.targets != after.targets or before.payload != after.payload:
            raise AssistDomainError("mode_instance_identity_changed")
        return

    if before.mode_kind == "project_context_guard":
        if not isinstance(
            before.payload, ProjectContextGuardModePayload
        ) or not isinstance(after.payload, ProjectContextGuardModePayload):
            raise AssistDomainError("mode_instance_identity_changed")
        if (
            before.targets.member_ids != after.targets.member_ids
            or before.targets.workspace_ids != after.targets.workspace_ids
            or not set(before.targets.modules).issubset(after.targets.modules)
            or not set(before.targets.feature_ids).issubset(
                after.targets.feature_ids
            )
            or before.payload.workspace_id != after.payload.workspace_id
            or before.payload.task_generation != after.payload.task_generation
            or before.payload.precedence != after.payload.precedence
        ):
            raise AssistDomainError("mode_instance_identity_changed")


__all__ = [
    "ADAPTER_FAILURE_INVALIDATION_PREFIX",
    "ASSIST_TASK_AGGREGATE_SCHEMA",
    "ASSIST_TICKET_SCHEMA",
    "PENDING_CHECKPOINTS",
    "TASK_PHASES",
    "TASK_STATUSES",
    "AssistTaskAggregate",
    "AssistTicket",
]
