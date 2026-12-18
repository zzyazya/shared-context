from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ..conversation_models import TranscriptChunk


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
    governed_scope_ref: str = ""
    scope_acl_version: int = 0
    scope_lifecycle_epoch: int = 0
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
    governed_scope_ref: str = ""
    scope_acl_version: int = 0
    scope_lifecycle_epoch: int = 0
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
    unchanged_object_keys: frozenset[str] = field(default_factory=frozenset)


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
