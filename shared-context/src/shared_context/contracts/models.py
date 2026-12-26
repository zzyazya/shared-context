from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal

from .utils import now_iso

ResourceSpace = Literal["personal", "workspace", "project", "team", "external"]
PublishState = Literal["draft", "private", "shared", "deprecated", "revoked"]
ContentMode = Literal["source_read", "owner_read_through", "snapshot_authorized", "reference_only"]
AccessStatus = Literal[
    "readable_now",
    "summary_only",
    "missing",
    "owner_offline",
    "needs_permission",
    "forbidden",
    "revoked",
    "stale",
    "invalid_request",
]
MAINTENANCE_JOB_SCHEMA_VERSION = "central_maintenance_job.v2"
WORKSPACE_RECORD_SCHEMA_VERSION = "workspace_record.v2"


@dataclass
class Identity:
    user_id: str
    local_device_id: str
    display_name: str = ""
    team_id: str = "default-team"
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)
    job_title: str = ""


@dataclass
class Device:
    local_device_id: str
    owner_user_id: str
    endpoint_id: str
    status: str = "online"
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass
class WorkspaceRecord:
    workspace_id: str
    root_path: str
    display_name: str
    schema_version: str = WORKSPACE_RECORD_SCHEMA_VERSION
    opened_by_agent: str = "unknown"
    vcs_root: str = ""
    boundary_policy: str = "opened_directory"
    scan_policy: str = "authorized_context_assets"
    enabled: bool = True
    enabled_as: str = "workspace"
    enable_generation: int = 0
    enabled_at: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass
class ProjectMaintainer:
    user_id: str
    role: str = "maintainer"
    added_by: str = ""
    added_at: str = field(default_factory=now_iso)


@dataclass
class ProjectRecord:
    project_id: str
    display_name: str
    aliases: list[str] = field(default_factory=list)
    workspace_ids: list[str] = field(default_factory=list)
    repo_fingerprints: list[str] = field(default_factory=list)
    governance_state: str = "private"
    access_principals: list[str] = field(default_factory=list)
    maintainers: list[ProjectMaintainer] = field(default_factory=list)
    member_user_ids: list[str] = field(default_factory=list)
    official_resource_ids: list[str] = field(default_factory=list)
    status: str = "active"
    created_by: str = ""
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass
class LocalPolicies:
    route_enabled: bool = True
    hook_observation_enabled: bool = True
    upload_enabled: bool = True
    share_enabled: bool = True
    workspace_index_enabled: bool = True
    artifact_index_enabled: bool = True
    owner_read_through_enabled: bool = True
    team_broker_enabled: bool = True
    snapshot_fallback_enabled: bool = True
    distill_enabled: bool = False
    remote_agent_interaction_enabled: bool = False
    collaboration_cli_permission_mode: str = "full_access"
    allowed_personal_asset_roots: list[str] = field(default_factory=list)
    blocked_patterns: list[str] = field(
        default_factory=lambda: [
            ".env",
            "*.local.*",
            ".ctx/**",
            ".share-context/**",
            ".shared-context/**",
            "node_modules/**",
            ".git/**",
            ".svn/**",
        ]
    )
    allowed_text_extensions: list[str] = field(
        default_factory=lambda: [".md", ".mdc", ".txt", ".rst", ".json", ".yaml", ".yml", ".toml"]
    )
    max_read_bytes: int = 32768


@dataclass
class ResourceSource:
    source_type: str
    locator: str = ""
    path_display: str = ""
    repo_fingerprint: str = ""
    relative_path: str = ""
    owner_endpoint_id: str = ""
    last_known_hash: str = ""
    last_seen_at: str = field(default_factory=now_iso)
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class ContentStrategy:
    mode: ContentMode = "source_read"
    snapshot_policy: str = "none"
    max_bytes: int = 32768
    allowed_load_modes: list[str] = field(default_factory=lambda: ["summary", "full_text"])


@dataclass
class AccessPolicy:
    discover: list[str] = field(default_factory=list)
    read: list[str] = field(default_factory=list)
    publish_state: PublishState = "private"
    permission_hint: str = ""
    expires_at: str = ""


@dataclass
class ContentIndex:
    summary: str = ""
    tags: list[str] = field(default_factory=list)
    intents: list[str] = field(default_factory=list)
    examples: list[str] = field(default_factory=list)


@dataclass
class ResourceQuality:
    confidence: float = 0.7
    review_state: str = "auto"
    last_verified_at: str = field(default_factory=now_iso)


@dataclass
class ResourceManifest:
    resource_id: str
    resource_type: str
    title: str
    owner_user_id: str
    space: ResourceSpace
    visibility: str
    source: ResourceSource
    content_strategy: ContentStrategy
    access: AccessPolicy
    content_index: ContentIndex
    workspace_id: str = ""
    description: str = ""
    quality: ResourceQuality = field(default_factory=ResourceQuality)
    status: PublishState = "private"
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)

@dataclass
class ContextEvent:
    actor_user_id: str
    action: str
    source: str
    workspace_path: str = ""
    resource_id: str = ""
    activation: str = "explicit_context"
    scope: str = "local"
    payload: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=now_iso)


@dataclass
class PolicyDecision:
    allowed: bool
    reason: str
    action: str
    actor_user_id: str = ""
    resource_id: str = ""


@dataclass
class MaintenanceJob:
    job_id: str
    job_type: str
    schema_version: str = MAINTENANCE_JOB_SCHEMA_VERSION
    status: str = "queued"
    reason: str = ""
    payload: dict[str, Any] = field(default_factory=dict)
    created_by: str = ""
    attempt_count: int = 0
    retry_after_epoch: int = 0
    created_at: str = field(default_factory=now_iso)
    updated_at: str = field(default_factory=now_iso)


@dataclass
class ReadResult:
    status: AccessStatus
    resource_id: str
    content: str = ""
    content_hash: str = ""
    loaded_mode: str = ""
    reason: str = ""
    source_boundary: str = ""
    truncated: bool = False
    source_complete: bool = False
    content_complete: bool = False
    at_source_end: bool = False
    start_line: int = 0
    end_line: int = 0
    total_lines: int = 0
    next_start_line: int = 0
    returned_bytes: int = 0
    source_total_bytes: int = 0
