from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any, TypeVar

from ...contracts.utils import now_iso


@dataclass(frozen=True)
class GeneratedRevisionRef:
    revision: int
    content_hash: str

    def __post_init__(self) -> None:
        if self.revision < 1:
            raise ValueError("generated_revision_must_be_positive")
        if not self.content_hash:
            raise ValueError("generated_content_hash_required")

    @property
    def local_revision(self) -> int:
        return self.revision

    @property
    def canonical_revision(self) -> int:
        return self.revision


@dataclass
class LocalGeneratedAsset:
    route_scope: str
    local_resource_id: str
    resource_type: str
    owner_user_id: str
    manifest: dict[str, Any] = field(default_factory=dict)
    control_revision: int = 1
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass
class LocalGeneratedRevision:
    route_scope: str
    local_resource_id: str
    local_revision: int
    content: str
    local_content_hash: str
    processing_unit_id: str = ""
    parent_local_revision: int = 0
    base_local_content_hash: str = ""
    content_format: str = "markdown"
    governance_run_id: str = ""
    source_hashes: list[str] = field(default_factory=list)
    artifact_refs: list[str] = field(default_factory=list)
    route_payload: dict[str, Any] = field(default_factory=dict)
    generated_at: str = field(default_factory=now_iso)

    @property
    def resource_id(self) -> str:
        return self.local_resource_id

    @property
    def revision(self) -> int:
        return self.local_revision

    @property
    def content_hash(self) -> str:
        return self.local_content_hash

    @property
    def parent_revision(self) -> int:
        return self.parent_local_revision

    @property
    def base_content_hash(self) -> str:
        return self.base_local_content_hash


@dataclass
class LocalGeneratedHeads:
    route_scope: str
    local_resource_id: str
    generation: int = 0
    latest_local: GeneratedRevisionRef | None = None
    latest_local_confirmed: GeneratedRevisionRef | None = None
    updated_at: str = field(default_factory=now_iso)


@dataclass
class CanonicalBinding:
    route_scope: str
    local_resource_id: str
    binding_status: str = "local_only"
    canonical_resource_id: str = ""
    accepted_canonical_revision: int = 0
    accepted_canonical_content_hash: str = ""
    binding_action: str = "unchanged"
    proposal_id: str = ""
    proposal_payload_hash: str = ""
    receipt_cursor: int = 0
    updated_at: str = field(default_factory=now_iso)


@dataclass
class GeneratedChangeProposal:
    proposal_id: str
    route_scope: str
    local_resource_id: str
    local_revision: int
    local_content_hash: str
    proposed_content_body: str
    resource_type: str
    owner_user_id: str
    origin_endpoint_id: str
    proposal_payload_hash: str = ""
    canonical_resource_id: str = ""
    base_canonical_revision: int = 0
    base_canonical_content_hash: str = ""
    governed_scope_ref: str = ""
    expected_acl_version: int = 0
    observed_scope_lifecycle_epoch: int = 0
    route_payload: dict[str, Any] = field(default_factory=dict)
    source_fingerprints: list[str] = field(default_factory=list)
    governance_run_id: str = ""
    submitted_at: str = field(default_factory=now_iso)


@dataclass
class ProposalStatus:
    proposal_id: str
    proposal_payload_hash: str
    route_scope: str
    phase: str = "queued"
    attempts: int = 0
    worker_id: str = ""
    lease_token: str = ""
    lease_expires_at_epoch: int = 0
    retry_after_epoch: int = 0
    status_cursor: int = 0
    last_error: str = ""
    updated_at: str = field(default_factory=now_iso)


@dataclass
class GeneratedProposalReceipt:
    proposal_id: str
    proposal_payload_hash: str
    route_scope: str
    outcome: str
    engine_action: str
    route_decision_code: str
    binding_action: str
    owner_user_id: str = ""
    origin_endpoint_id: str = ""
    local_resource_id: str = ""
    local_revision: int = 0
    local_content_hash: str = ""
    canonical_resource_id: str = ""
    accepted_canonical_revision: int = 0
    accepted_canonical_content_hash: str = ""
    input_base_revision: int = 0
    input_base_content_hash: str = ""
    actual_committed_parent: int = 0
    reason: str = ""
    receipt_cursor: int = 0
    completed_at: str = field(default_factory=now_iso)


_T = TypeVar("_T")


def model_from_dict(model: type[_T], value: dict[str, Any]) -> _T:
    allowed = {item.name for item in fields(model)}
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(
            "generated_model_unknown_fields:"
            f"{model.__name__}:{','.join(unknown)}"
        )
    if model is GeneratedProposalReceipt:
        missing = sorted(allowed - set(value))
        if missing:
            raise ValueError(
                "generated_model_missing_fields:"
                f"{model.__name__}:{','.join(missing)}"
            )
    copied = dict(value)
    if model is LocalGeneratedHeads:
        for name in ("latest_local", "latest_local_confirmed"):
            raw = copied.get(name)
            if isinstance(raw, dict):
                copied[name] = model_from_dict(GeneratedRevisionRef, raw)
    return model(**copied)
