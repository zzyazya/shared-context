from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ...contracts.governance import GovernedScopeRecord
from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.utils import now_iso
from ..artifact_registry import ArtifactVersion


@dataclass
class SourceRef:
    source_type: str
    uri: str
    source_display: str
    owner_user_id: str
    access_status: str = "readable_now"
    permission_hint: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class Material:
    material_id: str
    material_type: str
    source_ref: SourceRef
    content_hash: str
    text: str = ""
    source_version: ArtifactVersion | None = None
    access_status: str = "readable_now"
    created_at: str = field(default_factory=now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class MaterialBundle:
    event_type: str
    materials: list[Material]
    extraction_cache_hits: int = 0
    extraction_llm_attempts: int = 0
    extraction_provider_circuit_skips: int = 0
    extraction_budget_deferrals: int = 0
    created_at: str = field(default_factory=now_iso)


@dataclass
class ExtractionContext:
    event: ContextEvent
    identity: Identity
    workspace: WorkspaceRecord
    policies: LocalPolicies
    materials: MaterialBundle
    governed_project_scope: GovernedScopeRecord | None = None
    known_resource_ids: list[str] = field(default_factory=list)
    runtime_state: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContextSignal:
    signal_key: str
    signal_type: str
    detector_key: str
    confidence: float
    material_id: str = ""
    source_ref: SourceRef | None = None
    evidence: dict[str, Any] = field(default_factory=dict)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ExtractionPlan:
    plan_key: str
    rule_key: str
    ability_key: str
    signal_key: str
    action: str
    confidence: float
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContextEffect:
    effect_type: str
    plan_key: str
    signal_key: str
    payload: dict[str, Any] = field(default_factory=dict)


@dataclass
class AppliedEffects:
    local_artifact_ids: list[str] = field(default_factory=list)
    artifact_command_ids: list[str] = field(default_factory=list)
    route_hint_count: int = 0
    review_hint_count: int = 0
    negative_cache_count: int = 0
    runtime_updates: int = 0
    summary_cache_count: int = 0
    source_fingerprint_cache_count: int = 0
    event_log_count: int = 0
    workspace_hint_count: int = 0
    project_scope_required_count: int = 0
    project_scope_required_local_artifact_ids: list[str] = field(
        default_factory=list
    )
    effect_counts: dict[str, int] = field(default_factory=dict)
