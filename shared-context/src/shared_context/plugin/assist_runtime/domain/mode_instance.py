from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Mapping, TypeAlias

from ._validation import (
    AssistDomainError,
    bounded_token,
    opaque_id,
    positive_int,
    require_exact_fields,
    require_mapping,
    string_tuple,
    workspace_identifier,
)


MODE_INSTANCE_SCHEMA = "assist_mode_instance.v1"
PROFESSIONAL_LENS_PAYLOAD_SCHEMA = "professional_lens_mode_payload.v1"
PROJECT_CONTEXT_GUARD_PAYLOAD_SCHEMA = "project_context_guard_mode_payload.v1"
MODE_STATES = frozenset({"active", "dirty", "paused", "closed"})
_MODE_TRANSITIONS = {
    "active": frozenset({"active", "dirty", "paused", "closed"}),
    "dirty": frozenset({"dirty", "active", "paused", "closed"}),
    "paused": frozenset({"paused", "active", "dirty", "closed"}),
    "closed": frozenset({"closed"}),
}
PROFESSIONAL_LENS_FORBIDDEN_USES = frozenset(
    {
        "identity_impersonation",
        "unstated_opinion_completion",
        "commitment_on_behalf",
        "staffing_or_performance_judgment",
    }
)


@dataclass(frozen=True)
class ModeTargets:
    member_ids: tuple[str, ...] = ()
    modules: tuple[str, ...] = ()
    workspace_ids: tuple[str, ...] = ()
    feature_ids: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        for label, values in (
            ("member_ids", self.member_ids),
            ("modules", self.modules),
            ("workspace_ids", self.workspace_ids),
            ("feature_ids", self.feature_ids),
        ):
            string_tuple(values, label, maximum_items=64, item_maximum=192)
        if not any(
            (self.member_ids, self.modules, self.workspace_ids, self.feature_ids)
        ):
            raise AssistDomainError("mode_targets_required")

    def to_dict(self) -> dict[str, Any]:
        return {
            "member_ids": list(self.member_ids),
            "modules": list(self.modules),
            "workspace_ids": list(self.workspace_ids),
            "feature_ids": list(self.feature_ids),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ModeTargets":
        data = require_mapping(value, "mode_targets")
        require_exact_fields(
            data,
            {"member_ids", "modules", "workspace_ids", "feature_ids"},
            "mode_targets",
        )
        return cls(
            member_ids=string_tuple(
                data["member_ids"], "member_ids", maximum_items=64
            ),
            modules=string_tuple(data["modules"], "modules", maximum_items=64),
            workspace_ids=string_tuple(
                data["workspace_ids"], "workspace_ids", maximum_items=64
            ),
            feature_ids=string_tuple(
                data["feature_ids"], "feature_ids", maximum_items=64
            ),
        )


@dataclass(frozen=True)
class ProfessionalLensModePayload:
    subject_user_id: str
    allowed_uses: tuple[str, ...]
    forbidden_uses: tuple[str, ...] = tuple(
        sorted(PROFESSIONAL_LENS_FORBIDDEN_USES)
    )
    precedence: str = "below_official_project_facts"

    def __post_init__(self) -> None:
        opaque_id(self.subject_user_id, "subject_user_id")
        string_tuple(
            self.allowed_uses,
            "professional_lens_allowed_uses",
            maximum_items=16,
            item_maximum=64,
            allow_empty=False,
        )
        forbidden = string_tuple(
            self.forbidden_uses,
            "professional_lens_forbidden_uses",
            maximum_items=16,
            item_maximum=96,
            allow_empty=False,
        )
        if set(forbidden) != PROFESSIONAL_LENS_FORBIDDEN_USES:
            raise AssistDomainError("professional_lens_forbidden_uses_incomplete")
        if self.precedence != "below_official_project_facts":
            raise AssistDomainError("professional_lens_precedence_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PROFESSIONAL_LENS_PAYLOAD_SCHEMA,
            "subject_user_id": self.subject_user_id,
            "allowed_uses": list(self.allowed_uses),
            "forbidden_uses": list(self.forbidden_uses),
            "precedence": self.precedence,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "ProfessionalLensModePayload":
        data = require_mapping(value, "professional_lens_payload")
        require_exact_fields(
            data,
            {
                "schema",
                "subject_user_id",
                "allowed_uses",
                "forbidden_uses",
                "precedence",
            },
            "professional_lens_payload",
        )
        if data["schema"] != PROFESSIONAL_LENS_PAYLOAD_SCHEMA:
            raise AssistDomainError("professional_lens_payload_schema_invalid")
        return cls(
            subject_user_id=opaque_id(data["subject_user_id"], "subject_user_id"),
            allowed_uses=string_tuple(
                data["allowed_uses"],
                "professional_lens_allowed_uses",
                maximum_items=16,
                item_maximum=64,
                allow_empty=False,
            ),
            forbidden_uses=string_tuple(
                data["forbidden_uses"],
                "professional_lens_forbidden_uses",
                maximum_items=16,
                item_maximum=96,
                allow_empty=False,
            ),
            precedence=bounded_token(data["precedence"], "precedence"),
        )


@dataclass(frozen=True)
class ProjectContextGuardModePayload:
    workspace_id: str
    task_generation: int
    context_types: tuple[str, ...]
    precedence: str = "official_project_facts"

    def __post_init__(self) -> None:
        workspace_identifier(self.workspace_id)
        positive_int(self.task_generation, "task_generation")
        string_tuple(
            self.context_types,
            "project_context_types",
            maximum_items=64,
            item_maximum=192,
            allow_empty=False,
        )
        if self.precedence != "official_project_facts":
            raise AssistDomainError("project_context_guard_precedence_invalid")

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": PROJECT_CONTEXT_GUARD_PAYLOAD_SCHEMA,
            "workspace_id": self.workspace_id,
            "task_generation": self.task_generation,
            "context_types": list(self.context_types),
            "precedence": self.precedence,
        }

    @classmethod
    def from_dict(
        cls, value: Mapping[str, Any]
    ) -> "ProjectContextGuardModePayload":
        data = require_mapping(value, "project_context_guard_payload")
        require_exact_fields(
            data,
            {
                "schema",
                "workspace_id",
                "task_generation",
                "context_types",
                "precedence",
            },
            "project_context_guard_payload",
        )
        if data["schema"] != PROJECT_CONTEXT_GUARD_PAYLOAD_SCHEMA:
            raise AssistDomainError("project_context_guard_payload_schema_invalid")
        return cls(
            workspace_id=workspace_identifier(data["workspace_id"]),
            task_generation=positive_int(data["task_generation"], "task_generation"),
            context_types=string_tuple(
                data["context_types"],
                "project_context_types",
                maximum_items=64,
                item_maximum=192,
                allow_empty=False,
            ),
            precedence=bounded_token(data["precedence"], "precedence"),
        )


ModePayload: TypeAlias = ProfessionalLensModePayload | ProjectContextGuardModePayload


@dataclass(frozen=True)
class ModeInstance:
    mode_instance_id: str
    mode_kind: str
    profile_id: str
    targets: ModeTargets
    evidence_binding_ids: tuple[str, ...]
    activation_source: str
    allowed_outputs: tuple[str, ...]
    expires_on: tuple[str, ...]
    state: str
    payload: ModePayload

    def __post_init__(self) -> None:
        opaque_id(self.mode_instance_id, "mode_instance_id")
        bounded_token(self.mode_kind, "mode_kind")
        bounded_token(self.profile_id, "profile_id")
        if not isinstance(self.targets, ModeTargets):
            raise AssistDomainError("mode_targets_invalid")
        string_tuple(
            self.evidence_binding_ids,
            "mode_evidence_binding_ids",
            maximum_items=128,
            allow_empty=False,
        )
        bounded_token(self.activation_source, "activation_source")
        string_tuple(
            self.allowed_outputs,
            "mode_allowed_outputs",
            maximum_items=32,
            item_maximum=64,
            allow_empty=False,
        )
        string_tuple(
            self.expires_on,
            "mode_expires_on",
            maximum_items=32,
            item_maximum=96,
            allow_empty=False,
        )
        if self.state not in MODE_STATES:
            raise AssistDomainError("mode_state_invalid")
        expected_payload = {
            "professional_lens": ProfessionalLensModePayload,
            "project_context_guard": ProjectContextGuardModePayload,
        }.get(self.mode_kind)
        if expected_payload is None or not isinstance(self.payload, expected_payload):
            raise AssistDomainError("mode_payload_kind_mismatch")
        if self.mode_kind == "professional_lens":
            if self.activation_source != "explicit_user_request":
                raise AssistDomainError("professional_lens_explicit_activation_required")
            assert isinstance(self.payload, ProfessionalLensModePayload)
            if self.payload.subject_user_id not in self.targets.member_ids:
                raise AssistDomainError("professional_lens_subject_target_mismatch")
        if self.mode_kind == "project_context_guard":
            assert isinstance(self.payload, ProjectContextGuardModePayload)
            if self.payload.workspace_id not in self.targets.workspace_ids:
                raise AssistDomainError("project_context_workspace_target_mismatch")

    def transition(self, state: str) -> "ModeInstance":
        if state not in MODE_STATES or state not in _MODE_TRANSITIONS[self.state]:
            raise AssistDomainError(
                f"mode_state_transition_invalid:{self.state}:{state}"
            )
        return replace(self, state=state)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": MODE_INSTANCE_SCHEMA,
            "mode_instance_id": self.mode_instance_id,
            "mode_kind": self.mode_kind,
            "profile_id": self.profile_id,
            "targets": self.targets.to_dict(),
            "evidence_binding_ids": list(self.evidence_binding_ids),
            "activation_source": self.activation_source,
            "allowed_outputs": list(self.allowed_outputs),
            "expires_on": list(self.expires_on),
            "state": self.state,
            "payload": self.payload.to_dict(),
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ModeInstance":
        data = require_mapping(value, "mode_instance")
        require_exact_fields(
            data,
            {
                "schema",
                "mode_instance_id",
                "mode_kind",
                "profile_id",
                "targets",
                "evidence_binding_ids",
                "activation_source",
                "allowed_outputs",
                "expires_on",
                "state",
                "payload",
            },
            "mode_instance",
        )
        if data["schema"] != MODE_INSTANCE_SCHEMA:
            raise AssistDomainError("mode_instance_schema_invalid")
        mode_kind = bounded_token(data["mode_kind"], "mode_kind")
        payload_data = require_mapping(data["payload"], "mode_payload")
        payload: ModePayload
        if mode_kind == "professional_lens":
            payload = ProfessionalLensModePayload.from_dict(payload_data)
        elif mode_kind == "project_context_guard":
            payload = ProjectContextGuardModePayload.from_dict(payload_data)
        else:
            raise AssistDomainError("mode_kind_invalid")
        return cls(
            mode_instance_id=opaque_id(
                data["mode_instance_id"], "mode_instance_id"
            ),
            mode_kind=mode_kind,
            profile_id=bounded_token(data["profile_id"], "profile_id"),
            targets=ModeTargets.from_dict(
                require_mapping(data["targets"], "mode_targets")
            ),
            evidence_binding_ids=string_tuple(
                data["evidence_binding_ids"],
                "mode_evidence_binding_ids",
                maximum_items=128,
                allow_empty=False,
            ),
            activation_source=bounded_token(
                data["activation_source"], "activation_source"
            ),
            allowed_outputs=string_tuple(
                data["allowed_outputs"],
                "mode_allowed_outputs",
                maximum_items=32,
                item_maximum=64,
                allow_empty=False,
            ),
            expires_on=string_tuple(
                data["expires_on"],
                "mode_expires_on",
                maximum_items=32,
                item_maximum=96,
                allow_empty=False,
            ),
            state=bounded_token(data["state"], "state"),
            payload=payload,
        )


__all__ = [
    "MODE_INSTANCE_SCHEMA",
    "MODE_STATES",
    "ModeInstance",
    "ModePayload",
    "ModeTargets",
    "ProfessionalLensModePayload",
    "ProjectContextGuardModePayload",
]
