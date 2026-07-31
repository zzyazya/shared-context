from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ..domain._validation import (
    AssistDomainError,
    opaque_id,
    public_project_id,
    workspace_identifier,
)
from ..domain.task_aggregate import TASK_PHASES


CHECKPOINT_SCHEMA = "assist_checkpoint.v2"
CHECKPOINT_TYPES = frozenset({"plan", "replan", "verify"})
MODE_OPERATIONS = frozenset({"activate", "pause", "close"})
MODE_KINDS = frozenset({"professional_lens", "project_context_guard"})
REPORTED_CONFLICTS_AGENT_GUIDANCE = (
    "Always include reported_conflicts; use reported_conflicts=[] by default. "
    "Populate it only for a bounded implementation fact directly observed in "
    "the current Agent window and only by referencing an exact Design "
    "authoritative_binding_id and authoritative_evidence_claim_ref previously "
    "returned by Assist for this task; copy authoritative_claim exactly from "
    "that same envelope. Never submit raw code, diffs, full chat, or hidden "
    "reasoning; submit only the bounded claim, safe source_ref, and SHA-256 "
    "content digest."
)


def _mapping(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise AssistDomainError(f"{label}_object_required")
    return {str(key): item for key, item in value.items()}


def _closed(
    value: Mapping[str, Any],
    *,
    required: set[str],
    optional: set[str] = frozenset(),
    label: str,
) -> dict[str, Any]:
    data = _mapping(value, label)
    unknown = sorted(set(data).difference(required | set(optional)))
    if unknown:
        raise AssistDomainError(f"{label}_unknown_fields:{','.join(unknown)}")
    missing = sorted(required.difference(data))
    if missing:
        raise AssistDomainError(f"{label}_required_fields_missing:{','.join(missing)}")
    return data


def _text(
    value: Any,
    label: str,
    *,
    maximum: int,
    required: bool = False,
) -> str:
    if not isinstance(value, str):
        raise AssistDomainError(f"{label}_string_required")
    result = value.strip()
    if required and not result:
        raise AssistDomainError(f"{label}_required")
    if len(result) > maximum:
        raise AssistDomainError(f"{label}_too_long")
    return result


def _integer(value: Any, label: str, *, minimum: int = 0) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise AssistDomainError(f"{label}_integer_required")
    if value < minimum:
        raise AssistDomainError(f"{label}_range_invalid")
    return value


def _strings(
    value: Any,
    label: str,
    *,
    maximum_items: int,
    item_maximum: int,
) -> tuple[str, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise AssistDomainError(f"{label}_array_required")
    if len(value) > maximum_items:
        raise AssistDomainError(f"{label}_too_many")
    result: list[str] = []
    for item in value:
        selected = _text(
            item,
            f"{label}_item",
            maximum=item_maximum,
            required=True,
        )
        if selected not in result:
            result.append(selected)
    return tuple(result)


@dataclass(frozen=True)
class WorkspaceRef:
    workspace_id: str
    project_id: str
    workspace_path: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkspaceRef":
        data = _closed(
            value,
            required={"workspace_id", "project_id", "workspace_path"},
            label="assist_workspace_ref",
        )
        path = _text(
            data["workspace_path"],
            "workspace_path",
            maximum=4096,
            required=True,
        )
        # The path remains local.  Normalizing it here prevents two spellings
        # of the same workspace from creating independent Assist tasks.
        normalized = str(Path(path).resolve())
        return cls(
            workspace_id=workspace_identifier(
                data["workspace_id"], required=False
            ),
            project_id=public_project_id(data["project_id"], required=False),
            workspace_path=normalized,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "workspace_id": self.workspace_id,
            "project_id": self.project_id,
            "workspace_path": self.workspace_path,
        }


@dataclass(frozen=True)
class TaskUnderstanding:
    goal: str
    task_phase: str
    files: tuple[str, ...]
    modules: tuple[str, ...]
    features: tuple[str, ...]
    users: tuple[str, ...]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "TaskUnderstanding":
        data = _closed(
            value,
            required={
                "goal",
                "task_phase",
                "files",
                "modules",
                "features",
                "users",
            },
            label="assist_task_understanding",
        )
        phase = _text(
            data["task_phase"], "task_phase", maximum=32, required=True
        )
        if phase not in TASK_PHASES:
            raise AssistDomainError("assist_task_phase_invalid")
        return cls(
            goal=_text(data["goal"], "task_goal", maximum=4000, required=True),
            task_phase=phase,
            files=_strings(
                data["files"], "task_files", maximum_items=128, item_maximum=1024
            ),
            modules=_strings(
                data["modules"],
                "task_modules",
                maximum_items=128,
                item_maximum=256,
            ),
            features=_strings(
                data["features"],
                "task_features",
                maximum_items=128,
                item_maximum=512,
            ),
            users=_strings(
                data["users"], "task_users", maximum_items=32, item_maximum=128
            ),
        )

    def entity_refs(self) -> tuple[str, ...]:
        return tuple(
            [f"file:{item}" for item in self.files]
            + [f"module:{item}" for item in self.modules]
            + [f"feature:{item}" for item in self.features]
            + [f"user:{item}" for item in self.users]
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "goal": self.goal,
            "task_phase": self.task_phase,
            "files": list(self.files),
            "modules": list(self.modules),
            "features": list(self.features),
            "users": list(self.users),
        }


@dataclass(frozen=True)
class KnownEvidence:
    kind: str
    ref: str
    exact_selector: dict[str, Any]
    content_digest: str
    origin_window_ref: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "KnownEvidence":
        data = _closed(
            value,
            required={
                "kind",
                "ref",
                "exact_selector",
                "content_digest",
                "origin_window_ref",
            },
            label="assist_known_evidence",
        )
        selector = _mapping(data["exact_selector"], "known_evidence_selector")
        return cls(
            kind=_text(data["kind"], "known_evidence_kind", maximum=96, required=True),
            ref=_text(data["ref"], "known_evidence_ref", maximum=2048, required=True),
            exact_selector=selector,
            content_digest=_text(
                data["content_digest"], "known_content_digest", maximum=128
            ),
            origin_window_ref=_text(
                data["origin_window_ref"], "known_origin_window_ref", maximum=256
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "kind": self.kind,
            "ref": self.ref,
            "exact_selector": dict(self.exact_selector),
            "content_digest": self.content_digest,
            "origin_window_ref": self.origin_window_ref,
        }


@dataclass(frozen=True)
class ReportedCurrentFact:
    source_ref: str
    claim: str
    content_digest: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ReportedCurrentFact":
        data = _closed(
            value,
            required={"source_ref", "claim", "content_digest"},
            label="assist_reported_current_fact",
        )
        digest = _text(
            data["content_digest"],
            "assist_reported_current_fact_content_digest",
            maximum=71,
            required=True,
        )
        if not digest.startswith("sha256:") or len(digest) != 71:
            raise AssistDomainError(
                "assist_reported_current_fact_content_digest_invalid"
            )
        try:
            int(digest.removeprefix("sha256:"), 16)
        except ValueError as exc:
            raise AssistDomainError(
                "assist_reported_current_fact_content_digest_invalid"
            ) from exc
        return cls(
            source_ref=_text(
                data["source_ref"],
                "assist_reported_current_fact_source_ref",
                maximum=2048,
                required=True,
            ),
            claim=_text(
                data["claim"],
                "assist_reported_current_fact_claim",
                maximum=2000,
                required=True,
            ),
            content_digest=digest,
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "source_ref": self.source_ref,
            "claim": self.claim,
            "content_digest": self.content_digest,
        }


@dataclass(frozen=True)
class ReportedConflict:
    conflict_type: str
    conflict_key: str
    current_fact: ReportedCurrentFact
    authoritative_binding_id: str
    authoritative_evidence_claim_ref: str
    authoritative_claim: str
    impact: str
    options: tuple[str, ...]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ReportedConflict":
        data = _closed(
            value,
            required={
                "conflict_type",
                "conflict_key",
                "current_fact",
                "authoritative_binding_id",
                "authoritative_evidence_claim_ref",
                "authoritative_claim",
                "impact",
                "options",
            },
            label="assist_reported_conflict",
        )
        conflict_type = _text(
            data["conflict_type"],
            "assist_reported_conflict_type",
            maximum=64,
            required=True,
        )
        if conflict_type != "code_vs_official_design":
            raise AssistDomainError("assist_reported_conflict_type_invalid")
        options = _strings(
            data["options"],
            "assist_reported_conflict_options",
            maximum_items=8,
            item_maximum=1000,
        )
        if not options:
            raise AssistDomainError("assist_reported_conflict_options_required")
        return cls(
            conflict_type=conflict_type,
            conflict_key=_text(
                data["conflict_key"],
                "assist_reported_conflict_key",
                maximum=512,
                required=True,
            ),
            current_fact=ReportedCurrentFact.from_dict(data["current_fact"]),
            authoritative_binding_id=_text(
                data["authoritative_binding_id"],
                "assist_reported_conflict_binding_id",
                maximum=256,
                required=True,
            ),
            authoritative_evidence_claim_ref=_text(
                data["authoritative_evidence_claim_ref"],
                "assist_reported_conflict_claim_ref",
                maximum=256,
                required=True,
            ),
            authoritative_claim=_text(
                data["authoritative_claim"],
                "assist_reported_conflict_authoritative_claim",
                maximum=2000,
                required=True,
            ),
            impact=_text(
                data["impact"],
                "assist_reported_conflict_impact",
                maximum=2000,
                required=True,
            ),
            options=options,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "conflict_type": self.conflict_type,
            "conflict_key": self.conflict_key,
            "current_fact": self.current_fact.to_dict(),
            "authoritative_binding_id": self.authoritative_binding_id,
            "authoritative_evidence_claim_ref": (
                self.authoritative_evidence_claim_ref
            ),
            "authoritative_claim": self.authoritative_claim,
            "impact": self.impact,
            "options": list(self.options),
        }


@dataclass(frozen=True)
class ModeCommand:
    operation: str
    mode_kind: str
    subject_user_id: str
    allowed_uses: tuple[str, ...]
    activation_source: str
    activation_evidence_ref: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ModeCommand":
        data = _closed(
            value,
            required={
                "operation",
                "mode_kind",
                "subject_user_id",
                "allowed_uses",
                "activation_source",
                "activation_evidence_ref",
            },
            label="assist_mode_command",
        )
        operation = _text(data["operation"], "mode_operation", maximum=32, required=True)
        kind = _text(data["mode_kind"], "mode_kind", maximum=64, required=True)
        if operation not in MODE_OPERATIONS:
            raise AssistDomainError("assist_mode_operation_invalid")
        if kind not in MODE_KINDS:
            raise AssistDomainError("assist_mode_kind_invalid")
        activation_source = _text(
            data["activation_source"], "activation_source", maximum=64
        )
        activation_ref = _text(
            data["activation_evidence_ref"],
            "activation_evidence_ref",
            maximum=256,
        )
        if operation == "activate" and kind == "professional_lens":
            if activation_source != "explicit_user_request" or not activation_ref:
                raise AssistDomainError(
                    "professional_lens_explicit_activation_evidence_required"
                )
        return cls(
            operation=operation,
            mode_kind=kind,
            subject_user_id=_text(
                data["subject_user_id"], "mode_subject_user_id", maximum=128
            ),
            allowed_uses=_strings(
                data["allowed_uses"],
                "mode_allowed_uses",
                maximum_items=16,
                item_maximum=64,
            ),
            activation_source=activation_source,
            activation_evidence_ref=activation_ref,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "operation": self.operation,
            "mode_kind": self.mode_kind,
            "subject_user_id": self.subject_user_id,
            "allowed_uses": list(self.allowed_uses),
            "activation_source": self.activation_source,
            "activation_evidence_ref": self.activation_evidence_ref,
        }


@dataclass(frozen=True)
class WorkFocusSelector:
    object_kind: str
    object_id: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "WorkFocusSelector":
        data = _closed(
            value,
            required={"object_kind", "object_id"},
            label="assist_work_focus_selector",
        )
        kind = _text(data["object_kind"], "work_focus_kind", maximum=32, required=True)
        if kind not in {"workstream", "feature", "work_package"}:
            raise AssistDomainError("assist_work_focus_kind_invalid")
        return cls(
            object_kind=kind,
            object_id=_text(
                data["object_id"], "work_focus_object_id", maximum=256, required=True
            ),
        )

    def to_dict(self) -> dict[str, str]:
        return {"object_kind": self.object_kind, "object_id": self.object_id}


@dataclass(frozen=True)
class ConsumptionRequest:
    capabilities: tuple[str, ...]
    output_target: str
    mode_commands: tuple[ModeCommand, ...]
    work_focus_selectors: tuple[WorkFocusSelector, ...]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConsumptionRequest":
        data = _closed(
            value,
            required={
                "capabilities",
                "output_target",
                "mode_commands",
                "work_focus_selectors",
            },
            label="assist_consumption_request",
        )
        modes = data["mode_commands"]
        focus = data["work_focus_selectors"]
        if isinstance(modes, (str, bytes)) or not isinstance(modes, (list, tuple)):
            raise AssistDomainError("assist_mode_commands_array_required")
        if isinstance(focus, (str, bytes)) or not isinstance(focus, (list, tuple)):
            raise AssistDomainError("assist_work_focus_array_required")
        if len(modes) > 16 or len(focus) > 64:
            raise AssistDomainError("assist_consumption_request_too_many_items")
        return cls(
            capabilities=_strings(
                data["capabilities"],
                "assist_capabilities",
                maximum_items=16,
                item_maximum=64,
            ),
            output_target=_text(
                data["output_target"],
                "assist_output_target",
                maximum=128,
                required=True,
            ),
            mode_commands=tuple(ModeCommand.from_dict(item) for item in modes),
            work_focus_selectors=tuple(
                WorkFocusSelector.from_dict(item) for item in focus
            ),
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "capabilities": list(self.capabilities),
            "output_target": self.output_target,
            "mode_commands": [item.to_dict() for item in self.mode_commands],
            "work_focus_selectors": [item.to_dict() for item in self.work_focus_selectors],
        }


@dataclass(frozen=True)
class ConversationCoverage:
    window_ref: str
    compaction_generation: int
    memory_status: str

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ConversationCoverage":
        data = _closed(
            value,
            required={"window_ref", "compaction_generation", "memory_status"},
            label="assist_conversation_coverage",
        )
        status = _text(data["memory_status"], "memory_status", maximum=32, required=True)
        if status not in {"active", "compacted", "unknown"}:
            raise AssistDomainError("assist_memory_status_invalid")
        return cls(
            window_ref=_text(data["window_ref"], "window_ref", maximum=256),
            compaction_generation=_integer(
                data["compaction_generation"], "compaction_generation"
            ),
            memory_status=status,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "window_ref": self.window_ref,
            "compaction_generation": self.compaction_generation,
            "memory_status": self.memory_status,
        }


@dataclass(frozen=True)
class AssistLimits:
    max_candidates: int
    max_context_tokens: int

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "AssistLimits":
        data = _closed(
            value,
            required={"max_candidates", "max_context_tokens"},
            label="assist_limits",
        )
        candidates = _integer(data["max_candidates"], "max_candidates", minimum=1)
        tokens = _integer(data["max_context_tokens"], "max_context_tokens", minimum=256)
        if candidates > 16 or tokens > 8000:
            raise AssistDomainError("assist_limits_range_invalid")
        return cls(candidates, tokens)

    def to_dict(self) -> dict[str, int]:
        return {
            "max_candidates": self.max_candidates,
            "max_context_tokens": self.max_context_tokens,
        }


@dataclass(frozen=True)
class CheckpointDeclaration:
    schema: str
    request_id: str
    checkpoint_type: str
    task_id: str
    task_generation: int
    expected_task_revision: int
    directive_nonce: str
    workspace_ref: WorkspaceRef
    task_understanding: TaskUnderstanding
    planned_actions: tuple[str, ...]
    uncertainties: tuple[str, ...]
    known_evidence: tuple[KnownEvidence, ...]
    reported_conflicts: tuple[ReportedConflict, ...]
    context_needs: tuple[str, ...]
    consumption_request: ConsumptionRequest
    conversation_coverage: ConversationCoverage
    limits: AssistLimits
    completion_claims: tuple[str, ...]

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "CheckpointDeclaration":
        data = _closed(
            value,
            required={
                "schema",
                "request_id",
                "checkpoint_type",
                "task_id",
                "task_generation",
                "expected_task_revision",
                "directive_nonce",
                "workspace_ref",
                "task_understanding",
                "planned_actions",
                "uncertainties",
                "known_evidence",
                "reported_conflicts",
                "context_needs",
                "consumption_request",
                "conversation_coverage",
                "limits",
                "completion_claims",
            },
            label="assist_checkpoint",
        )
        if data["schema"] != CHECKPOINT_SCHEMA:
            raise AssistDomainError("assist_checkpoint_schema_invalid")
        checkpoint_type = _text(
            data["checkpoint_type"], "checkpoint_type", maximum=16, required=True
        )
        if checkpoint_type not in CHECKPOINT_TYPES:
            raise AssistDomainError("assist_checkpoint_type_invalid")
        known = data["known_evidence"]
        if isinstance(known, (str, bytes)) or not isinstance(known, (list, tuple)):
            raise AssistDomainError("assist_known_evidence_array_required")
        if len(known) > 128:
            raise AssistDomainError("assist_known_evidence_too_many")
        reported_conflicts = data["reported_conflicts"]
        if isinstance(reported_conflicts, (str, bytes)) or not isinstance(
            reported_conflicts, (list, tuple)
        ):
            raise AssistDomainError("assist_reported_conflicts_array_required")
        if len(reported_conflicts) > 16:
            raise AssistDomainError("assist_reported_conflicts_too_many")
        request_id = opaque_id(data["request_id"], "request_id")
        task_id = opaque_id(data["task_id"], "assist_task_id", required=False)
        directive_nonce = opaque_id(
            data["directive_nonce"],
            "directive_nonce",
            required=False,
        )
        generation = _integer(data["task_generation"], "task_generation")
        expected = _integer(
            data["expected_task_revision"], "expected_task_revision"
        )
        if checkpoint_type != "plan" and (
            not task_id or not directive_nonce or generation < 1
        ):
            raise AssistDomainError("assist_existing_task_identity_required")
        if checkpoint_type == "plan" and bool(task_id) != bool(generation):
            raise AssistDomainError("assist_task_identity_incomplete")
        if checkpoint_type == "plan" and bool(task_id) != bool(directive_nonce):
            raise AssistDomainError("assist_task_identity_incomplete")
        completion_claims = _strings(
            data["completion_claims"],
            "completion_claims",
            maximum_items=64,
            item_maximum=2000,
        )
        if checkpoint_type == "verify" and not completion_claims:
            raise AssistDomainError("assist_verify_completion_claims_required")
        return cls(
            schema=CHECKPOINT_SCHEMA,
            request_id=request_id,
            checkpoint_type=checkpoint_type,
            task_id=task_id,
            task_generation=generation,
            expected_task_revision=expected,
            directive_nonce=directive_nonce,
            workspace_ref=WorkspaceRef.from_dict(data["workspace_ref"]),
            task_understanding=TaskUnderstanding.from_dict(data["task_understanding"]),
            planned_actions=_strings(
                data["planned_actions"],
                "planned_actions",
                maximum_items=64,
                item_maximum=1000,
            ),
            uncertainties=_strings(
                data["uncertainties"],
                "uncertainties",
                maximum_items=64,
                item_maximum=1000,
            ),
            known_evidence=tuple(KnownEvidence.from_dict(item) for item in known),
            reported_conflicts=tuple(
                ReportedConflict.from_dict(item) for item in reported_conflicts
            ),
            context_needs=_strings(
                data["context_needs"],
                "context_needs",
                maximum_items=64,
                item_maximum=192,
            ),
            consumption_request=ConsumptionRequest.from_dict(
                data["consumption_request"]
            ),
            conversation_coverage=ConversationCoverage.from_dict(
                data["conversation_coverage"]
            ),
            limits=AssistLimits.from_dict(data["limits"]),
            completion_claims=completion_claims,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "request_id": self.request_id,
            "checkpoint_type": self.checkpoint_type,
            "task_id": self.task_id,
            "task_generation": self.task_generation,
            "expected_task_revision": self.expected_task_revision,
            "directive_nonce": self.directive_nonce,
            "workspace_ref": self.workspace_ref.to_dict(),
            "task_understanding": self.task_understanding.to_dict(),
            "planned_actions": list(self.planned_actions),
            "uncertainties": list(self.uncertainties),
            "known_evidence": [item.to_dict() for item in self.known_evidence],
            "reported_conflicts": [
                item.to_dict() for item in self.reported_conflicts
            ],
            "context_needs": list(self.context_needs),
            "consumption_request": self.consumption_request.to_dict(),
            "conversation_coverage": self.conversation_coverage.to_dict(),
            "limits": self.limits.to_dict(),
            "completion_claims": list(self.completion_claims),
        }


__all__ = [
    "AssistLimits",
    "CHECKPOINT_SCHEMA",
    "CHECKPOINT_TYPES",
    "CheckpointDeclaration",
    "ConsumptionRequest",
    "ConversationCoverage",
    "KnownEvidence",
    "ReportedConflict",
    "ReportedCurrentFact",
    "REPORTED_CONFLICTS_AGENT_GUIDANCE",
    "ModeCommand",
    "TaskUnderstanding",
    "WorkFocusSelector",
    "WorkspaceRef",
]
