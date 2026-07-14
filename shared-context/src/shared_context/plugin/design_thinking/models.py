from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ...contracts.utils import now_iso


@dataclass
class TranscriptSource:
    source_id: str
    agent_name: str
    locator: str
    workspace_id: str
    end_cursor: int
    binding_evidence: list[str] = field(default_factory=list)
    modified_at_ns: int = 0
    size_bytes: int = 0
    access_status: str = "readable_now"
    unavailable_reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TranscriptMessage:
    cursor: int
    role: str
    text: str
    content_hash: str
    timestamp: str = ""


@dataclass
class TranscriptChunk:
    source: TranscriptSource
    cursor_from: int
    cursor_to: int
    messages: list[TranscriptMessage]
    content_hash: str
    truncated: bool = False
    coverage: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n".join(f"[{message.role}] {message.text}" for message in self.messages)


@dataclass
class ResolverCoverage:
    agent_name: str
    status: str
    source_count: int = 0
    unavailable_reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class SourceInventory:
    sources: list[TranscriptSource] = field(default_factory=list)
    coverage: list[ResolverCoverage] = field(default_factory=list)
    inventory_hash: str = ""


@dataclass
class ObservationWindow:
    window_id_hash: str
    session_id_hash: str
    workspace_id: str
    agent_name: str
    opened_at: str = field(default_factory=now_iso)
    last_activity_at: str = field(default_factory=now_iso)
    last_checkpoint_at: str = ""
    pending_since: str = ""
    background_status: str = "idle"
    related_artifact_hints: list[dict[str, Any]] = field(default_factory=list)
    source_event_count: int = 0


@dataclass
class GovernanceTask:
    task_id: str
    workspace_id: str
    phase: str
    status: str = "pending"
    source_id: str = ""
    cursor_from: int = 0
    cursor_to: int = 0
    window_id_hash: str = ""
    priority: int = 50
    attempts: int = 0
    reason: str = ""
    last_error: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    not_before_epoch: int = 0


@dataclass
class DesignMaterialBundle:
    workspace_id: str
    chunks: list[TranscriptChunk]
    existing_notes: list[dict[str, Any]]
    artifact_hints: list[dict[str, Any]]
    coverage: dict[str, Any]
    pending_candidates: list[dict[str, Any]] = field(default_factory=list)
    source_binding: dict[str, Any] = field(default_factory=dict)
    governed_scope_candidates: list[dict[str, Any]] = field(default_factory=list)


@dataclass
class DesignObjectCandidate:
    binding_status: str
    design_domain: str
    object_kind: str
    object_key: str
    canonical_name: str
    persistence_reason: str
    design_value_summary: str
    object_level: str = ""
    standalone_value: str = ""
    parent_object_key: str = ""
    governed_scope_type: str = ""
    governed_scope_id: str = ""
    scope_relation: str = ""
    binding_basis: list[str] = field(default_factory=list)
    matched_resource_id: str = ""
    matched_candidate_id: str = ""
    aliases: list[str] = field(default_factory=list)
    binding_evidence_refs: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    evidence_ranges: list[dict[str, Any]] = field(default_factory=list)
    missing_binding_evidence: str = ""
    rejection_reason: str = ""
    confidence: float = 0.0


@dataclass
class DesignAdmission:
    confidence: float
    objects: list[DesignObjectCandidate] = field(default_factory=list)
    reason: str = ""


@dataclass
class DesignNoteCandidate:
    subject: str
    summary: str
    evolution_text: str
    matched_resource_id: str = ""
    artifact_refs: list[str] = field(default_factory=list)
    evidence_ranges: list[dict[str, Any]] = field(default_factory=list)
    tags: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    module_terms: list[str] = field(default_factory=list)
    confidence: float = 0.0
    design_domain: str = ""
    object_kind: str = ""
    object_key: str = ""
    canonical_name: str = ""
    aliases: list[str] = field(default_factory=list)
    governed_scope_type: str = ""
    governed_scope_id: str = ""
    scope_relation: str = ""
    binding_basis: list[str] = field(default_factory=list)
    binding_status: str = ""
    binding_evidence_refs: list[str] = field(default_factory=list)
    persistence_reason: str = ""
    design_value_summary: str = ""
    matched_candidate_id: str = ""
    object_level: str = ""
    standalone_value: str = ""
    parent_object_key: str = ""


@dataclass
class DesignDetection:
    is_design_activity: bool
    confidence: float
    notes: list[DesignNoteCandidate] = field(default_factory=list)
    reason: str = ""
    admissions: list[DesignObjectCandidate] = field(default_factory=list)


@dataclass
class DesignPlan:
    plan_id: str
    action: str
    candidate: DesignNoteCandidate | DesignObjectCandidate | None = None
    resource_id: str = ""


@dataclass
class DesignEffect:
    effect_type: str
    payload: dict[str, Any]
