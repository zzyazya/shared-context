from __future__ import annotations

import time
import re
from copy import deepcopy
from pathlib import Path
from typing import Any
from urllib.error import HTTPError

from ..contracts.audit import AuditLog
from ..contracts.auth import AuthManager
from ..contracts.config import (
    broker_token,
    broker_url,
    load_runtime_config,
    owner_endpoint_enrollment_credential,
    owner_endpoint_token,
    owner_endpoint_url,
    public_config,
)
from ..contracts.models import (
    ContentStrategy,
    ContextEvent,
    Identity,
    LocalPolicies,
    ProjectMaintainer,
    ProjectRecord,
    ReadResult,
    ResourceManifest,
)
from ..contracts.resource_planes import (
    ARTIFACT_REGISTRY_REQUIRED_REASON,
    GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
    GENERATED_ASSET_PROPOSAL_REQUIRED_REASON,
    is_artifact_registry_projection,
    is_artifact_registry_resource_id,
    is_forbidden_generic_file_projection,
    is_generated_asset_projection,
)
from .pack import build_context_pack
from ..contracts.policy import PolicyError, PolicyGate
from ..contracts.risk import blocks_full_read_for_risks, blocks_snapshot_for_risks, central_risk_flags, requires_confirmation_for_risks, risk_reason
from .recommendation import RecommendationEngine
from .search_cache import CentralSearchResultCache
from .source_reader import discover_context_inventory
from .state import LocalState, find_vcs_root, infer_workspace_id, repo_fingerprint_for_path
from .central_client import DisabledTeamClient, HttpTeamBrokerClient
from .artifact_inbox import ArtifactInbox
from .conversation_inbox import ConversationInbox
from .default_routes import build_default_route_registry
from .event_definitions import EventDefinitionError, event_default_interval, prepare_event_payload
from .event_admission import DurableEventAdmissionLedger
from .event_authority import ProducerExecutionAuthority
from .events import ContextEventDispatcher, summarize_route_results
from .hook_adapter import infer_workspace_path, normalize_agent_hook
from .plugin_llm import plugin_llm_doctor
from .route_registry import RouteRuntimeServices
from .artifact_registry import LocalArtifactRegistry
from .conversation_runtime import (
    ConversationGovernanceRuntime,
    DESIGN_OWNER_DIALOGUE_PROFILE,
    USER_WORK_ANCHOR_PROFILE,
)
from .generated_assets import GeneratedProposalOutbox, LocalGeneratedAssetRepository
from .governance_sync import GovernanceSyncService
from .user_distillation import (
    UserArtifactBindingReconciler,
    UserDistillationStore,
    UserGeneratedReceiptProjector,
    UserKnowledgeCommandService,
)
from .user_distillation.adapters import UserArtifactRegistryAdapter
from .lease_heartbeat import LeaseLostError, lease_heartbeat
from .llm_budget import (
    LocalLLMBudgetLedger,
    active_llm_deadline_monotonic,
    assert_llm_time_remaining,
    event_llm_time_budget_seconds,
    llm_budget_scope,
    pop_active_llm_budget_exhaustion,
)
from .window_activity import WindowActivityTracker
from ..contracts.governance import AuthenticatedPrincipal, GovernedScopeDirectory
from ..central.steward_llm import llm_doctor
from ..contracts.utils import make_id, now_iso, sha256_file, stable_id, to_plain
from ..version import __version__

CONTEXT_TRIGGER_SCHEMA_VERSION = "context_triggers.v1"
CONTEXT_EVENT_SCHEMA_VERSION = "context_events.v1"
CONTEXT_TRIGGER_CONFIGS: dict[str, dict[str, Any]] = {
    "explicit_refresh": {
        "default_min_interval_seconds": event_default_interval("explicit_refresh"),
        "description": "用户、Agent 或 CLI 明确要求刷新当前项目上下文。",
    },
    "service_reconcile": {
        "default_min_interval_seconds": event_default_interval("service_reconcile"),
        "description": "Sidecar 启动或恢复后，对已启用工作区做低频补偿刷新。",
    },
}


class LocalSidecar:
    def __init__(self, home: Path | None = None, team_home: Path | None = None):
        self.state = LocalState(home, team_home)
        self.paths = self.state.paths
        self.audit = AuditLog(self.paths)
        self.runtime_config = load_runtime_config(self.paths)
        central_url = broker_url(self.runtime_config)
        central_token = broker_token(self.runtime_config)
        self.team = HttpTeamBrokerClient(central_url, central_token) if central_url else DisabledTeamClient()
        self.owner_endpoint_url = owner_endpoint_url(self.runtime_config, central_url)
        self.owner_endpoint_token = owner_endpoint_token(self.runtime_config)
        self.owner_endpoint_enrollment_credential = (
            owner_endpoint_enrollment_credential(self.runtime_config)
        )
        if central_url and not self.owner_endpoint_token:
            self.owner_endpoint_token = AuthManager(self.paths).get_or_create_token()
        identity = self.state.get_identity()
        if central_url and identity is not None:
            self.team.bind_endpoint_principal(
                identity.local_device_id,
                self.owner_endpoint_token,
                identity.user_id,
                identity.team_id,
            )
        self.recommender = RecommendationEngine()
        self.conversation_inbox = ConversationInbox(self.state)
        self.artifact_inbox = ArtifactInbox(self.state)
        self.window_activity = WindowActivityTracker(self.state)
        self.llm_budget = LocalLLMBudgetLedger(self.paths.root)
        self.event_admission = DurableEventAdmissionLedger(self.paths.root)
        self.local_artifact_registry = LocalArtifactRegistry(self.paths.root)
        self.local_generated_assets = LocalGeneratedAssetRepository(
            self.paths,
            store=self.state.store,
        )
        self.generated_outboxes = {
            route_scope: GeneratedProposalOutbox(
                self.paths,
                route_scope,
                store=self.state.store,
                repository=self.local_generated_assets,
            )
            for route_scope in ("design_thinking", "user_distillation")
        }
        self.scope_directory = GovernedScopeDirectory(self.paths)
        self.user_distillation_store = UserDistillationStore(self.paths)
        self.user_knowledge_commands = UserKnowledgeCommandService(
            self.paths,
            repository=self.local_generated_assets,
            proposal_outbox=self.generated_outboxes["user_distillation"],
            artifact_registry=self.local_artifact_registry,
            scope_directory=self.scope_directory,
            policy_provider=self.state.get_policies,
            central_port=self.team if isinstance(self.team, HttpTeamBrokerClient) else None,
            store=self.user_distillation_store,
        )
        user_artifacts = UserArtifactRegistryAdapter(
            self.local_artifact_registry,
            self.state,
            self.scope_directory,
        )
        self.conversation_runtime = ConversationGovernanceRuntime(
            self.state,
            projection_profiles={
                "design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE,
                "user_distillation": USER_WORK_ANCHOR_PROFILE,
            },
            artifact_observers={
                "user_distillation": user_artifacts.observe_referenced_components
            },
        )
        self.governance_sync = GovernanceSyncService(
            central=self.team,
            generated_outboxes=self.generated_outboxes,
            artifact_registry=self.local_artifact_registry,
            scope_directory=self.scope_directory,
            policy_provider=self.state.get_policies,
            generated_receipt_projectors={
                "user_distillation": UserGeneratedReceiptProjector(
                    self.user_distillation_store,
                    self.local_generated_assets,
                )
            },
            artifact_binding_reconcilers={
                "user_distillation": UserArtifactBindingReconciler(
                    store=self.user_distillation_store,
                    repository=self.local_generated_assets,
                    proposal_outbox=self.generated_outboxes[
                        "user_distillation"
                    ],
                    artifacts=user_artifacts,
                    scope_directory=self.scope_directory,
                )
            },
        )
        route_services = RouteRuntimeServices(
            conversation_runtime=self.conversation_runtime,
            generated_repository=self.local_generated_assets,
            generated_outboxes=self.generated_outboxes,
            artifact_registry=self.local_artifact_registry,
            scope_directory=self.scope_directory,
        )
        self.route_registry = build_default_route_registry(self.state, route_services)
        self.event_dispatcher = ContextEventDispatcher(
            self.route_registry,
            producer_authority_verifier=(
                self.window_activity.assert_event_execution_authority
            ),
            llm_budget=self.llm_budget,
        )

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "shared-context",
            "version": __version__,
            "ctx_home": str(self.paths.root),
            "team_home": str(self.paths.team_root),
            "local_llm_budget": {
                "endpoint_daily_calls": self.llm_budget.endpoint_daily_calls,
                "workspace_daily_calls": self.llm_budget.workspace_daily_calls,
                "endpoint_explicit_reserved_calls": (
                    self.llm_budget.endpoint_explicit_reserved_calls
                ),
                "workspace_explicit_reserved_calls": (
                    self.llm_budget.workspace_explicit_reserved_calls
                ),
            },
            "central": {
                "configured": bool(central_url := broker_url(self.runtime_config)),
                "url": central_url,
                "transport": "http_broker" if central_url else "not_configured",
            },
        }

    def inspect_background_recovery(
        self,
        workspace_path: str = ".",
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        if workspace is None or not workspace.enabled:
            return {
                "status": "workspace_not_enabled",
                "workspace_path": workspace_path,
            }
        targets = self.window_activity.list_background_recovery_targets(
            workspace.workspace_id
        )
        target_count = len(targets["reliable_unknown_windows"]) + len(
            targets["permanent_anonymous_unknown_guards"]
        )
        return {
            "status": "ok",
            "workspace_id": workspace.workspace_id,
            "workspace_path": workspace.root_path,
            "target_count": target_count,
            "targets": targets,
            "background_admission": self.window_activity.background_admission(
                workspace.workspace_id
            ),
            "requires_explicit_confirmation": target_count > 0,
            "raw_text_included": False,
        }

    def confirm_background_recovery(
        self,
        workspace_path: str = ".",
        *,
        reason: str,
        window_id_hash: str = "",
        agent_name: str = "",
        guard_kind: str = "",
        expected_generation: int = 0,
        confirmed_by_user: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        if workspace is None or not workspace.enabled:
            return {
                "status": "workspace_not_enabled",
                "workspace_path": workspace_path,
            }
        if not confirmed_by_user:
            return {
                "status": "confirmation_required",
                "workspace_id": workspace.workspace_id,
                "reason": "explicit_user_confirmation_required",
                "targets": self.window_activity.list_background_recovery_targets(
                    workspace.workspace_id
                ),
            }
        result = self.window_activity.confirm_background_recovery(
            workspace.workspace_id,
            confirmed_by=identity.user_id,
            reason=reason,
            window_id_hash=window_id_hash,
            agent_name=agent_name,
            guard_kind=guard_kind,
            expected_generation=expected_generation,
        )
        allowed = result.get("status") == "recovered"
        self.audit.record(
            "window_background_recovery",
            identity.user_id,
            "confirm_background_recovery",
            "allow" if allowed else "deny",
            str(result.get("recovery_kind") or result.get("reason") or ""),
            payload={
                "workspace_id": workspace.workspace_id,
                "window_id_hash": window_id_hash,
                "agent_name": agent_name,
                "guard_kind": guard_kind,
                "expected_generation": int(expected_generation or 0),
                "recovery_id": str(result.get("recovery_id", "")),
                "confirmation_reason": str(reason)[:500],
                "cancelled_claim_count": int(
                    result.get("cancelled_claim_count", 0) or 0
                ),
            },
        )
        return {
            **result,
            "background_admission": self.window_activity.background_admission(
                workspace.workspace_id
            ),
            "remaining_targets": self.window_activity.list_background_recovery_targets(
                workspace.workspace_id
            ),
        }

    def get_background_recovery_status(
        self,
        recovery_id: str,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        receipt = self.window_activity.get_background_recovery_receipt(
            recovery_id
        )
        if receipt is None or receipt.get("confirmed_by") != identity.user_id:
            return {
                "status": "not_found",
                "recovery_id": recovery_id,
            }
        return {
            "status": "recovered",
            "recovery_id": recovery_id,
            "receipt": receipt,
            "raw_text_included": False,
        }

    def set_personal_permissions(
        self,
        preset: str = "unchanged",
        route_enabled: bool | None = None,
        hook_observation_enabled: bool | None = None,
        upload_enabled: bool | None = None,
        share_enabled: bool | None = None,
        workspace_index_enabled: bool | None = None,
        artifact_index_enabled: bool | None = None,
        owner_read_through_enabled: bool | None = None,
        team_broker_enabled: bool | None = None,
        snapshot_fallback_enabled: bool | None = None,
        distill_enabled: bool | None = None,
        allowed_personal_asset_roots: list[str] | None = None,
        append_personal_asset_roots: list[str] | None = None,
        remove_personal_asset_roots: list[str] | None = None,
        blocked_patterns: list[str] | None = None,
        allowed_text_extensions: list[str] | None = None,
        max_read_bytes: int | None = None,
        dry_run: bool = False,
        confirmed_by_user: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        before = self.state.get_policies()
        proposed = deepcopy(before)
        preset_name = (preset or "unchanged").strip()
        if preset_name not in PERSONAL_PERMISSION_PRESETS:
            return {
                "status": "invalid_request",
                "reason": "unknown_preset",
                "preset": preset_name,
                "allowed_presets": list(PERSONAL_PERMISSION_PRESETS),
                "scope": "local_personal_only",
                "not_team_permission": True,
            }
        if preset_name == "default":
            proposed = LocalPolicies()
        else:
            for field_name, value in PERSONAL_PERMISSION_PRESETS[preset_name].items():
                setattr(proposed, field_name, value)

        explicit_boolean_changes = {
            "route_enabled": route_enabled,
            "hook_observation_enabled": hook_observation_enabled,
            "upload_enabled": upload_enabled,
            "share_enabled": share_enabled,
            "workspace_index_enabled": workspace_index_enabled,
            "artifact_index_enabled": artifact_index_enabled,
            "owner_read_through_enabled": owner_read_through_enabled,
            "team_broker_enabled": team_broker_enabled,
            "snapshot_fallback_enabled": snapshot_fallback_enabled,
            "distill_enabled": distill_enabled,
        }
        for field_name, value in explicit_boolean_changes.items():
            if value is not None:
                setattr(proposed, field_name, bool(value))

        root_validation = normalize_personal_roots(allowed_personal_asset_roots or [])
        append_validation = normalize_personal_roots(append_personal_asset_roots or [])
        remove_validation = normalize_personal_roots(remove_personal_asset_roots or [])
        invalid_roots = [*root_validation["rejected"], *append_validation["rejected"], *remove_validation["rejected"]]
        if invalid_roots:
            return {
                "status": "invalid_request",
                "reason": "unsafe_or_empty_personal_asset_root",
                "rejected_roots": invalid_roots,
                "scope": "local_personal_only",
                "not_team_permission": True,
            }
        if allowed_personal_asset_roots is not None:
            proposed.allowed_personal_asset_roots = root_validation["accepted"]
        if append_personal_asset_roots is not None:
            proposed.allowed_personal_asset_roots = unique_strings([*proposed.allowed_personal_asset_roots, *append_validation["accepted"]])
        if remove_personal_asset_roots is not None:
            to_remove = set(remove_validation["accepted"])
            proposed.allowed_personal_asset_roots = [item for item in proposed.allowed_personal_asset_roots if item not in to_remove]
        if blocked_patterns is not None:
            proposed.blocked_patterns = protected_blocked_patterns(blocked_patterns)
        if allowed_text_extensions is not None:
            proposed.allowed_text_extensions = normalize_extensions(allowed_text_extensions)
        if max_read_bytes is not None:
            if max_read_bytes < 1024 or max_read_bytes > 1024 * 1024:
                return {
                    "status": "invalid_request",
                    "reason": "max_read_bytes_out_of_range",
                    "min": 1024,
                    "max": 1024 * 1024,
                    "scope": "local_personal_only",
                    "not_team_permission": True,
                }
            proposed.max_read_bytes = int(max_read_bytes)

        changed = policy_diff(before, proposed)
        base = {
            "scope": "local_personal_only",
            "not_team_permission": True,
            "does_not_modify_team_roles": True,
            "does_not_modify_project_maintainers": True,
            "does_not_modify_central_acl": True,
            "preset": preset_name,
            "identity": identity_payload(identity),
            "before": to_plain(before),
            "after": to_plain(proposed),
            "changed_fields": changed,
            "policy_logic": personal_permission_logic(proposed),
            "allowed_next_actions": ["recommend_context_resources", "doctor_context"],
        }
        if not changed:
            return {
                **base,
                "status": "ok",
                "updated": False,
                "requires_user_confirmation": False,
                "ai_message": "当前个人权限没有变化。这个工具只查看或调整本机个人权限，不修改团队权限。",
            }
        if dry_run:
            return {
                **base,
                "status": "preview",
                "updated": False,
                "requires_user_confirmation": False,
                "ai_message": "这是个人权限变更预览，尚未写入。请向用户确认后再用 confirmed_by_user=true 调用。",
            }
        if not confirmed_by_user:
            return {
                **base,
                "status": "confirmation_required",
                "updated": False,
                "requires_user_confirmation": True,
                "ai_message": "这些变更只会写入本机个人权限。请先用自然语言向用户复述 changed_fields，并取得明确确认，再带 confirmed_by_user=true 调用。",
            }
        self.state.save_policies(proposed)
        self.audit.record(
            "set_personal_permissions",
            actor_user_id=identity.user_id if identity else "local_user",
            action="manage_personal_permissions",
            decision="allow",
            reason="local_policy_updated",
            payload={
                "preset": preset_name,
                "changed_fields": list(changed),
                "scope": "local_personal_only",
                "not_team_permission": True,
            },
        )
        return {
            **base,
            "status": "ok",
            "updated": True,
            "requires_user_confirmation": False,
            "ai_message": "已更新本机个人权限。团队角色、项目负责人和中央服资源 ACL 没有被修改。",
        }

    def ensure_workspace_ready(self, workspace_path: str = ".", user_id_hint: str = "") -> dict[str, Any]:
        probe = self.probe_workspace(workspace_path)
        if probe["status"] != "ok":
            return probe
        identity = self.state.get_identity()
        workspace = self.state.find_workspace(workspace_path=Path(probe["workspace_root"]), exact=True)
        containing = self.state.find_workspace(workspace_path=Path(probe["workspace_root"]), exact=False) if workspace is None else None
        if workspace and workspace.enabled_as == "dismissed":
            return {
                "status": "dismissed",
                "requires_user_confirmation": False,
                "identity": identity_payload(identity),
                "workspace": probe,
                "ai_message": "用户此前选择不启用该工作区；除非再次明确输入 @shared-context setup，否则不要打扰。",
                "allowed_next_actions": ["do_nothing", "setup_workspace_on_explicit_request"],
            }
        if identity is None and not user_id_hint:
            return {
                "status": "identity_required",
                "requires_user_confirmation": False,
                "identity": {"exists": False, "user_id": None, "recommended_user_id": None},
                "workspace": probe,
                "ai_message": "shared-context 尚未初始化身份。请询问用户要使用的 user_id 后再调用 setup_workspace。user_id 必须为 gz 加 4 位数字，例如 gz1270。",
                "allowed_next_actions": ["ask_user_id"],
                "agent_setup_flow": agent_setup_flow(probe, identity, user_id_hint=user_id_hint),
            }
        if identity and workspace and workspace.enabled:
            return {
                "status": "ready",
                "requires_user_confirmation": False,
                "identity": identity_payload(identity),
                "workspace": {**probe, "workspace_id": workspace.workspace_id},
                "resource_count": len([item for item in self.state.list_resources() if item.workspace_id == workspace.workspace_id]),
                "ai_message": "shared-context 已就绪，可以推荐或加载当前工作区上下文。",
                "allowed_next_actions": ["recommend_context_resources", "get_context_pack", "doctor_context"],
            }
        required_steps = []
        if identity is None:
            required_steps.append("register_identity")
        if workspace is None or not workspace.enabled:
            required_steps.append("enable_workspace")
        message = "检测到当前目录可作为 shared-context 工作区，但尚未完成启用。"
        if containing:
            message = "当前目录位于已启用上层工作区内；请确认是否按当前 Agent 打开的目录单独启用。"
        return {
            "status": "setup_required",
            "requires_user_confirmation": False,
            "identity": {
                "exists": identity is not None,
                "user_id": identity.user_id if identity else None,
                "recommended_user_id": user_id_hint or (identity.user_id if identity else None),
            },
            "workspace": {
                **probe,
                "containing_workspace_id": containing.workspace_id if containing else None,
                "containing_workspace_root": containing.root_path if containing else None,
            },
            "setup": {
                "required_steps": required_steps,
                "can_setup_now": bool(user_id_hint or identity),
                "suggested_workspace_id": probe["suggested_workspace_id"],
                "suggested_display_name": probe["suggested_display_name"],
            },
            "ai_message": message,
            "allowed_next_actions": ["ask_user_id", "setup_workspace"] if identity is None else ["setup_workspace"],
            "agent_setup_flow": agent_setup_flow(probe, identity, user_id_hint=user_id_hint, containing_workspace=containing),
        }

    def setup_identity(
        self,
        user_id: str,
        display_name: str = "",
        team_id: str = "",
    ) -> dict[str, Any]:
        try:
            identity = self.state.register_identity(user_id, display_name=display_name, team_id=team_id)
        except ValueError as exc:
            reason = str(exc)
            immutable_binding = reason.startswith("local_identity_")
            return {
                "status": "conflict" if immutable_binding else "invalid_request",
                "reason": reason,
                "user_id": user_id,
                "expected_format": "" if immutable_binding else "gz####",
                "allowed_next_actions": (
                    ["use_separate_local_state"]
                    if immutable_binding
                    else ["ask_user_id"]
                ),
            }
        registration = self._register_owner_endpoint(identity)
        central_ready = registration.get("status") == "ok"
        scope_sync = None
        if central_ready and not isinstance(self.team, DisabledTeamClient):
            try:
                scope_sync = self.governance_sync.sync_scopes(identity)
            except Exception as exc:
                scope_sync = {
                    "status": "central_unavailable",
                    "reason": f"{type(exc).__name__}:{exc}",
                }
        self.audit.record(
            "setup_identity",
            identity.user_id,
            "setup_identity",
            "allow",
            "identity_registered_without_workspace",
            payload={"team_id": identity.team_id, "workspace_enabled": False},
        )
        return {
            "status": "ready",
            "requires_user_confirmation": False,
            "identity": identity_payload(identity),
            "workspace": {"enabled": False, "required_for_central_usage": False},
            "capability_mode": "team" if central_ready else "local_only",
            "central_registration": registration,
            "scope_sync": scope_sync,
            "ai_message": (
                "shared-context 身份和中央 endpoint 已就绪。可以直接搜索、检查和读取中央服可见资源；只有要治理/上传当前项目资产时才需要启用项目。"
                if central_ready
                else "shared-context 本机身份已就绪，但中央 endpoint 尚未登记；本机 workspace、索引和推荐能力可继续使用，团队搜索、上传与跨设备治理会保持关闭，直到管理员签发并配置匹配的一次性 enrollment credential。"
            ),
            "allowed_next_actions": [
                "recommend_context_resources",
                "list_context_resources",
                "inspect_context_resource",
                "read_context_resource",
                "get_context_pack",
            ],
        }

    def setup_workspace(
        self,
        workspace_path: str = ".",
        user_id: str = "",
        display_name: str = "",
        team_id: str = "",
        workspace_id: str = "",
        opened_by_agent: str = "unknown",
        confirmed_by_user: bool = False,
        force: bool = False,
    ) -> dict[str, Any]:
        probe = self.probe_workspace(workspace_path)
        if probe["status"] != "ok":
            return probe
        identity = self.state.get_identity()
        existing = self.state.find_workspace(workspace_path=Path(probe["workspace_root"]), exact=True)
        if existing and existing.enabled and identity and not force:
            if user_id and user_id != identity.user_id:
                return {
                    "status": "conflict",
                    "reason": "local_identity_owner_is_immutable",
                    "workspace": probe,
                    "allowed_next_actions": ["use_separate_local_state"],
                }
            if team_id and team_id != identity.team_id:
                return {
                    "status": "conflict",
                    "reason": "local_identity_team_is_immutable",
                    "workspace": probe,
                    "allowed_next_actions": ["use_separate_local_state"],
                }
            registration = self._register_owner_endpoint(identity)
            return {
                "status": "ready",
                "already_enabled": True,
                "index_skipped": True,
                "requires_user_confirmation": False,
                "identity": identity_payload(identity),
                "workspace": to_plain(existing),
                "capability_mode": (
                    "team" if registration.get("status") == "ok" else "local_only"
                ),
                "central_registration": registration,
                "allowed_next_actions": ["recommend_context_resources", "get_context_pack"],
            }
        event = ContextEvent(
            actor_user_id=user_id or (identity.user_id if identity else ""),
            action="setup_workspace",
            source="local_sidecar",
            workspace_path=probe["workspace_root"],
            payload={"confirmed_by_user": confirmed_by_user},
        )
        try:
            PolicyGate(self.state.get_policies()).require(event, identity=identity)
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "reason": str(exc),
                "requires_user_confirmation": False,
                "workspace": probe,
                "allowed_next_actions": ["setup_workspace"],
                "agent_setup_flow": agent_setup_flow(probe, identity, user_id_hint=user_id),
            }
        try:
            if identity is None:
                if not user_id:
                    return {
                        "status": "identity_required",
                        "requires_user_confirmation": False,
                        "workspace": probe,
                        "ai_message": "需要先提供 user_id。user_id 必须为 gz 加 4 位数字，例如 gz1270。",
                        "allowed_next_actions": ["ask_user_id"],
                        "agent_setup_flow": agent_setup_flow(probe, identity, user_id_hint=user_id),
                    }
                identity = self.state.register_identity(user_id, display_name=display_name, team_id=team_id)
            elif user_id or display_name or team_id:
                identity = self.state.register_identity(
                    user_id or identity.user_id,
                    display_name=display_name or identity.display_name,
                    team_id=team_id or identity.team_id,
                )
        except ValueError as exc:
            reason = str(exc)
            immutable_binding = reason.startswith("local_identity_")
            return {
                "status": "conflict" if immutable_binding else "invalid_request",
                "reason": reason,
                "requires_user_confirmation": False,
                "workspace": probe,
                "allowed_next_actions": (
                    ["use_separate_local_state"]
                    if immutable_binding
                    else ["ask_user_id"]
                ),
            }
        workspace = self.state.enable_workspace(
            Path(probe["workspace_root"]),
            workspace_id=workspace_id or probe["suggested_workspace_id"],
            display_name=display_name or probe["suggested_display_name"],
            opened_by_agent=opened_by_agent,
        )
        index_result = self.emit_context_event(
            workspace.root_path,
            event_name="workspace_enabled",
            source="workspace_setup",
        )
        registration = self._register_owner_endpoint(identity)
        self.audit.record("setup_workspace", identity.user_id, "setup_workspace", "allow", "workspace_enabled", payload={"workspace_id": workspace.workspace_id})
        return {
            "status": "ready",
            "requires_user_confirmation": False,
            "identity": identity_payload(identity),
            "workspace": to_plain(workspace),
            "capability_mode": (
                "team" if registration.get("status") == "ok" else "local_only"
            ),
            "central_registration": registration,
            "index": index_result,
            "allowed_next_actions": ["recommend_context_resources", "get_context_pack", "doctor_context"],
        }

    def dismiss_workspace_setup(self, workspace_path: str = ".", decision: str = "dismissed", reason: str = "") -> dict[str, Any]:
        probe = self.probe_workspace(workspace_path)
        if probe["status"] != "ok":
            return probe
        workspace = self.state.mark_workspace_decision(Path(probe["workspace_root"]), decision=decision)
        self.audit.record("dismiss_workspace", action="dismiss_workspace", decision="allow", reason=reason, payload={"workspace_id": workspace.workspace_id})
        return {"status": decision, "workspace": to_plain(workspace), "allowed_next_actions": ["do_nothing"]}

    def probe_workspace(self, workspace_path: str = ".") -> dict[str, Any]:
        raw = Path(workspace_path).expanduser()
        if not raw.exists():
            return {"status": "blocked_or_risky", "reason": "workspace_path_missing", "workspace_path": str(raw)}
        root = raw.resolve().parent if raw.is_file() else raw.resolve()
        markers = discover_probe_markers(root)
        project_like = bool(markers or find_vcs_root(root))
        return {
            "status": "ok",
            "workspace_path": str(raw.resolve()),
            "workspace_root": str(root),
            "root_reason": "file_parent" if raw.is_file() else "opened_directory",
            "boundary_policy": "opened_directory",
            "project_like": project_like,
            "signals": {
                "vcs_root": str(find_vcs_root(root) or ""),
                "marker_files": markers,
                "marker_count": len(markers),
            },
            "suggested_workspace_id": infer_workspace_id(root),
            "suggested_display_name": root.name or infer_workspace_id(root),
        }

    def emit_context_event(
        self,
        workspace_path: str = ".",
        event_name: str = "index_workspace",
        source: str = "local_sidecar",
        payload: dict[str, Any] | None = None,
        activation: str = "explicit_context",
        execution_guard: Any | None = None,
    ) -> dict[str, Any]:
        identity = self.state.require_identity()
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        if workspace is None or not workspace.enabled:
            return {"status": "workspace_not_enabled", "workspace_path": workspace_path}
        try:
            event_payload = prepare_event_payload(event_name, payload)
        except EventDefinitionError as exc:
            return {
                "status": "invalid_event",
                "reason": str(exc),
                "event_name": event_name,
            }
        event = ContextEvent(
            identity.user_id,
            event_name,
            source,
            workspace_path=workspace.root_path,
            activation=activation,
            payload=event_payload,
        )
        result = self.event_dispatcher.dispatch(
            event,
            identity,
            workspace,
            self.state.get_policies(),
            execution_guard=execution_guard,
        )
        self.audit.record(
            "context_event_dispatch",
            identity.user_id,
            event_name,
            "allow",
            "context_event_dispatched",
            payload={
                "workspace_id": workspace.workspace_id,
                "source": source,
                "routes_executed": result.get("routes_executed", 0),
                "routes_considered": result.get("routes_considered", []),
            },
        )
        return result

    def emit_agent_hook_events(
        self,
        agent_name: str,
        native_hook_event: str,
        raw_input: dict[str, Any] | None = None,
        workspace_path: str = "",
        window_activity_pre_recorded: bool = False,
        observed_order: int | None = None,
    ) -> dict[str, Any]:
        payload = raw_input or {}
        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "skipped",
                "reason": "identity_required",
                "agent_name": agent_name,
                "native_hook_event": native_hook_event,
                "normalized_event_count": 0,
                "early_skipped": True,
            }
        policies = self.state.get_policies()
        inferred_workspace_path = infer_workspace_path(payload, workspace_path)
        hook_workspace = self.state.find_workspace(workspace_path=Path(inferred_workspace_path), exact=False)
        if hook_workspace is None or not hook_workspace.enabled:
            return {
                "status": "skipped",
                "reason": "workspace_not_enabled",
                "agent_name": agent_name,
                "native_hook_event": native_hook_event,
                "normalized_event_count": 0,
                "workspace_path": inferred_workspace_path,
                "early_skipped": True,
                "does_not_cache_raw_text": True,
            }
        normalized_events = normalize_agent_hook(
            agent_name,
            native_hook_event,
            payload,
            hook_workspace.root_path,
            observed_order=observed_order,
        )
        if not normalized_events:
            return {
                "status": "ok",
                "reason": "no_normalized_events",
                "agent_name": agent_name,
                "native_hook_event": native_hook_event,
                "results": [],
            }
        # Activity generation is the first durable effect after normalization.
        # Capture/transcript IO may block; it must never leave a prompt start
        # invisible to the silence claimer during that interval.
        if not window_activity_pre_recorded:
            self._record_window_activity(hook_workspace, normalized_events[0].payload)
        if not policies.hook_observation_enabled:
            return {
                "status": "skipped",
                "reason": "hook_observation_disabled",
                "agent_name": agent_name,
                "native_hook_event": native_hook_event,
                "normalized_event_count": len(normalized_events),
                "activity_recorded": True,
                "early_skipped": True,
                "does_not_cache_raw_text": True,
            }
        if not policies.route_enabled:
            return {
                "status": "skipped",
                "reason": "route_disabled",
                "agent_name": agent_name,
                "native_hook_event": native_hook_event,
                "normalized_event_count": len(normalized_events),
                "activity_recorded": True,
                "early_skipped": True,
                "does_not_cache_raw_text": True,
            }
        direct_artifact_capture: dict[str, Any] = {"status": "not_enabled", "captured_count": 0, "results": []}
        if policies.artifact_index_enabled:
            artifact_candidates = [
                {
                    **item.payload,
                    "agent_name": agent_name,
                    "provenance": str(item.payload.get("agent_change_provenance") or ""),
                }
                for item in normalized_events
                if item.event_name == "agent_document_candidate_changed"
                and item.payload.get("agent_change_provenance") in {
                    "agent_after_file_edit_hook",
                    "agent_tool_mutation",
                    "agent_reported_modified_files",
                }
            ]
            direct_artifact_capture = self.artifact_inbox.capture_observations(
                hook_workspace,
                artifact_candidates,
                default_agent_name=agent_name,
                default_provenance=f"{agent_name}_hook",
                coverage="direct_hook",
            )
        inbox_capture = self.conversation_inbox.capture(
            agent_name=agent_name,
            native_hook_event=native_hook_event,
            raw_input=payload,
            workspace=hook_workspace,
            safe_refs=normalized_events[0].payload,
            identity=identity,
        )
        transcript_capture = self.conversation_inbox.capture_transcript_delta(
            agent_name=agent_name,
            native_hook_event=native_hook_event,
            raw_input=payload,
            workspace=hook_workspace,
            safe_refs=normalized_events[0].payload,
            identity=identity,
        )
        transcript_artifact_capture: dict[str, Any] = {"status": "not_enabled", "captured_count": 0, "results": []}
        if policies.artifact_index_enabled:
            transcript_artifact_capture = self.artifact_inbox.capture_observations(
                hook_workspace,
                list(transcript_capture.get("artifact_observations", [])),
                default_agent_name=agent_name,
                default_provenance=f"{agent_name}_transcript_delta",
                coverage="steady_state_transcript_delta",
            )
        captured_count = int(inbox_capture.get("captured_count", 0) or 0) + int(
            transcript_capture.get("captured_count", 0) or 0
        )
        inbox_high_watermark = max(
            int(inbox_capture.get("inbox_high_watermark", 0) or 0),
            int(transcript_capture.get("inbox_high_watermark", 0) or 0),
        )
        direct_status = str(inbox_capture.get("status", ""))
        transcript_status = str(transcript_capture.get("status", ""))
        capture_status = (
            direct_status
            if int(inbox_capture.get("captured_count", 0) or 0) or direct_status == "duplicate"
            else transcript_status
            if int(transcript_capture.get("captured_count", 0) or 0)
            else direct_status
            if direct_status not in {"", "no_supported_text"}
            else transcript_status or direct_status or "unavailable"
        )
        inbox_event_fields = {
            "inbox_ref_id": str(inbox_capture.get("inbox_ref_id") or transcript_capture.get("inbox_ref_id") or ""),
            "inbox_high_watermark": inbox_high_watermark,
            "inbox_capture_status": capture_status,
            "inbox_raw_text_included": False,
        }
        for item in normalized_events:
            item.payload.update(inbox_event_fields)
        results: list[dict[str, Any]] = []
        for item in normalized_events:
            workspace = hook_workspace
            event_key = context_event_key(item.event_name)
            admission = self.event_admission.claim(
                admission_kind="hook_event",
                workspace_id=workspace.workspace_id,
                event_key=event_key,
                min_interval_seconds=item.min_interval_seconds,
                force=False,
            )
            if admission.get("status") != "claimed":
                results.append(
                    {
                        "status": "skipped",
                        "reason": str(admission.get("status")),
                        "event_name": item.event_name,
                        "workspace_id": workspace.workspace_id,
                        "workspace_path": workspace.root_path,
                        "age_seconds": admission.get("age_seconds"),
                        "min_interval_seconds": item.min_interval_seconds,
                        "event_admission": admission,
                    }
                )
                continue
            lease_token = str(admission["lease_token"])
            renew_admission = lambda: self.event_admission.renew(
                admission_kind="hook_event",
                workspace_id=workspace.workspace_id,
                event_key=event_key,
                lease_token=lease_token,
            )
            try:
                with lease_heartbeat(
                    renew_admission,
                    interval_seconds=30.0,
                ) as admission_guard:
                    def assert_admission() -> None:
                        admission_guard.assert_owned()
                        if not renew_admission():
                            admission_guard.mark_lost()
                            raise LeaseLostError("hook_event_admission_lease_lost")

                    dispatch_result = self._dispatch_context_event(
                        identity=identity,
                        workspace=workspace,
                        event_name=item.event_name,
                        source=item.payload.get(
                            "event_source", f"{agent_name}_hook"
                        ),
                        payload={
                            **item.payload,
                            "workspace_id": workspace.workspace_id,
                            "min_interval_seconds": item.min_interval_seconds,
                            "throttle_scope": "workspace_event",
                        },
                        activation=item.activation,
                        execution_guard=assert_admission,
                    )
                    assert_admission()
                completion = self.event_admission.complete(
                    admission_kind="hook_event",
                    workspace_id=workspace.workspace_id,
                    event_key=event_key,
                    lease_token=lease_token,
                    success=True,
                )
                if completion.get("status") != "completed":
                    raise LeaseLostError("hook_event_admission_completion_lost")
            except Exception as exc:
                self.event_admission.complete(
                    admission_kind="hook_event",
                    workspace_id=workspace.workspace_id,
                    event_key=event_key,
                    lease_token=lease_token,
                    success=False,
                    error=f"{type(exc).__name__}:{exc}",
                )
                raise
            self._record_context_event_run(
                workspace=workspace,
                event_name=item.event_name,
                dispatch_result=dispatch_result,
                source=item.payload.get("event_source", f"{agent_name}_hook"),
                min_interval_seconds=item.min_interval_seconds,
            )
            results.append(
                {
                    "status": "ok",
                    "event_name": item.event_name,
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "dispatch_result": dispatch_result,
                    "event_admission": {
                        **admission,
                        "completion": completion,
                    },
                }
            )
        artifact_captured_count = int(direct_artifact_capture.get("captured_count", 0) or 0) + int(
            transcript_artifact_capture.get("captured_count", 0) or 0
        )
        return {
            "status": "ok",
            "agent_name": agent_name,
            "native_hook_event": native_hook_event,
            "normalized_event_count": len(normalized_events),
            "emitted_count": len([item for item in results if item.get("status") == "ok"]),
            "skipped_count": len([item for item in results if item.get("status") == "skipped"]),
            "results": results,
            "does_not_cache_raw_text": True,
            "hook_inbox": {
                **inbox_event_fields,
                "captured_count": captured_count,
                "raw_text_stored_only_in_local_queue": bool(captured_count),
                "transcript_capture_status": str(transcript_capture.get("status", "")),
            },
            "artifact_inbox": {
                "captured_count": artifact_captured_count,
                "direct": direct_artifact_capture,
                "transcript_delta": transcript_artifact_capture,
                "pending_count": self.artifact_inbox.pending_count(hook_workspace.workspace_id),
                "capture_precedes_event_throttle": True,
                "stores_file_content": False,
                "stores_patch_content": False,
            },
        }

    def _record_window_activity(self, workspace: Any, payload: dict[str, Any]) -> None:
        self.window_activity.record(workspace, payload)

    def manage_user_knowledge(
        self,
        command_id: str,
        operation: str,
        *,
        target_identity_kind: str = "",
        local_resource_id: str = "",
        canonical_resource_id: str = "",
        requested_resource_type: str = "",
        expected_revision: int = 0,
        expected_content_hash: str = "",
        expected_head_generation: int = 0,
        expected_lifecycle_epoch: int = 0,
        scope_ref: str = "",
        expected_acl_version: int = 0,
        expected_scope_lifecycle_epoch: int = 0,
        expected_grant_id: str = "",
        structured_patch_or_owner_text: str = "",
        draft_card: dict[str, Any] | None = None,
        evidence_claim_ids: list[str] | None = None,
        expected_ledger_revisions: list[int] | None = None,
        affected_card_controls: list[dict[str, Any]] | None = None,
        component_control: dict[str, Any] | None = None,
        card_evidence_mode: str = "detach_only",
    ) -> dict[str, Any]:
        """Apply one explicit Owner Knowledge command as the local owner.

        Owner identity is derived only from the authenticated local Identity and
        endpoint.  Owner-authored text is intentionally not written to AuditLog.
        """

        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "identity_required",
                "reason": "shared_context_identity_required",
            }
        target_ref: dict[str, str] = {}
        if target_identity_kind:
            if target_identity_kind == "local_generated_asset" and local_resource_id and not canonical_resource_id:
                target_ref = {
                    "identity_kind": target_identity_kind,
                    "local_resource_id": local_resource_id,
                }
            elif target_identity_kind == "canonical_generated_asset" and canonical_resource_id and not local_resource_id:
                target_ref = {
                    "identity_kind": target_identity_kind,
                    "canonical_resource_id": canonical_resource_id,
                }
            else:
                return {
                    "status": "invalid_request",
                    "reason": "owner_knowledge_target_identity_invalid",
                }
        elif local_resource_id or canonical_resource_id:
            return {
                "status": "invalid_request",
                "reason": "owner_knowledge_target_kind_required",
            }
        intent: dict[str, Any] = {
            "command_id": command_id,
            "operation": operation,
            "target_resource_ref": target_ref,
            "requested_resource_type": requested_resource_type,
            "expected_revision": expected_revision,
            "expected_content_hash": expected_content_hash,
            "expected_head_generation": expected_head_generation,
            "expected_lifecycle_epoch": expected_lifecycle_epoch,
            "scope_ref": scope_ref,
            "expected_acl_version": expected_acl_version,
            "expected_scope_lifecycle_epoch": expected_scope_lifecycle_epoch,
            "expected_grant_id": expected_grant_id,
            "structured_patch_or_owner_text": structured_patch_or_owner_text,
            "evidence_claim_ids": list(evidence_claim_ids or []),
            "expected_ledger_revisions": list(expected_ledger_revisions or []),
            "affected_card_controls": list(affected_card_controls or []),
            "component_control": dict(component_control or {}),
            "card_evidence_mode": card_evidence_mode,
        }
        if draft_card is not None:
            intent["draft_card"] = dict(draft_card)
        principal = AuthenticatedPrincipal.from_identity(identity)
        try:
            return self.user_knowledge_commands.submit(principal, intent)
        except PermissionError as exc:
            return {"status": "forbidden", "reason": str(exc), "command_id": command_id}
        except (TypeError, ValueError) as exc:
            return {"status": "invalid_request", "reason": str(exc), "command_id": command_id}

    def retry_user_knowledge_command(self, command_id: str) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "shared_context_identity_required"}
        try:
            return self.user_knowledge_commands.retry(
                AuthenticatedPrincipal.from_identity(identity),
                command_id,
            )
        except FileNotFoundError as exc:
            return {"status": "not_found", "reason": str(exc), "command_id": command_id}
        except PermissionError as exc:
            return {"status": "forbidden", "reason": str(exc), "command_id": command_id}
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc), "command_id": command_id}

    def get_user_knowledge_command_status(self, command_id: str) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "shared_context_identity_required"}
        current = self.user_distillation_store.get_owner_command(command_id)
        if current is None or current.get("owner_user_id") != identity.user_id:
            return {"status": "not_found", "command_id": command_id}
        result = {
            "status": "ok",
            "command_id": command_id,
            "operation": current.get("operation", ""),
            "phase": current.get("phase", ""),
            "status_cursor": int(current.get("status_cursor", 0) or 0),
            "reason": current.get("reason", ""),
            "updated_at": current.get("updated_at", ""),
            "receipt": current.get("receipt"),
        }
        deletion = self.user_distillation_store.deletion_status(command_id)
        if deletion is not None:
            result["deletion_status"] = deletion
        return result

    def run_background_maintenance_once(self) -> dict[str, Any]:
        try:
            conversation_retention = self._run_conversation_retention_once()
            retention_failure: dict[str, str] | None = None
        except Exception as exc:
            retention_failure = {
                "status": "error",
                "stage": "conversation_retention",
                "reason": f"{type(exc).__name__}:{exc}",
                "retry_required": True,
            }
            conversation_retention = retention_failure
        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "partial" if retention_failure else "skipped",
                "reason": "identity_required",
                "conversation_retention": conversation_retention,
                "stage_failures": [retention_failure] if retention_failure else [],
            }
        stage_failures: list[dict[str, str]] = (
            [retention_failure] if retention_failure else []
        )

        def run_stage(name: str, operation) -> Any:
            try:
                return operation()
            except Exception as exc:
                failure = {
                    "status": "error",
                    "stage": name,
                    "reason": f"{type(exc).__name__}:{exc}",
                    "retry_required": True,
                }
                stage_failures.append(failure)
                return failure

        if isinstance(self.team, DisabledTeamClient):
            sync = {"status": "central_not_configured"}
            owner_purge = {"status": "central_not_configured"}
            owner_controls = {"status": "central_not_configured"}
        else:
            registration = run_stage(
                "endpoint_registration",
                lambda: self._register_owner_endpoint(identity),
            )
            if registration.get("status") == "ok":
                owner_purge = run_stage(
                    "owner_purge",
                    lambda: self._process_owner_purge_directives(identity),
                )
                sync = run_stage(
                    "governance_sync",
                    lambda: self.governance_sync.sync_once(identity),
                )
                owner_controls = run_stage(
                    "owner_controls",
                    lambda: self.user_knowledge_commands.reconcile_pending(
                        AuthenticatedPrincipal.from_identity(identity)
                    ),
                )
            else:
                owner_purge = {
                    "status": "authenticated_endpoint_required",
                    "registration": registration,
                }
                sync = dict(owner_purge)
                owner_controls = dict(owner_purge)
        # Owner deletion takes priority over low-frequency route maintenance.
        # A throttled (or slow) reconcile must never defer a pending purge ack.
        maintenance_deadline = (
            time.monotonic()
            + event_llm_time_budget_seconds("service_reconcile")
        )
        with llm_budget_scope(
            self.llm_budget,
            owner_user_id=identity.user_id,
            workspace_id="",
            event_action="service_reconcile",
            deadline_monotonic=maintenance_deadline,
        ):
            silence = run_stage(
                "window_long_silence",
                lambda: self._emit_long_silence_events(identity),
            )
            silence_maintenance_coverage = (
                self._cover_service_reconcile_with_silence(silence)
                if isinstance(silence, list)
                else []
            )
            reconcile = run_stage(
                "service_reconcile",
                lambda: self.run_context_triggers(
                    trigger_name="service_reconcile",
                    all_workspaces=True,
                ),
            )
        if isinstance(reconcile, dict) and reconcile.get("status") == "partial":
            stage_failures.append(
                {
                    "status": "error",
                    "stage": "service_reconcile",
                    "reason": "workspace_or_route_partial_failure",
                    "retry_required": True,
                }
            )
        return {
            "status": "partial" if stage_failures else "ok",
            "silence_events": silence,
            "silence_maintenance_coverage": silence_maintenance_coverage,
            "reconcile": reconcile,
            "owner_purge": owner_purge,
            "owner_controls": owner_controls,
            "governance_sync": sync,
            "conversation_retention": conversation_retention,
            "stage_failures": stage_failures,
            "completed_at": now_iso(),
        }

    def _run_conversation_retention_once(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "inbox": self.conversation_inbox.prune_expired(),
            "queued_projections": (
                self.conversation_runtime.prune_expired_projection_payloads()
            ),
            "user_distillation_replay": (
                self.user_distillation_store.prune_replay_payloads()
            ),
        }

    def _cover_service_reconcile_with_silence(
        self,
        silence_results: list[dict[str, Any]],
    ) -> list[dict[str, Any]]:
        covered: list[dict[str, Any]] = []
        service_key = context_trigger_key("service_reconcile")
        interval = int(
            CONTEXT_TRIGGER_CONFIGS["service_reconcile"][
                "default_min_interval_seconds"
            ]
        )
        workspace_ids = sorted(
            {
                str(item.get("workspace_id", ""))
                for item in silence_results
                if item.get("dispatch_result", {}).get("status") == "ok"
                and item.get("claim_status", {}).get("status") == "completed"
                and item.get("workspace_id")
            }
        )
        for workspace_id in workspace_ids:
            admission = self.event_admission.claim(
                admission_kind="context_trigger",
                workspace_id=workspace_id,
                event_key=service_key,
                min_interval_seconds=interval,
                force=False,
            )
            if admission.get("status") != "claimed":
                covered.append(
                    {
                        "workspace_id": workspace_id,
                        "status": str(admission.get("status")),
                    }
                )
                continue
            completion = self.event_admission.complete(
                admission_kind="context_trigger",
                workspace_id=workspace_id,
                event_key=service_key,
                lease_token=str(admission["lease_token"]),
                success=True,
            )
            covered.append(
                {
                    "workspace_id": workspace_id,
                    "status": "covered_by_window_long_silence",
                    "completion": completion,
                }
            )
        return covered

    def _process_owner_purge_directives(self, identity: Identity) -> dict[str, Any]:
        principal = AuthenticatedPrincipal.from_identity(identity)
        try:
            response = self.team.pending_owner_purge_directives()
        except HTTPError as exc:
            status = "authorization_failed" if exc.code in {401, 403} else "central_unavailable"
            return {
                "status": status,
                "reason": f"HTTPError:{exc.code}:{exc.reason}",
                "items": [],
            }
        except PermissionError as exc:
            return {
                "status": "authorization_failed",
                "reason": f"{type(exc).__name__}:{exc}",
                "items": [],
            }
        except Exception as exc:
            return {
                "status": "central_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "items": [],
            }
        if not isinstance(response, dict) or not isinstance(response.get("items"), list):
            response_status = str(response.get("status", "")) if isinstance(response, dict) else ""
            return {
                "status": (
                    "authorization_failed"
                    if response_status in {"forbidden", "unauthorized"}
                    else "central_unavailable"
                    if response_status in {"broker_unavailable", "central_unavailable"}
                    else "invalid_central_response"
                ),
                "reason": "owner_purge_directives_array_required",
                "items": [],
            }
        results: list[dict[str, Any]] = []
        for directive in response["items"]:
            command_id = str(directive.get("command_id", "")) if isinstance(directive, dict) else ""
            try:
                if not isinstance(directive, dict):
                    raise ValueError("owner_purge_directive_object_required")
                acknowledgement = self.user_knowledge_commands.execute_purge_directive(
                    principal,
                    directive,
                )
            except Exception as exc:
                results.append(
                    {
                        "command_id": command_id,
                        "status": "retryable",
                        "stage": "local_purge",
                        "reason": f"{type(exc).__name__}:{exc}",
                    }
                )
                continue
            try:
                acknowledgement_proof = {
                    key: str(acknowledgement[key])
                    for key in (
                        "command_id",
                        "endpoint_id",
                        "endpoint_subject_hash",
                        "directive_digest",
                        "effect_digest",
                        "acknowledgement_digest",
                    )
                }
                central_ack = self.team.acknowledge_owner_purge(acknowledgement_proof)
                if not isinstance(central_ack, dict):
                    raise ConnectionError("owner_purge_ack_response_invalid")
                if central_ack.get("command_id") != command_id:
                    raise ConnectionError("owner_purge_ack_command_mismatch")
                if central_ack.get("status") in {
                    "broker_unavailable",
                    "central_not_configured",
                    "error",
                    "invalid_request",
                    "unauthorized",
                }:
                    raise ConnectionError(
                        str(central_ack.get("reason") or central_ack.get("error") or central_ack["status"])
                    )
            except Exception as exc:
                authorization_failure = isinstance(exc, PermissionError) or (
                    isinstance(exc, HTTPError) and exc.code in {401, 403}
                )
                results.append(
                    {
                        "command_id": command_id,
                        "status": "authorization_failed" if authorization_failure else "retryable",
                        "stage": "central_ack",
                        "reason": f"{type(exc).__name__}:{exc}",
                    }
                )
                continue
            local_completion: dict[str, Any] | None = None
            current = self.user_distillation_store.get_owner_command(command_id)
            if (
                current
                and current.get("owner_user_id") == principal.user_id
                and current.get("payload", {}).get("endpoint_id")
                == principal.endpoint_id
                and not current.get("receipt")
            ):
                try:
                    local_completion = self.user_knowledge_commands.retry(
                        principal,
                        command_id,
                    )
                except Exception as exc:
                    results.append(
                        {
                            "command_id": command_id,
                            "status": "retryable",
                            "stage": "local_command_completion",
                            "reason": f"{type(exc).__name__}:{exc}",
                            "acknowledgement_digest": acknowledgement[
                                "acknowledgement_digest"
                            ],
                            "central_receipt": central_ack,
                        }
                    )
                    continue
                if not local_completion.get("outcome"):
                    results.append(
                        {
                            "command_id": command_id,
                            "status": "retryable",
                            "stage": "local_command_completion",
                            "reason": str(
                                local_completion.get("reason")
                                or "local_owner_command_still_nonterminal"
                            ),
                            "acknowledgement_digest": acknowledgement[
                                "acknowledgement_digest"
                            ],
                            "central_receipt": central_ack,
                            "local_command": local_completion,
                        }
                    )
                    continue
            results.append(
                {
                    "command_id": command_id,
                    "status": "completed",
                    "acknowledgement_digest": acknowledgement["acknowledgement_digest"],
                    "central_receipt": central_ack,
                    "local_command": local_completion,
                }
            )
        completed_count = len([item for item in results if item["status"] == "completed"])
        retryable_count = len(results) - completed_count
        return {
            "status": "ok" if retryable_count == 0 else "partial",
            "directive_count": len(response["items"]),
            "completed_count": completed_count,
            "retryable_count": retryable_count,
            "items": results,
        }

    def _emit_long_silence_events(self, identity: Identity) -> list[dict[str, Any]]:
        threshold = background_silence_threshold_seconds()
        repeat_interval = background_silence_repeat_interval_seconds(threshold)
        results: list[dict[str, Any]] = []
        lease_owner = make_id("silence_worker")
        # Claim immediately before dispatch so a slow Route never leaves a
        # batch of later windows waiting behind it on aging leases.
        for _ in range(100):
            assert_llm_time_remaining()
            claims = self.window_activity.claim_due_silences(
                threshold_seconds=threshold,
                repeat_interval_seconds=repeat_interval,
                now_epoch=int(time.time()),
                lease_owner=lease_owner,
                limit=1,
            )
            if not claims:
                break
            claim = claims[0]
            admission = self.window_activity.begin_workspace_silence_dispatch(
                str(claim["claim_id"]),
                str(claim["lease_token"]),
                lease_owner=lease_owner,
                now_epoch=int(time.time()),
            )
            if admission.get("status") == "cancelled":
                continue
            workspace = self.state.find_workspace(
                workspace_id=str(claim["workspace_id"])
            )
            if workspace is None or not workspace.enabled:
                if admission.get("status") == "claimed":
                    self.window_activity.finish_workspace_silence_dispatch(
                        admission["authority"],
                        success=True,
                        now_epoch=int(time.time()),
                    )
                continue
            if admission.get("status") in {
                "coalesced_running",
                "covered_by_success",
            }:
                coalesced_success = (
                    admission.get("status") == "covered_by_success"
                )
                coalesced_result = {
                    "status": (
                        "skipped" if coalesced_success else "retryable"
                    ),
                    "reason": "workspace_silence_dispatch_coalesced",
                    "covered_by_authority_id": admission.get(
                        "covered_by_authority_id",
                        "",
                    ),
                    "workspace_route_consumption_coalesced": True,
                    "durable_cross_process_coalescing": True,
                }
                claim_status = self.window_activity.get_claim(
                    str(claim["claim_id"])
                ) or {"status": "missing"}
                results.append(
                    {
                        "window_id_hash": str(claim["window_id_hash"]),
                        "workspace_id": workspace.workspace_id,
                        "claim_status": claim_status,
                        "dispatch_result": coalesced_result,
                    }
                )
                continue
            if admission.get("status") != "claimed":
                continue
            producer_authority: ProducerExecutionAuthority = admission[
                "authority"
            ]
            renew_silence = lambda: (
                self.window_activity.renew_workspace_silence_dispatch(
                    producer_authority,
                    now_epoch=int(time.time()),
                    lease_seconds=1800,
                )
            )
            try:
                with lease_heartbeat(
                    renew_silence,
                    interval_seconds=30.0,
                ) as silence_guard:
                    def assert_silence() -> None:
                        silence_guard.assert_owned()
                        if not renew_silence():
                            silence_guard.mark_lost()
                            raise LeaseLostError("window_silence_dispatch_lease_lost")

                    result = self._dispatch_context_event(
                        identity,
                        workspace,
                        "agent_window_long_silence_observed",
                        source="sidecar_window_activity_tracker",
                        payload={
                            "workspace_id": workspace.workspace_id,
                            "window_id_hash": str(claim["window_id_hash"]),
                            "session_id_hash": str(claim["session_id_hash"]),
                            "agent_name": str(claim["agent_name"]),
                            "silence_seconds": int(claim["silence_seconds"]),
                            "threshold_seconds": int(claim["threshold_seconds"]),
                            "repeat_interval_seconds": int(
                                claim["repeat_interval_seconds"]
                            ),
                            "silence_period_id_hash": str(
                                claim["silence_period_id_hash"]
                            ),
                            "repeat_index": int(claim["repeat_index"]),
                            "activity_generation": int(
                                claim["activity_generation"]
                            ),
                            "active_operation_count": 0,
                            "raw_text_included": False,
                        },
                        activation="observed_context",
                        execution_guard=assert_silence,
                        producer_execution_authority=producer_authority,
                    )
                    assert_silence()
                success = result.get("status") == "ok"
                error = "" if success else str(result.get("reason") or result)
            except Exception as exc:
                result = {
                    "status": "retryable",
                    "reason": f"{type(exc).__name__}:{exc}",
                }
                success = False
                error = str(result["reason"])
            claim_status = self.window_activity.finish_workspace_silence_dispatch(
                producer_authority,
                success=success,
                now_epoch=int(time.time()),
                error=error,
            )
            results.append(
                {
                    "window_id_hash": str(claim["window_id_hash"]),
                    "workspace_id": workspace.workspace_id,
                    "claim_status": claim_status,
                    "dispatch_result": result,
                }
            )
        return results

    def _dispatch_context_event(
        self,
        identity: Identity,
        workspace: Any,
        event_name: str,
        source: str,
        payload: dict[str, Any] | None = None,
        activation: str = "explicit_context",
        execution_guard: Any | None = None,
        producer_execution_authority: ProducerExecutionAuthority | None = None,
    ) -> dict[str, Any]:
        try:
            event_payload = prepare_event_payload(event_name, payload)
        except EventDefinitionError as exc:
            return {
                "status": "invalid_event",
                "reason": str(exc),
                "event_name": event_name,
            }
        event = ContextEvent(
            identity.user_id,
            event_name,
            source,
            workspace_path=workspace.root_path,
            activation=activation,
            payload=event_payload,
        )
        result = self.event_dispatcher.dispatch(
            event,
            identity,
            workspace,
            self.state.get_policies(),
            execution_guard=execution_guard,
            producer_execution_authority=producer_execution_authority,
        )
        self.audit.record(
            "context_event_dispatch",
            identity.user_id,
            event_name,
            "allow",
            "context_event_dispatched",
            payload={
                "workspace_id": workspace.workspace_id,
                "source": source,
                "routes_executed": result.get("routes_executed", 0),
                "routes_considered": result.get("routes_considered", []),
            },
        )
        return result

    def run_context_triggers(
        self,
        workspace_path: str = ".",
        trigger_name: str = "explicit_refresh",
        min_interval_seconds: int | None = None,
        force: bool = False,
        all_workspaces: bool = False,
    ) -> dict[str, Any]:
        trigger = normalize_context_trigger(trigger_name)
        config = CONTEXT_TRIGGER_CONFIGS.get(trigger)
        if config is None:
            return {
                "status": "invalid_request",
                "reason": "unknown_context_trigger",
                "trigger_name": trigger_name,
                "allowed_triggers": sorted(CONTEXT_TRIGGER_CONFIGS),
            }
        if all_workspaces and trigger != "service_reconcile":
            return {
                "status": "invalid_request",
                "reason": "all_workspaces_only_supports_service_reconcile",
                "trigger_name": trigger,
            }
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "trigger_name": trigger}
        registration = self._register_owner_endpoint(identity)
        scope_sync = None
        if registration.get("status") == "ok" and not isinstance(self.team, DisabledTeamClient):
            try:
                scope_sync = self.governance_sync.sync_scopes(identity)
            except Exception as exc:
                scope_sync = {
                    "status": "central_unavailable",
                    "reason": f"{type(exc).__name__}:{exc}",
                }
        workspaces = self._trigger_target_workspaces(workspace_path, all_workspaces=all_workspaces)
        if not workspaces:
            return {
                "status": "ok",
                "trigger_name": trigger,
                "results": [],
                "routes_executed": 0,
                "routes_skipped": 0,
                "reason": "no_enabled_workspaces",
            }
        parsed_min_interval = parse_optional_nonnegative_int(min_interval_seconds)
        min_interval = parsed_min_interval if parsed_min_interval is not None else int(config["default_min_interval_seconds"])
        if trigger == "service_reconcile":
            min_interval = max(
                int(config["default_min_interval_seconds"]),
                min_interval,
            )
            force = False
        if all_workspaces and trigger == "service_reconcile":
            by_workspace_id = {
                workspace.workspace_id: workspace for workspace in workspaces
            }
            ordered_ids = self.llm_budget.rotate_workspaces(
                "service_reconcile",
                list(by_workspace_id),
            )
            workspaces = [by_workspace_id[item] for item in ordered_ids]
        results: list[dict[str, Any]] = []
        deferred_workspace_ids: list[str] = []
        llm_budget_exhausted_reason = ""
        candidate_deadline = (
            time.monotonic() + event_llm_time_budget_seconds(trigger)
            if all_workspaces and trigger == "service_reconcile"
            else None
        )
        inherited_deadline = active_llm_deadline_monotonic()
        maintenance_deadline = (
            min(candidate_deadline, inherited_deadline)
            if candidate_deadline is not None
            and inherited_deadline is not None
            else candidate_deadline or inherited_deadline
        )
        with llm_budget_scope(
            self.llm_budget,
            owner_user_id=identity.user_id,
            workspace_id="",
            event_action=trigger,
            deadline_monotonic=maintenance_deadline,
        ):
            for index, workspace in enumerate(workspaces):
                if (
                    maintenance_deadline is not None
                    and time.monotonic() >= maintenance_deadline
                ):
                    deferred_workspace_ids = [
                        item.workspace_id for item in workspaces[index:]
                    ]
                    break
                try:
                    results.append(
                        self._run_context_trigger_for_workspace(
                            workspace,
                            trigger_name=trigger,
                            min_interval_seconds=min_interval,
                            force=force,
                            execution_guard=assert_llm_time_remaining,
                        )
                    )
                except Exception as exc:
                    results.append(
                        {
                            "status": "error",
                            "reason": f"{type(exc).__name__}:{exc}",
                            "retry_required": True,
                            "trigger_name": trigger,
                            "workspace_id": workspace.workspace_id,
                            "workspace_path": workspace.root_path,
                        }
                    )
                finally:
                    if all_workspaces and trigger == "service_reconcile":
                        self.llm_budget.advance_workspace_cursor(
                            "service_reconcile",
                            workspace.workspace_id,
                        )
                exhaustion = pop_active_llm_budget_exhaustion()
                if exhaustion.startswith(("endpoint_", "maintenance_")):
                    llm_budget_exhausted_reason = exhaustion
                    deferred_workspace_ids = [
                        item.workspace_id for item in workspaces[index + 1 :]
                    ]
                    break
        executed_count = sum(int(item.get("dispatch_result", {}).get("routes_executed", 0) or 0) for item in results if item.get("status") == "ok")
        skipped = [item for item in results if item.get("status") == "skipped"]
        failed = [
            item
            for item in results
            if item.get("status") == "error"
            or item.get("dispatch_result", {}).get("status") == "partial"
        ]
        return {
            "status": "partial" if failed else "ok",
            "trigger_name": trigger,
            "description": config["description"],
            "all_workspaces": all_workspaces,
            "workspace_count": len(workspaces),
            "workspaces_attempted": len(results),
            "workspaces_budget_deferred": len(deferred_workspace_ids),
            "budget_deferred_workspace_ids": deferred_workspace_ids,
            "llm_budget_exhausted_reason": llm_budget_exhausted_reason,
            "routes_executed": executed_count,
            "routes_skipped": len(skipped),
            "workspaces_failed": len(failed),
            "scope_sync": scope_sync,
            "results": results,
            "does_not_watch_files": True,
            "does_not_poll": True,
        }

    def _trigger_target_workspaces(self, workspace_path: str, all_workspaces: bool = False) -> list[Any]:
        if all_workspaces:
            return [workspace for workspace in self.state.list_workspaces() if workspace.enabled]
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        if workspace is None or not workspace.enabled:
            return []
        return [workspace]

    def _run_context_trigger_for_workspace(
        self,
        workspace: Any,
        trigger_name: str,
        min_interval_seconds: int,
        force: bool,
        execution_guard: Any | None = None,
    ) -> dict[str, Any]:
        outer_guard = execution_guard or (lambda: None)
        outer_guard()
        if trigger_name == "service_reconcile":
            background = self.window_activity.background_admission(
                workspace.workspace_id
            )
            if not background["allowed"]:
                return {
                    "status": "skipped",
                    "reason": background["reason"],
                    "trigger_name": trigger_name,
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "background_admission": background,
                }
        if trigger_name == "explicit_refresh":
            dispatch_result = self.emit_context_event(
                workspace.root_path,
                event_name=trigger_name,
                source="context_trigger",
                payload={
                    "trigger_name": trigger_name,
                    "min_interval_seconds": min_interval_seconds,
                    "forced": True,
                },
                activation="explicit_context",
                execution_guard=outer_guard,
            )
            self._record_context_trigger_run(
                workspace=workspace,
                trigger_name=trigger_name,
                dispatch_result=dispatch_result,
                min_interval_seconds=min_interval_seconds,
                forced=True,
            )
            return {
                "status": (
                    "ok"
                    if dispatch_result.get("status") == "ok"
                    else "error"
                ),
                "trigger_name": trigger_name,
                "workspace_id": workspace.workspace_id,
                "workspace_path": workspace.root_path,
                "event_name": trigger_name,
                "dispatch_result": dispatch_result,
                "event_admission": {"status": "explicit_route_admission"},
                "retry_required": dispatch_result.get("status") != "ok",
            }
        trigger_key = context_trigger_key(trigger_name)
        admission = self.event_admission.claim(
            admission_kind="context_trigger",
            workspace_id=workspace.workspace_id,
            event_key=trigger_key,
            min_interval_seconds=min_interval_seconds,
            force=force,
        )
        if admission.get("status") != "claimed":
            return {
                "status": "skipped",
                "reason": str(admission.get("status")),
                "trigger_name": trigger_name,
                "workspace_id": workspace.workspace_id,
                "workspace_path": workspace.root_path,
                "age_seconds": admission.get("age_seconds"),
                "min_interval_seconds": min_interval_seconds,
                "event_admission": admission,
            }
        lease_token = str(admission["lease_token"])
        renew_admission = lambda: self.event_admission.renew(
            admission_kind="context_trigger",
            workspace_id=workspace.workspace_id,
            event_key=trigger_key,
            lease_token=lease_token,
        )
        try:
            with lease_heartbeat(
                renew_admission,
                interval_seconds=30.0,
            ) as admission_guard:
                def assert_admission() -> None:
                    outer_guard()
                    admission_guard.assert_owned()
                    if not renew_admission():
                        admission_guard.mark_lost()
                        raise LeaseLostError("context_trigger_admission_lease_lost")
                    if trigger_name == "service_reconcile":
                        background = self.window_activity.background_admission(
                            workspace.workspace_id
                        )
                        if not background["allowed"]:
                            raise LeaseLostError(str(background["reason"]))

                dispatch_result = self.emit_context_event(
                    workspace.root_path,
                    event_name=trigger_name,
                    source="context_trigger",
                    payload={
                        "trigger_name": trigger_name,
                        "min_interval_seconds": min_interval_seconds,
                        "forced": force,
                    },
                    activation=(
                        "scheduled"
                        if trigger_name != "explicit_refresh"
                        else "explicit_context"
                    ),
                    execution_guard=assert_admission,
                )
                assert_admission()
            dispatch_success = dispatch_result.get("status") == "ok"
            delivery_completed = dispatch_result.get("status") in {
                "ok",
                "partial",
            }
            completion = self.event_admission.complete(
                admission_kind="context_trigger",
                workspace_id=workspace.workspace_id,
                event_key=trigger_key,
                lease_token=lease_token,
                success=delivery_completed,
                error=(
                    ""
                    if delivery_completed
                    else "context_route_dispatch_partial"
                ),
            )
            if completion.get("status") not in {"completed", "failed"}:
                raise LeaseLostError("context_trigger_admission_completion_lost")
        except Exception as exc:
            self.event_admission.complete(
                admission_kind="context_trigger",
                workspace_id=workspace.workspace_id,
                event_key=trigger_key,
                lease_token=lease_token,
                success=False,
                error=f"{type(exc).__name__}:{exc}",
            )
            raise
        self._record_context_trigger_run(
            workspace=workspace,
            trigger_name=trigger_name,
            dispatch_result=dispatch_result,
            min_interval_seconds=min_interval_seconds,
            forced=force,
        )
        return {
            "status": "ok" if dispatch_success else "error",
            "trigger_name": trigger_name,
            "workspace_id": workspace.workspace_id,
            "workspace_path": workspace.root_path,
            "event_name": trigger_name,
            "dispatch_result": dispatch_result,
            "event_admission": {**admission, "completion": completion},
            "retry_required": not dispatch_success,
        }

    def _context_trigger_runtime(self) -> dict[str, Any]:
        return self.state.store.read_json(
            self.paths.runtime / "context_triggers.json",
            {"schema_version": CONTEXT_TRIGGER_SCHEMA_VERSION, "workspaces": {}},
        )

    def _context_event_runtime(self) -> dict[str, Any]:
        return self.state.store.read_json(
            self.paths.runtime / "context_events.json",
            {"schema_version": CONTEXT_EVENT_SCHEMA_VERSION, "workspaces": {}},
        )

    def _record_context_event_run(
        self,
        workspace: Any,
        event_name: str,
        dispatch_result: dict[str, Any],
        source: str,
        min_interval_seconds: int,
    ) -> None:
        with self.state.store.lock():
            runtime = self._context_event_runtime()
            if runtime.get("schema_version") != CONTEXT_EVENT_SCHEMA_VERSION:
                raise RuntimeError("context_event_runtime_schema_reset_required")
            workspaces = dict(runtime.get("workspaces", {}))
            workspace_entry = dict(workspaces.get(workspace.workspace_id, {}))
            events = dict(workspace_entry.get("events", {}))
            key = context_event_key(event_name)
            route_summaries = summarize_route_results(
                dispatch_result.get("route_results", [])
            )
            events[key] = {
                "event_name": event_name,
                "last_emitted_epoch": int(time.time()),
                "last_emitted_at": now_iso(),
                "source": source,
                "min_interval_seconds": min_interval_seconds,
                "dispatch_status": dispatch_result.get("status", ""),
                "routes_executed": dispatch_result.get("routes_executed", 0),
                "route_summaries": route_summaries,
            }
            workspace_entry.update(
                {
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "updated_at": now_iso(),
                    "events": events,
                }
            )
            workspaces[workspace.workspace_id] = workspace_entry
            self.state.store.write_json(
                self.paths.runtime / "context_events.json",
                {
                    "schema_version": CONTEXT_EVENT_SCHEMA_VERSION,
                    "updated_at": now_iso(),
                    "workspaces": workspaces,
                    "does_not_cache_raw_text": True,
                },
            )

    def _record_context_trigger_run(
        self,
        workspace: Any,
        trigger_name: str,
        dispatch_result: dict[str, Any],
        min_interval_seconds: int,
        forced: bool,
    ) -> None:
        with self.state.store.lock():
            runtime = self._context_trigger_runtime()
            if runtime.get("schema_version") != CONTEXT_TRIGGER_SCHEMA_VERSION:
                raise RuntimeError("context_trigger_runtime_schema_reset_required")
            workspaces = dict(runtime.get("workspaces", {}))
            workspace_entry = dict(workspaces.get(workspace.workspace_id, {}))
            triggers = dict(workspace_entry.get("triggers", {}))
            key = context_trigger_key(trigger_name)
            route_summaries = summarize_route_results(
                dispatch_result.get("route_results", [])
            )
            triggers[key] = {
                "trigger_name": trigger_name,
                "event_name": trigger_name,
                "last_run_epoch": int(time.time()),
                "last_run_at": now_iso(),
                "min_interval_seconds": min_interval_seconds,
                "forced": forced,
                "dispatch_status": dispatch_result.get("status", ""),
                "routes_executed": dispatch_result.get("routes_executed", 0),
                "route_summaries": route_summaries,
            }
            workspace_entry.update(
                {
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "updated_at": now_iso(),
                    "triggers": triggers,
                }
            )
            workspaces[workspace.workspace_id] = workspace_entry
            self.state.store.write_json(
                self.paths.runtime / "context_triggers.json",
                {
                    "schema_version": CONTEXT_TRIGGER_SCHEMA_VERSION,
                    "updated_at": now_iso(),
                    "workspaces": workspaces,
                    "does_not_cache_raw_text": True,
                },
            )

    def submit_context_resource(
        self,
        resource_id: str,
        visibility: str = "team",
        read_principals: list[str] | None = None,
        confirmed_by_user: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.require_identity()
        if is_artifact_registry_resource_id(resource_id):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        resource = self.state.find_resource(resource_id)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
        if is_artifact_registry_projection(resource):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_forbidden_generic_file_projection(resource):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_projection(resource):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": GENERATED_ASSET_PROPOSAL_REQUIRED_REASON,
            }
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(
                    identity.user_id,
                    "publish",
                    "local_sidecar",
                    resource_id=resource_id,
                    payload={"confirmed_by_user": confirmed_by_user, "visibility": visibility},
                ),
                identity=identity,
                resource=resource,
            )
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "reason": str(exc),
                "resource_id": resource_id,
                "requires_user_confirmation": False,
            }
        return self._publish_manifest_only_resource(
            resource,
            identity,
            visibility=visibility,
            read_principals=read_principals,
            publish_reason="explicit_submit_context_resource",
        )

    def _publish_manifest_only_resource(
        self,
        resource: ResourceManifest,
        identity: Identity,
        visibility: str = "team",
        read_principals: list[str] | None = None,
        publish_reason: str = "",
        register_owner_endpoint: bool = True,
    ) -> dict[str, Any]:
        if is_artifact_registry_projection(resource):
            return {
                "status": "rejected",
                "resource_id": resource.resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_forbidden_generic_file_projection(resource):
            return {
                "status": "rejected",
                "resource_id": resource.resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if is_generated_asset_projection(resource):
            return {
                "status": "rejected",
                "resource_id": resource.resource_id,
                "reason": GENERATED_ASSET_PROPOSAL_REQUIRED_REASON,
            }
        resource.status = "shared"
        resource.access.publish_state = "shared"
        resource.source.owner_endpoint_id = identity.local_device_id
        resource.source.metadata["last_publish_reason"] = publish_reason
        self.state.upsert_resource(resource)
        published = deepcopy(resource)
        published.visibility = visibility
        published.space = "team" if visibility == "team" else "project"  # type: ignore[assignment]
        published.status = "shared"
        published.access.publish_state = "shared"
        published.access.discover = read_principals[:] if read_principals else [f"team:{identity.team_id}"]
        published.access.read = read_principals[:] if read_principals else [f"team:{identity.team_id}"]
        # Generic publication is manifest-only.  External source content and
        # owner read-through belong to the Artifact Registry; publishing a
        # legal reference-only resource must not silently turn it back into a
        # forbidden generic file projection.
        published.content_strategy = deepcopy(resource.content_strategy)
        published.source.locator = ""
        published.source.path_display = published.source.relative_path or published.source.path_display
        published.source.owner_endpoint_id = identity.local_device_id
        published.source.metadata["publish_reason"] = publish_reason
        published.source.metadata["manifest_only_publish"] = True
        published.source.metadata["does_not_upload_raw_text"] = True
        published.updated_at = now_iso()
        if register_owner_endpoint:
            self._register_owner_endpoint(identity)
        result = self.team.publish_resource(published, identity)
        return result

    def _register_owner_endpoint(self, identity: Identity) -> dict[str, Any]:
        return self.team.register_owner_endpoint(
            identity.local_device_id,
            identity.user_id,
            team_id=identity.team_id,
            status="online",
            url=self.owner_endpoint_url,
            token=self.owner_endpoint_token,
            enrollment_credential=self.owner_endpoint_enrollment_credential,
        )

    def revoke_context_resource(self, resource_id: str) -> dict[str, Any]:
        identity = self.state.require_identity()
        local = self.state.find_resource(resource_id)
        if is_artifact_registry_resource_id(resource_id) or (
            local is not None and is_artifact_registry_projection(local)
        ):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if local is not None and is_generated_asset_projection(local):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": GENERATED_ASSET_OWNER_CONTROL_REQUIRED_REASON,
            }
        if local is not None and is_forbidden_generic_file_projection(local):
            return {
                "status": "rejected",
                "resource_id": resource_id,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "revoke", "local_sidecar", resource_id=resource_id),
                identity=identity,
                resource=local,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc), "resource_id": resource_id}
        if local and local.owner_user_id == identity.user_id:
            local.status = "revoked"
            local.access.publish_state = "revoked"
            self.state.upsert_resource(local)
        return self.team.revoke_resource(resource_id, identity)

    def recommend_context_resources(
        self,
        query: str = "",
        scope: str = "all",
        workspace_path: str = ".",
        limit: int = 10,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(query=query, workspace_path=workspace_path)
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "recommend", "local_sidecar", workspace_path=workspace_path, payload={"query": query, "scope": scope}),
                identity=identity,
                workspace=workspace,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc), "resources": []}
        local = self.state.list_resources_for_access(identity, workspace)
        local_candidates = self.recommender.recommend(local, identity, workspace, query=query, scope=scope, limit=limit)
        central_result, cache_status = self._central_search_resources(identity, workspace, query=query, scope=scope, limit=max(limit * 2, limit))
        candidates = merge_candidate_payloads(local_candidates, central_result.get("resources", []), limit)
        central_search = {
            "status": central_result.get("status", ""),
            "catalog_version": central_result.get("catalog_version", ""),
            "permission_version": central_result.get("permission_version", ""),
        }
        if central_result.get("status") == "ok":
            central_search["source_statistics"] = central_result[
                "source_statistics"
            ]
            central_search["truncated"] = central_result["truncated"]
        self.audit.record("recommend", identity.user_id, "recommend", "allow", "returned_candidates", payload={"count": len(candidates), "query": query})
        return {
            "status": "ok",
            "resources": candidates,
            "resource_source": "central_search_index",
            "search_engine": central_result.get("search_engine", "central_index"),
            "query_plan": central_result.get("query_plan", {}),
            "does_not_return_raw_text": True,
            "central_search_cache": cache_status,
            "central_search": central_search,
            "requires_user_confirmation": False,
            "next_step_hint": "按任务需要选择候选资源并调用 get_context_pack；不需要走人工审核。",
        }

    def list_context_resources(self, **kwargs: Any) -> dict[str, Any]:
        return self.recommend_context_resources(**kwargs)

    def inspect_user_context(self, target_user_id: str, workspace_path: str = ".", limit: int = 20) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(query=f"{target_user_id} 用户项目资源", workspace_path=workspace_path)
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        policies = self.state.get_policies()
        if not policies.team_broker_enabled:
            return {"status": "disabled", "reason": "team_broker_disabled", "target_user_id": target_user_id}
        result = self.team.inspect_user_context(target_user_id, identity, workspace=workspace, limit=limit)
        self.audit.record(
            "inspect_user_context",
            identity.user_id,
            "inspect_user_context",
            "allow" if result.get("status") in {"ok", "not_found"} else "deny",
            str(result.get("status") or ""),
            payload={
                "target_user_id": target_user_id,
                "visible_projects": result.get("counts", {}).get("visible_projects", 0),
                "visible_resources": result.get("counts", {}).get("visible_resources", 0),
            },
        )
        return result

    def search_user_handbook(
        self,
        owner_user_id: str,
        *,
        question_type: str = "",
        text: str = "",
        resource_types: list[str] | None = None,
        work_domains: list[str] | None = None,
        terms: list[str] | None = None,
        problem_types: list[str] | None = None,
        question_types: list[str] | None = None,
        component_roles: list[str] | None = None,
        governed_scope_ref: str = "",
        include_inferred: bool = True,
        maintenance_states: list[str] | None = None,
        limit: int = 8,
    ) -> dict[str, Any]:
        if not isinstance(include_inferred, bool):
            raise ValueError("handbook_include_inferred_boolean_required")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("handbook_limit_positive_integer_required")
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(
                query=text or " ".join(terms or []),
            )
        if not self.state.get_policies().team_broker_enabled:
            return {
                "status": "disabled",
                "reason": "team_broker_disabled",
                "owner_user_id": owner_user_id,
                "results": [],
            }
        query_payload = {
            "owner_user_id": owner_user_id,
            "question_type": question_type,
            "text": text,
            "resource_types": handbook_string_list(resource_types, "resource_types"),
            "work_domains": handbook_string_list(work_domains, "work_domains"),
            "terms": handbook_string_list(terms, "terms"),
            "problem_types": handbook_string_list(problem_types, "problem_types"),
            "question_types": handbook_string_list(question_types, "question_types"),
            "component_roles": handbook_string_list(component_roles, "component_roles"),
            "governed_scope_ref": governed_scope_ref,
            "include_inferred": include_inferred,
            "maintenance_states": handbook_string_list(
                maintenance_states,
                "maintenance_states",
                default=["clean"],
            ),
        }
        result = self.team.search_user_handbook(query_payload, limit=limit)
        self.audit.record(
            "search_user_handbook",
            identity.user_id,
            "search_user_handbook",
            "allow" if result.get("status") in {"ok", "unknown"} else "deny",
            str(result.get("status", "")),
            payload={
                "owner_user_id": owner_user_id,
                "result_count": int(result.get("count", 0) or 0),
                "governed_scope_ref": governed_scope_ref,
            },
        )
        return result

    def read_user_handbook_card(
        self,
        canonical_resource_id: str,
        *,
        exact_revision: int,
        expected_content_hash: str,
        operation: str = "full_text",
        scope_ref: str = "",
        grant_id: str = "",
        start_line: int = 1,
        line_count: int = 80,
        query: str = "",
    ) -> dict[str, Any]:
        if isinstance(exact_revision, bool) or not isinstance(exact_revision, int) or exact_revision < 1:
            raise ValueError("handbook_exact_revision_positive_integer_required")
        if re.fullmatch(r"sha256:[0-9a-f]{64}", expected_content_hash or "") is None:
            raise ValueError("handbook_expected_content_hash_required")
        if operation not in {"summary", "search", "line_range", "full_text"}:
            raise ValueError("handbook_read_operation_invalid")
        if bool(scope_ref) != bool(grant_id):
            raise ValueError("handbook_scope_and_grant_pair_required")
        for field, value in (("start_line", start_line), ("line_count", line_count)):
            if isinstance(value, bool) or not isinstance(value, int) or value < 1:
                raise ValueError(f"handbook_{field}_positive_integer_required")
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(query=query)
        if not self.state.get_policies().team_broker_enabled:
            return {
                "status": "disabled",
                "reason": "team_broker_disabled",
                "canonical_resource_id": canonical_resource_id,
            }
        request = {
            "canonical_resource_id": canonical_resource_id,
            "exact_revision": int(exact_revision),
            "expected_content_hash": expected_content_hash,
            "operation": operation,
            "scope_ref": scope_ref,
            "grant_id": grant_id,
            "start_line": int(start_line),
            "line_count": int(line_count),
            "query": query,
        }
        result = dict(self.team.read_user_handbook_card(request))
        if result.get("status") == "readable_now" and (
            str(result.get("canonical_resource_id", ""))
            != canonical_resource_id
            or int(result.get("exact_revision", 0) or 0) != int(exact_revision)
            or int(result.get("resolved_revision", 0) or 0)
            != int(exact_revision)
            or str(result.get("content_hash", "")) != expected_content_hash
            or str(result.get("scope_ref", "")) != scope_ref
            or str(result.get("grant_id", "")) != grant_id
            or str(result.get("operation", "")) != operation
        ):
            result = {
                "status": "needs_permission",
                "reason": "handbook_exact_selector_mismatch",
                "canonical_resource_id": canonical_resource_id,
                "exact_revision": int(exact_revision),
                "scope_ref": scope_ref,
                "grant_id": grant_id,
            }
        self.audit.record(
            "read_user_handbook_card",
            identity.user_id,
            operation,
            "allow" if result.get("status") == "readable_now" else "deny",
            str(result.get("status", "")),
            payload={
                "canonical_resource_id": canonical_resource_id,
                "exact_revision": int(exact_revision),
                "scope_ref": scope_ref,
            },
        )
        return result

    def resolve_user_handbook_step_components(
        self,
        canonical_resource_id: str,
        *,
        exact_revision: int,
        expected_content_hash: str,
        step_key: str,
        operation: str,
        scope_ref: str = "",
        grant_id: str = "",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> dict[str, Any]:
        if isinstance(exact_revision, bool) or not isinstance(exact_revision, int) or exact_revision < 1:
            raise ValueError("handbook_exact_revision_positive_integer_required")
        if re.fullmatch(r"sha256:[0-9a-f]{64}", expected_content_hash or "") is None:
            raise ValueError("handbook_expected_content_hash_required")
        if not step_key.strip():
            raise ValueError("handbook_component_step_key_required")
        if operation not in {
            "availability",
            "summary",
            "search",
            "line_range",
            "full_text",
        }:
            raise ValueError("handbook_component_operation_invalid")
        if operation == "search" and not query.strip():
            raise ValueError("handbook_component_query_required")
        if operation == "line_range" and (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or start_line < 1
            or isinstance(line_count, bool)
            or not isinstance(line_count, int)
            or not 1 <= line_count <= 500
        ):
            raise ValueError("handbook_component_line_range_invalid")
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or not 1 <= max_results <= 50
        ):
            raise ValueError("handbook_component_max_results_invalid")
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(query=step_key)
        if not self.state.get_policies().team_broker_enabled:
            return {
                "status": "disabled",
                "reason": "team_broker_disabled",
                "canonical_resource_id": canonical_resource_id,
                "components": [],
            }
        result = self.team.resolve_user_handbook_step_components(
            {
                "canonical_resource_id": canonical_resource_id,
                "exact_revision": int(exact_revision),
                "expected_content_hash": expected_content_hash,
                "step_key": step_key,
                "operation": operation,
                "scope_ref": scope_ref,
                "grant_id": grant_id,
                **(
                    {"query": query, "max_results": max_results}
                    if operation == "search"
                    else {}
                ),
                **(
                    {"start_line": start_line, "line_count": line_count}
                    if operation == "line_range"
                    else {}
                ),
            }
        )
        self.audit.record(
            "resolve_user_handbook_step_components",
            identity.user_id,
            "resolve_user_handbook_step_components",
            "allow" if result.get("status") == "ok" else "deny",
            str(result.get("status", "")),
            payload={
                "canonical_resource_id": canonical_resource_id,
                "exact_revision": int(exact_revision),
                "step_key": step_key,
                "component_count": int(result.get("component_count", 0) or 0),
                "operation": operation,
            },
        )
        return result

    def inspect_context_resource(self, resource_id: str, workspace_path: str = ".") -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        current_workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resource = self._find_visible_or_local(resource_id, identity=identity, workspace=current_workspace)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
        resource_workspace = self.state.find_workspace(workspace_id=resource.workspace_id) if resource.workspace_id else None
        policy_workspace = current_workspace or resource_workspace
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "inspect", "local_sidecar", resource_id=resource_id),
                identity=identity,
                resource=resource,
                workspace=policy_workspace,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "resource_id": resource_id, "reason": str(exc)}
        return {
            "status": "ok",
            "resource": sanitize_manifest(resource),
            "applicability": resource.content_index.intents,
            "limitations": [
                "不返回原文；如需正文按任务需要调用 get_context_pack，并由 PolicyGate 判断权限。",
                "path_display 仅用于说明来源，不是让 Agent 自行读取的路径。",
            ],
            "usage_guidance": resource_usage_guidance(
                resource,
                identity,
                policy_workspace,
                self._local_file_reference_for(resource, identity, policy_workspace),
            ),
            "next_actions": ["check_context_access", "read_context_resource", "get_context_pack", "request_context_access"],
        }

    def check_context_access(self, resource_id: str, workspace_path: str = ".") -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resource = self._find_visible_or_local(resource_id, identity=identity, workspace=workspace)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "read_pack", "local_sidecar", resource_id=resource_id),
                identity=identity,
                resource=resource,
                workspace=workspace,
            )
        except PolicyError as exc:
            return {"status": "needs_permission", "resource_id": resource_id, "reason": str(exc)}
        local_reference = self._local_file_reference_for(resource, identity, workspace)
        guidance = resource_usage_guidance(resource, identity, workspace, local_reference)
        risks = central_risk_flags(resource)
        risk_policy = risk_policy_payload(resource)
        base = {
            "resource_id": resource_id,
            "usage_guidance": guidance,
            "allowed_operations": guidance["allowed_shared_context_operations"],
            "risk_policy": risk_policy,
        }
        if requires_confirmation_for_risks(risks):
            base["requires_user_confirmation"] = True
        if resource.content_strategy.mode == "reference_only":
            return {"status": "summary_only", "content_strategy": resource.content_strategy.mode, **base}
        return {"status": "readable_now", "content_strategy": resource.content_strategy.mode, **base}

    def read_context_resource(
        self,
        resource_id: str,
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        workspace_path: str = ".",
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resource = self._find_visible_or_local(resource_id, identity=identity, workspace=workspace)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "read_pack", "local_sidecar", resource_id=resource.resource_id),
                identity=identity,
                resource=resource,
                workspace=workspace,
            )
        except PolicyError as exc:
            return {"status": "needs_permission", "resource_id": resource_id, "reason": str(exc)}
        risks = central_risk_flags(resource)
        if operation != "summary" and blocks_full_read_for_risks(risks):
            reason = risk_reason("central_risk_requires_owner_confirmation", risks)
            return {
                "status": "needs_confirmation",
                "resource_id": resource_id,
                "operation": operation,
                "reason": reason,
                "risk_flags": risks,
                "requires_user_confirmation": True,
                "allowed_next_actions": ["inspect_context_resource", "check_context_access", "request_context_access"],
            }
        local_reference = self._local_file_reference_for(resource, identity, workspace)
        if local_reference and operation != "summary":
            result = local_file_tools_result(resource, operation, local_reference)
        else:
            result = self._read_resource_slice(
                resource,
                identity,
                workspace,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
            )
        cache_update = self._upsert_resource_read_fingerprint(resource, identity, result, operation)
        result["usage_guidance"] = resource_usage_guidance(resource, identity, workspace, local_reference)
        result["source_fingerprint_cache"] = cache_update
        result["allowed_next_actions"] = ["inspect_context_resource", "get_context_pack", "request_context_access"]
        self.audit.record(
            "read_context_resource",
            identity.user_id,
            "read_pack",
            "allow" if result.get("status") in {"readable_now", "summary_only"} else "deny",
            str(result.get("reason") or result.get("status") or ""),
            resource_id,
            {"operation": operation, "loaded_mode": result.get("loaded_mode", "")},
        )
        return result

    def get_context_pack(
        self,
        resource_ids: list[str],
        task: str = "当前任务",
        load_mode: str = "full_text",
        scope: str = "workspace",
        workspace_path: str = ".",
        activation: str = "confirmed_by_user",
        max_tokens: int = 6000,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_ids": resource_ids}
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        loaded: list[tuple[ResourceManifest, ReadResult]] = []
        skipped: list[dict[str, Any]] = []
        local_file_references: list[dict[str, Any]] = []
        for resource_id in resource_ids:
            resource = self._find_visible_or_local(resource_id, identity=identity, workspace=workspace)
            if resource is None:
                skipped.append({"resource_id": resource_id, "reason": "not_found"})
                continue
            try:
                PolicyGate(self.state.get_policies()).require(
                    ContextEvent(identity.user_id, "read_pack", "local_sidecar", resource_id=resource.resource_id, activation=activation),
                    identity=identity,
                    resource=resource,
                    workspace=workspace,
                )
            except PolicyError as exc:
                skipped.append({"resource_id": resource_id, "reason": str(exc)})
                continue
            risks = central_risk_flags(resource)
            if load_mode != "summary" and blocks_full_read_for_risks(risks):
                skipped.append(
                    {
                        "resource_id": resource_id,
                        "reason": risk_reason("central_risk_requires_owner_confirmation", risks),
                        "risk_flags": risks,
                        "requires_user_confirmation": True,
                        "fallback": "summary" if resource.content_index.summary and not blocks_snapshot_for_risks(risks) else "",
                    }
                )
                continue
            local_reference = self._local_file_reference_for(resource, identity, workspace)
            if local_reference:
                local_file_references.append(local_reference)
                continue
            result = self._read_resource(resource, identity, workspace, load_mode=load_mode)
            if result.status == "readable_now":
                loaded.append((resource, result))
            elif result.status == "summary_only" and result.content:
                loaded.append((resource, result))
            else:
                skipped.append({"resource_id": resource_id, "reason": result.reason or result.status, "fallback": "summary" if resource.content_index.summary else ""})
        pack = build_context_pack(task, loaded, skipped, scope=scope, max_tokens=max_tokens, local_file_references=local_file_references)
        self.audit.record(
            "get_context_pack",
            identity.user_id,
            "read_pack",
            "allow",
            "context_pack_built",
            payload={"loaded": len(loaded), "skipped": len(skipped), "local_file_references": len(local_file_references)},
        )
        pack["activation"] = activation
        return pack

    def request_context_access(self, resource_id: str, reason: str = "", requested_by: str = "") -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        resource = self._find_visible_or_local(resource_id, identity=identity)
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "request_access", "local_sidecar", resource_id=resource_id),
                identity=identity,
                resource=resource,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc), "resource_id": resource_id}
        request_id = make_id("req")
        payload = {
            "request_id": request_id,
            "resource_id": resource_id,
            "reason": reason,
            "requested_by": requested_by or identity.user_id,
            "status": "pending",
            "created_at": now_iso(),
        }
        self.state.store.write_json(self.paths.requests_outbox / f"{request_id}.json", payload)
        self.audit.record("request_access", identity.user_id, "request_access", "allow", "request_written", resource_id, payload)
        return {"status": "ok", "request_id": request_id, "outbox": str(self.paths.requests_outbox)}

    def route_shared_context_command(self, command_text: str, workspace_path: str = ".", user_id_hint: str = "", limit: int = 10) -> dict[str, Any]:
        normalized = command_text.strip()
        if not normalized.startswith("@shared-context"):
            return {
                "status": "ignored",
                "reason": "shared-context 只处理以 @shared-context 开头的显式触发。",
                "allowed_next_actions": ["do_nothing"],
            }
        query = normalized.removeprefix("@shared-context").strip()
        if query in {"doctor", "诊断"}:
            return self.doctor_context(workspace_path)
        permission_intent = personal_permission_intent(query)
        if permission_intent:
            preview = self.set_personal_permissions(**permission_intent, dry_run=True)
            if not preview.get("changed_fields"):
                return {
                    **preview,
                    "status": "personal_permissions_current",
                    "requires_user_confirmation": False,
                    "ai_message": "当前本机个人权限如下。这个查询没有写入任何状态，也不会修改团队权限。",
                }
            return {
                **preview,
                "status": "personal_permission_change_suggested",
                "requires_user_confirmation": True,
                "ai_message": "检测到用户想调整本机个人权限。请向用户复述 changed_fields，确认后调用 next_mcp_call；这不会修改团队权限、项目负责人或中央服 ACL。",
                "next_mcp_call": {
                    "tool_name": "set_personal_permissions_tool",
                    "arguments": {**permission_intent, "confirmed_by_user": True},
                },
                "allowed_next_actions": ["ask_user_confirmation", "set_personal_permissions_tool"],
            }
        if wants_workspace_enable(query):
            ready = self.ensure_workspace_ready(workspace_path, user_id_hint=user_id_hint)
            return {
                **ready,
                "trigger_intent": "enable_current_workspace",
                "ai_message": enable_workspace_message(ready),
                "anti_confusion": "这里的“启用当前项目”是 shared-context workspace setup，不是启动服务器、运行后端项目或执行 npm/java/python 服务命令。",
            }
        target_user_id = user_context_query_target(query)
        if target_user_id:
            return self.inspect_user_context(target_user_id, workspace_path=workspace_path, limit=limit)
        if wants_public_project_view(query):
            ready = self.ensure_workspace_ready(workspace_path, user_id_hint=user_id_hint)
            if ready.get("status") != "ready":
                return ready
            return self.create_public_project_view(workspace_path=workspace_path, confirmed_by_user=True)
        if wants_context_refresh(query):
            ready = self.ensure_workspace_ready(workspace_path, user_id_hint=user_id_hint)
            if ready.get("status") != "ready":
                return ready
            return self.run_context_triggers(workspace_path=workspace_path, trigger_name="explicit_refresh", force=True)
        return self.recommend_context_resources(query=query, workspace_path=workspace_path, limit=limit)

    def create_public_project_view(
        self,
        workspace_path: str = ".",
        project_id: str = "",
        display_name: str = "",
        confirmed_by_user: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return self.ensure_workspace_ready(workspace_path)
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        if workspace is None or not workspace.enabled:
            return {"status": "workspace_not_enabled", "workspace_path": workspace_path}
        if not confirmed_by_user:
            return {
                "status": "confirmation_required",
                "requires_user_confirmation": True,
                "ai_message": f"请确认是否将当前工作区 `{workspace.root_path}` 建立为公共项目视图。",
                "next_mcp_call": {
                    "tool_name": "create_public_project_view_tool",
                    "arguments": {
                        "workspace_path": workspace.root_path,
                        "project_id": project_id or workspace.workspace_id,
                        "display_name": display_name or workspace.display_name,
                        "confirmed_by_user": True,
                    },
                },
            }
        actual_project_id = project_id or workspace.workspace_id
        project = ProjectRecord(
            project_id=actual_project_id,
            display_name=display_name or workspace.display_name or actual_project_id,
            workspace_ids=[workspace.workspace_id],
            repo_fingerprints=[repo_fingerprint_for_path(Path(workspace.root_path))],
            visibility="public",
            maintainers=[ProjectMaintainer(user_id=identity.user_id, role="maintainer", added_by=identity.user_id)],
            member_user_ids=[identity.user_id],
            created_by=identity.user_id,
        )
        result = self.team.upsert_project(project, identity)
        if result.get("status") == "ok":
            result["scope_sync"] = self.governance_sync.sync_scopes(identity)
            self.audit.record(
                "create_public_project_view",
                identity.user_id,
                "manage_project_view",
                "allow",
                "project_view_created",
                payload={"project_id": actual_project_id, "workspace_id": workspace.workspace_id},
            )
        return result

    def set_project_maintainers(
        self,
        project_id: str,
        maintainer_user_ids: list[str],
        display_name: str = "",
        create_if_missing: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "project_id": project_id}
        result = self.team.set_project_maintainers(
            project_id,
            maintainer_user_ids,
            identity,
            display_name=display_name,
            create_if_missing=create_if_missing,
        )
        if result.get("status") == "ok":
            result["scope_sync"] = self.governance_sync.sync_scopes(identity)
        return result

    def set_project_members(
        self,
        project_id: str,
        member_user_ids: list[str],
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "project_id": project_id}
        result = self.team.set_project_members(
            project_id,
            member_user_ids,
            identity,
        )
        if result.get("status") == "ok":
            result["scope_sync"] = self.governance_sync.sync_scopes(identity)
        return result

    def run_central_maintenance(self, limit: int = 20) -> dict[str, Any]:
        return self.team.run_maintenance_jobs(limit=limit, actor_user_id="central_steward")

    def doctor_context(self, workspace_path: str = ".", check_llm: bool = False) -> dict[str, Any]:
        identity = self.state.get_identity()
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resources = self.state.list_resources()
        meta = self.team.search_meta(identity, workspace) if identity else {}
        client_llm = client_side_llm_status(check_connection=check_llm)
        server_llm = server_side_llm_status(check_connection=check_llm)
        client_llm_ready = client_llm.get("doctor", {}).get("status") in {"ready", "disabled", "missing_api_key"}
        server_llm_ready = server_llm.get("doctor", {}).get("status") == "ready"
        checks = [
            {"name": "service", "status": "ok", "detail": "shared-context"},
            {"name": "version", "status": "ok", "detail": __version__},
            {"name": "identity", "status": "ok" if identity else "warning", "detail": identity.user_id if identity else "missing"},
            {"name": "workspace", "status": "ok" if workspace else "warning", "detail": workspace.workspace_id if workspace else "not_enabled"},
            {"name": "local_registry", "status": "ok", "detail": f"{len(resources)} manifests"},
            {"name": "central_search_registry", "status": "ok" if meta.get("status") == "ok" else "warning", "detail": f"{meta.get('resource_count', 0)} visible search resources"},
            {
                "name": "central_config",
                "status": "ok" if broker_url(self.runtime_config) else "warning",
                "detail": public_config(self.runtime_config),
            },
            {"name": "raw_text_cache", "status": "ok" if not (self.paths.cache / "materials").exists() else "warning", "detail": "no default material text cache"},
            {"name": "audit_log", "status": "ok", "detail": str(self.paths.logs / "audit.jsonl")},
            {"name": "ctx_home", "status": "ok", "detail": str(self.paths.root)},
            {"name": "client_side_llm", "status": "ok" if client_llm_ready else "warning", "detail": client_llm},
            {"name": "server_side_llm", "status": "ok" if server_llm_ready else "warning", "detail": server_llm},
        ]
        status = "ok" if all(item["status"] == "ok" for item in checks) else "warning"
        return {"status": status, "checks": checks}

    def _central_search_resources(self, identity: Identity, workspace, query: str, scope: str = "all", limit: int = 10) -> tuple[dict[str, Any], dict[str, Any]]:
        policies = self.state.get_policies()
        if not policies.team_broker_enabled:
            return {"status": "disabled", "resources": []}, {"status": "disabled", "reason": "team_broker_disabled"}
        cache = CentralSearchResultCache(self.state.store)
        key = cache.key(identity, workspace, query, scope, limit)
        if not hasattr(self.team, "search_meta"):
            return {"status": "central_search_unavailable", "resources": []}, {"status": "miss", "reason": "central_search_meta_unavailable"}
        meta = self.team.search_meta(identity, workspace)
        if meta.get("status") != "ok":
            return {"status": meta.get("status", "central_unavailable"), "resources": []}, {
                "status": "miss",
                "reason": meta.get("reason", meta.get("status", "central_search_meta_failed")),
                "meta": meta,
                "served_stale_cache": False,
            }
        expected_catalog = str(meta.get("catalog_version", ""))
        expected_permission = str(meta.get("permission_version", ""))
        cached, cache_status = cache.read(key, expected_catalog, expected_permission)
        if cached:
            return cached, {**cache_status, "meta": meta, "served_stale_cache": False}
        if not hasattr(self.team, "search_resources"):
            return {"status": "central_search_unavailable", "resources": []}, {"status": "miss", "reason": "central_search_unavailable", "meta": meta}
        result = self.team.search_resources(identity, workspace, query=query, scope=scope, limit=limit, rerank="auto")
        if result.get("status") == "ok":
            write_status = cache.write(key, result)
            return result, {"status": "refreshed", "cache_key": key, "write": write_status, "meta": meta}
        return result, {"status": "miss", "reason": result.get("reason", result.get("status", "central_search_failed")), "meta": meta}

    def _find_visible_or_local(self, resource_id: str, identity: Identity | None = None, workspace=None) -> ResourceManifest | None:
        local = self.state.find_resource(resource_id)
        if local:
            return local
        if identity is not None:
            if hasattr(self.team, "get_resource"):
                return self.team.get_resource(resource_id, identity, workspace)
        return None

    def _read_resource(self, resource: ResourceManifest, identity: Identity, workspace, load_mode: str) -> ReadResult:
        if is_generated_asset_projection(resource):
            result = self._read_generated_resource_slice(
                resource,
                operation=load_mode,
                query="",
                start_line=1,
                line_count=80,
            )
            result_status = str(result.get("status", "needs_permission"))
            if result_status not in {
                "readable_now",
                "summary_only",
                "missing",
                "owner_offline",
                "needs_permission",
                "forbidden",
                "revoked",
            }:
                result_status = "owner_offline"
            return ReadResult(
                result_status,  # type: ignore[arg-type]
                resource.resource_id,
                content=str(result.get("content", "")),
                content_hash=str(result.get("content_hash", "")),
                loaded_mode=str(result.get("loaded_mode", load_mode)),
                reason=str(result.get("reason", "")),
                source_boundary=str(
                    result.get(
                        "source_boundary",
                        "canonical_generated_revision",
                    )
                ),
            )
        if load_mode == "summary":
            return ReadResult(
                "readable_now",
                resource.resource_id,
                content=resource.content_index.summary,
                content_hash=resource.source.last_known_hash,
                loaded_mode="summary",
                source_boundary="manifest_summary",
            )
        if is_forbidden_generic_file_projection(resource):
            return ReadResult(
                "needs_permission",
                resource.resource_id,
                reason=ARTIFACT_REGISTRY_REQUIRED_REASON,
                loaded_mode=load_mode,
            )
        if resource.content_strategy.mode == "owner_read_through" and resource.owner_user_id != identity.user_id:
            if not hasattr(self.team, "read_through"):
                return ReadResult("owner_offline", resource.resource_id, reason="central_broker_unavailable", loaded_mode=load_mode)
            exact_version: dict[str, Any] = {}
            if is_artifact_registry_projection(resource):
                try:
                    exact_version = artifact_exact_read_version(resource)
                except ValueError as exc:
                    return ReadResult(
                        "needs_permission",
                        resource.resource_id,
                        reason=str(exc),
                        loaded_mode=load_mode,
                    )
            return self.team.read_through(
                resource.resource_id,
                identity,
                load_mode=load_mode,
                workspace=workspace,
                nonce=make_id("nonce"),
                **exact_version,
            )
        if resource.content_strategy.mode == "reference_only":
            return ReadResult("summary_only", resource.resource_id, content=resource.content_index.summary, loaded_mode="summary", reason="reference_only")
        return ReadResult(
            "needs_permission",
            resource.resource_id,
            reason="generic_source_reader_removed",
            loaded_mode=load_mode,
        )

    def _read_resource_slice(
        self,
        resource: ResourceManifest,
        identity: Identity,
        workspace,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ) -> dict[str, Any]:
        if is_generated_asset_projection(resource):
            return self._read_generated_resource_slice(
                resource,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
            )
        if operation == "summary":
            return {
                "status": "summary_only" if resource.content_strategy.mode == "reference_only" else "readable_now",
                "resource_id": resource.resource_id,
                "operation": operation,
                "content": resource.content_index.summary,
                "content_hash": resource.source.last_known_hash,
                "loaded_mode": "summary",
                "source_boundary": "manifest_summary",
            }
        if is_forbidden_generic_file_projection(resource):
            return {
                "status": "needs_permission",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": ARTIFACT_REGISTRY_REQUIRED_REASON,
            }
        if resource.content_strategy.mode == "owner_read_through" and resource.owner_user_id != identity.user_id:
            if not hasattr(self.team, "read_through_slice"):
                return {
                    "status": "owner_offline",
                    "resource_id": resource.resource_id,
                    "operation": operation,
                    "reason": "central_broker_unavailable",
                }
            exact_version: dict[str, Any] = {}
            if is_artifact_registry_projection(resource):
                try:
                    exact_version = artifact_exact_read_version(resource)
                except ValueError as exc:
                    return {
                        "status": "needs_permission",
                        "resource_id": resource.resource_id,
                        "operation": operation,
                        "reason": str(exc),
                    }
            return self.team.read_through_slice(
                resource.resource_id,
                identity,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
                workspace=workspace,
                nonce=make_id("nonce"),
                **exact_version,
            )
        if resource.content_strategy.mode == "reference_only":
            return {
                "status": "summary_only",
                "resource_id": resource.resource_id,
                "operation": operation,
                "content": resource.content_index.summary,
                "loaded_mode": "summary",
                "reason": "reference_only",
                "source_boundary": "manifest_summary",
            }
        return {
            "status": "needs_permission",
            "resource_id": resource.resource_id,
            "operation": operation,
            "reason": "generic_source_reader_removed",
        }

    def _read_generated_resource_slice(
        self,
        resource: ResourceManifest,
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
    ) -> dict[str, Any]:
        if not hasattr(self.team, "read_generated_asset"):
            return {
                "status": "owner_offline",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "central_generated_reader_unavailable",
            }
        try:
            request = generated_exact_read_request(
                resource,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
            )
        except ValueError as exc:
            return {
                "status": "needs_permission",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": str(exc),
            }
        try:
            result = dict(self.team.read_generated_asset(request))
        except Exception as exc:
            return {
                "status": "owner_offline",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": f"{type(exc).__name__}:{exc}",
            }
        if result.get("status") != "readable_now":
            return {
                **result,
                "resource_id": resource.resource_id,
                "operation": operation,
            }
        if (
            str(result.get("canonical_resource_id", ""))
            != str(request["canonical_resource_id"])
            or int(result.get("resolved_revision", 0) or 0)
            != int(request["exact_revision"])
            or str(result.get("content_hash", ""))
            != str(resource.source.last_known_hash)
            or str(result.get("scope_ref", ""))
            != str(request.get("scope_ref", ""))
            or str(result.get("grant_id", ""))
            != str(request.get("grant_id", ""))
            or str(result.get("operation", ""))
            != str(request["operation"])
        ):
            return {
                "status": "needs_permission",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "canonical_generated_exact_selector_mismatch",
            }
        return {
            **result,
            "resource_id": resource.resource_id,
            "operation": operation,
            "loaded_mode": operation,
            "source_boundary": "canonical_generated_revision",
        }

    def _upsert_resource_read_fingerprint(
        self,
        resource: ResourceManifest,
        identity: Identity,
        result: dict[str, Any],
        operation: str,
    ) -> dict[str, Any]:
        path = self.paths.cache / "hashes" / "source_fingerprints.json"
        source_key = stable_id("src", f"read:{identity.user_id}:{resource.resource_id}")
        payload = {
            "source_key": source_key,
            "resource_id": resource.resource_id,
            "workspace_id": resource.workspace_id,
            "owner_user_id": resource.owner_user_id,
            "source_type": resource.source.source_type,
            "source_display": resource.source.path_display or resource.source.relative_path,
            "content_hash": result.get("content_hash") or resource.source.last_known_hash,
            "access_status": result.get("status", ""),
            "last_operation": operation,
            "source_boundary": result.get("source_boundary", ""),
            "mtime_ns": 0,
            "size_bytes": 0,
            "does_not_cache_raw_text": True,
            "does_not_cache_query": True,
            "updated_at": now_iso(),
        }
        if resource.owner_user_id == identity.user_id and resource.source.locator:
            try:
                stat = Path(resource.source.locator).stat()
                payload["mtime_ns"] = stat.st_mtime_ns
                payload["size_bytes"] = stat.st_size
            except OSError:
                pass
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"items": {}})
            items = dict(data.get("items", {}))
            items[source_key] = payload
            self.state.store.write_json(
                path,
                {"updated_at": now_iso(), "items": items},
            )
        return {
            "status": "updated",
            "cache_key": source_key,
            "does_not_cache_raw_text": True,
            "does_not_cache_query": True,
        }

    def _local_file_reference_for(self, resource: ResourceManifest, identity: Identity, workspace) -> dict[str, Any] | None:
        if not is_artifact_registry_projection(resource):
            return None
        if workspace is None:
            return None
        same_workspace = (
            resource.owner_user_id == identity.user_id
            and resource.workspace_id
            and resource.workspace_id == workspace.workspace_id
            and resource.content_strategy.mode == "source_read"
        )
        same_device = bool(resource.source.owner_endpoint_id and resource.source.owner_endpoint_id == identity.local_device_id)
        local_path = local_candidate_path(resource, workspace, allow_locator=same_device or same_workspace)
        if local_path and same_device:
            return local_file_reference(resource, local_path, workspace, "same_device")
        if local_path and same_workspace:
            return local_file_reference(resource, local_path, workspace, "current_workspace")
        public_match = self._public_project_local_reference(resource, workspace)
        if public_match is not None:
            return public_match
        return None

    def _public_project_local_reference(self, resource: ResourceManifest, workspace) -> dict[str, Any] | None:
        if not resource.source.relative_path:
            return None
        local_path = Path(workspace.root_path) / resource.source.relative_path
        if not local_path.exists() or not local_path.is_file():
            return None
        workspace_repo = repo_fingerprint_for_path(Path(workspace.root_path))
        for project in self._team_projects():
            if project.visibility != "public":
                continue
            if not workspace_matches_project(workspace, workspace_repo, project):
                continue
            if resource_matches_project(resource, project):
                return local_file_reference(resource, local_path, workspace, "public_project_checkout", project.project_id)
        return None

    def _team_projects(self) -> list[ProjectRecord]:
        try:
            return self.team.list_projects()
        except Exception:
            return []


PERSONAL_PERMISSION_PRESETS: dict[str, dict[str, bool]] = {
    "unchanged": {},
    "default": {},
    "local_only": {
        "route_enabled": True,
        "hook_observation_enabled": True,
        "upload_enabled": False,
        "share_enabled": False,
        "workspace_index_enabled": True,
        "artifact_index_enabled": True,
        "owner_read_through_enabled": False,
        "team_broker_enabled": False,
        "snapshot_fallback_enabled": False,
    },
    "strict_private": {
        "route_enabled": True,
        "hook_observation_enabled": True,
        "upload_enabled": False,
        "share_enabled": False,
        "workspace_index_enabled": True,
        "artifact_index_enabled": True,
        "owner_read_through_enabled": False,
        "team_broker_enabled": False,
        "snapshot_fallback_enabled": False,
        "distill_enabled": False,
    },
    "team_sharing_off": {
        "upload_enabled": False,
        "share_enabled": False,
        "owner_read_through_enabled": False,
        "team_broker_enabled": True,
        "snapshot_fallback_enabled": True,
    },
    "team_sharing_on": {
        "upload_enabled": True,
        "share_enabled": True,
        "owner_read_through_enabled": True,
        "team_broker_enabled": True,
        "snapshot_fallback_enabled": True,
    },
}

PROTECTED_BLOCKED_PATTERNS = [".env", "*.local.*", ".ctx/**", ".share-context/**", ".shared-context/**", ".git/**", ".svn/**"]


def policy_diff(before: LocalPolicies, after: LocalPolicies) -> dict[str, dict[str, Any]]:
    before_plain = to_plain(before)
    after_plain = to_plain(after)
    return {
        key: {"before": before_plain.get(key), "after": after_plain.get(key)}
        for key in after_plain
        if before_plain.get(key) != after_plain.get(key)
    }


def personal_permission_logic(policies: LocalPolicies) -> dict[str, Any]:
    return {
        "route_enabled": {
            "value": policies.route_enabled,
            "controls": "是否允许本机推荐、路由和可见资源检索。",
            "when_false": "recommend_context_resources 会被 PolicyGate 拒绝；Agent hook 入口会提前跳过，原因是 route_disabled。",
        },
        "hook_observation_enabled": {
            "value": policies.hook_observation_enabled,
            "controls": "是否允许已注册的 Agent hook 在本机观察低频事件并转交 Sidecar。",
            "when_false": "hook handler 仍会 fail-open 让 Agent 正常继续，但 Sidecar 会在进入事件归一化前跳过，原因是 hook_observation_disabled。",
        },
        "upload_enabled": {
            "value": policies.upload_enabled,
            "controls": "是否允许把本机已索引 manifest 发布到 Team Broker。",
            "when_false": "submit_context_resource 会被拒绝，原因是 upload_disabled。",
        },
        "share_enabled": {
            "value": policies.share_enabled,
            "controls": "是否允许本机参与团队共享语义。",
            "when_false": "即使 upload_enabled 为 true，发布也会因 share_disabled 被拒绝。",
        },
        "team_broker_enabled": {
            "value": policies.team_broker_enabled,
            "controls": "是否允许本机连接中央 Team Broker 进行发布、团队目录、read-through 或访问请求。",
            "when_false": "团队能力关闭；本机 workspace 推荐仍可在 route_enabled 为 true 时使用。",
        },
        "owner_read_through_enabled": {
            "value": policies.owner_read_through_enabled,
            "controls": "是否允许其他已授权用户通过 resource_id 请求本机 owner-side 精读。",
            "when_false": "其他用户打包该 owner_read_through 资源时会被跳过，原因是 owner_read_through_disabled。",
        },
        "workspace_index_enabled": {
            "value": policies.workspace_index_enabled,
            "controls": "是否允许当前启用工作区建立本机索引和 route hints。",
        },
        "artifact_index_enabled": {
            "value": policies.artifact_index_enabled,
            "controls": "是否允许专用 Artifact Registry 解析、登记和读取外部事实资产。",
        },
        "snapshot_fallback_enabled": {
            "value": policies.snapshot_fallback_enabled,
            "controls": "是否允许使用授权摘要快照作为 owner 离线时的降级材料。",
        },
        "distill_enabled": {
            "value": policies.distill_enabled,
            "controls": "是否允许用户蒸馏 Route 从授权工作对话形成 owner-specific 工作知识卡；原始聊天只留本机。默认关闭，需用户显式开启。",
        },
        "permission_boundary": "这些都是本机个人策略，只限制本机参与和本机授权范围；不授予团队角色、不设置项目负责人、不修改中央服 ACL。",
    }


def normalize_personal_roots(values: list[str]) -> dict[str, list[str]]:
    accepted: list[str] = []
    rejected: list[str] = []
    for raw in values:
        text = str(raw).strip()
        if not text:
            rejected.append(str(raw))
            continue
        path = Path(text).expanduser().resolve()
        if path == Path(path.anchor):
            rejected.append(str(raw))
            continue
        accepted.append(str(path))
    return {"accepted": unique_strings(accepted), "rejected": rejected}


def normalize_extensions(values: list[str]) -> list[str]:
    normalized = []
    for raw in values:
        text = str(raw).strip().lower()
        if not text:
            continue
        normalized.append(text if text.startswith(".") else f".{text}")
    return unique_strings(normalized)


def protected_blocked_patterns(values: list[str]) -> list[str]:
    return unique_strings([*PROTECTED_BLOCKED_PATTERNS, *[str(item).strip() for item in values if str(item).strip()]])


def unique_strings(values: list[str]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in values:
        if value not in seen:
            result.append(value)
            seen.add(value)
    return result


def identity_payload(identity: Identity | None) -> dict[str, Any]:
    if identity is None:
        return {"exists": False, "user_id": None}
    return {
        "exists": True,
        "user_id": identity.user_id,
        "display_name": identity.display_name,
        "team_id": identity.team_id,
        "local_device_id": identity.local_device_id,
    }


def handbook_string_list(
    value: list[str] | None,
    field: str,
    *,
    default: list[str] | None = None,
) -> list[str]:
    if value is None:
        return list(default or [])
    if not isinstance(value, list) or any(not isinstance(item, str) for item in value):
        raise ValueError(f"handbook_{field}_string_array_required")
    return list(value)


def identity_required_for_central_usage(query: str = "", workspace_path: str = ".") -> dict[str, Any]:
    arguments: dict[str, Any] = {
        "user_id": "$USER_ID_FROM_CHAT",
        "team_id": "default-team",
    }
    return {
        "status": "identity_required",
        "requires_user_confirmation": False,
        "identity": {"exists": False, "user_id": None},
        "workspace": {"workspace_path": workspace_path, "enabled": False, "required_for_central_usage": False},
        "ai_message": "访问中央服资源只需要 shared-context user_id，不需要启用当前项目。请询问用户的 gz#### user_id 后调用 setup_identity_tool。",
        "allowed_next_actions": ["ask_user_id", "setup_identity_tool"],
        "next_mcp_call": {
            "tool_name": "setup_identity_tool",
            "arguments": arguments,
        },
        "after_success": {
            "tool_name": "recommend_context_resources_tool",
            "arguments": {"query": query, "workspace_path": workspace_path},
        },
    }


def agent_setup_flow(
    probe: dict[str, Any],
    identity: Identity | None,
    user_id_hint: str = "",
    containing_workspace: Any | None = None,
) -> dict[str, Any]:
    suggested_user_id = user_id_hint or (identity.user_id if identity else "")
    workspace_root = probe.get("workspace_root") or probe.get("workspace_path") or "."
    required_inputs: list[dict[str, Any]] = []
    if not suggested_user_id:
        required_inputs.append(
            {
                "id": "user_id",
                "label": "user_id",
                "validation": r"^gz\d{4}$",
                "example": "gz1270",
                "ask": "请回复你的 shared-context user_id，格式是 gz 加 4 位数字，例如 gz1270。",
            }
        )
    prompt_parts = []
    if not suggested_user_id:
        prompt_parts.append("我需要先完成 shared-context 初始化。请回复你的 user_id，格式是 gz 加 4 位数字，例如 gz1270。")
    else:
        prompt_parts.append(f"我将使用 user_id `{suggested_user_id}` 初始化 shared-context。")
    prompt_parts.append(f"当前目录将作为 shared-context 工作区启用：`{workspace_root}`。")
    if containing_workspace:
        prompt_parts.append(f"注意：当前目录位于已启用的上层工作区 `{containing_workspace.root_path}` 内，本次会按当前目录单独启用。")
    next_arguments: dict[str, Any] = {
        "workspace_path": workspace_root,
        "opened_by_agent": "mcp",
    }
    if suggested_user_id:
        next_arguments["user_id"] = suggested_user_id
    else:
        next_arguments["user_id"] = "$USER_ID_FROM_CHAT"
    return {
        "mode": "agent_chat",
        "purpose": "在 Agent 对话中完成 user_id 填写并启用工作区，不要求用户打开命令行或弹窗。",
        "agent_should_ask_user": not suggested_user_id,
        "agent_prompt": "\n".join(prompt_parts),
        "required_user_inputs": required_inputs,
        "next_mcp_call": {
            "tool_name": "setup_workspace_tool",
            "arguments": next_arguments,
        },
        "after_success": {
            "tool_name": "recommend_context_resources_tool",
            "arguments": {"workspace_path": workspace_root},
        },
        "fallback_only": "CLI 的 --prompt-user-id / Windows 弹窗只作为非 Agent 场景 fallback。",
    }


def discover_probe_markers(root: Path, limit: int = 30) -> list[str]:
    try:
        policies = LocalPolicies()
        inventory = discover_context_inventory(root, policies, limit=limit)
        return [path.relative_to(root).as_posix() for path in inventory.paths]
    except Exception:
        return []


def merge_candidate_payloads(local: list[dict[str, Any]], central: list[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    merged: dict[str, dict[str, Any]] = {}
    for candidate in [*central, *local]:
        resource_id = str(candidate.get("resource_id", ""))
        if not resource_id:
            continue
        existing = merged.get(resource_id)
        if existing is None or float(candidate.get("confidence", 0.0)) > float(existing.get("confidence", 0.0)):
            merged[resource_id] = candidate
    return sorted(
        merged.values(),
        key=lambda item: (float(item.get("confidence", 0.0)), str(item.get("updated_at", ""))),
        reverse=True,
    )[: max(0, limit)]


def sanitize_manifest(resource: ResourceManifest) -> dict[str, Any]:
    return {
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "owner_user_id": resource.owner_user_id,
        "space": resource.space,
        "visibility": resource.visibility,
        "workspace_id": resource.workspace_id,
        "status": resource.status,
        "source": {
            "source_type": resource.source.source_type,
            "path_display": resource.source.path_display,
            "relative_path": resource.source.relative_path,
            "owner_endpoint": "registered" if resource.source.owner_endpoint_id else "",
            "last_known_hash": resource.source.last_known_hash,
        },
        "content_strategy": to_plain(resource.content_strategy),
        "access": to_plain(resource.access),
        "content_index": to_plain(resource.content_index),
        "quality": to_plain(resource.quality),
        "updated_at": resource.updated_at,
    }


def risk_policy_payload(resource: ResourceManifest) -> dict[str, Any]:
    risks = central_risk_flags(resource)
    return {
        "risk_flags": risks,
        "requires_user_confirmation": requires_confirmation_for_risks(risks),
        "full_read_blocked": blocks_full_read_for_risks(risks),
        "snapshot_blocked": blocks_snapshot_for_risks(risks),
    }


def resource_usage_guidance(
    resource: ResourceManifest,
    identity: Identity,
    workspace: Any | None = None,
    local_reference: dict[str, Any] | None = None,
) -> dict[str, Any]:
    is_owner = resource.owner_user_id == identity.user_id
    same_workspace = bool(workspace and resource.workspace_id and resource.workspace_id == workspace.workspace_id)
    operations = ["summary"] if resource.content_strategy.mode == "reference_only" else ["summary", "search", "line_range", "full_text"]
    risks = central_risk_flags(resource)
    if blocks_full_read_for_risks(risks):
        operations = ["summary"]
    if local_reference:
        return {
            "read_path": "local_agent_file_tools_preferred",
            "reason": "该资源已映射到本机文件；shared-context 只负责发现和指路，Agent 应使用普通本地文件工具读取、搜索和编辑。",
            "local_relative_path": local_reference.get("local_relative_path", ""),
            "local_absolute_path": local_reference.get("local_absolute_path", ""),
            "local_resolution_reason": local_reference.get("reason", ""),
            "hash_status": local_reference.get("hash_status", ""),
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": False,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "recommended_flow": ["use_normal_agent_file_search_or_read_for_local_workspace", "use_shared_context_only_for_discovery_and_remote_resources", "get_context_pack_when_teammate_or_snapshot_resources_are_needed"],
        }
    if resource.content_strategy.mode == "owner_read_through" and not is_owner:
        return {
            "read_path": "shared_context_read",
            "reason": "这是同事拥有的资源；Agent 只能通过 resource_id 调用 shared-context 精读或打包，不能尝试按 path_display 直接读远端路径。",
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": True,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "recommended_flow": ["inspect_context_resource", "read_context_resource:summary", "read_context_resource:search_or_line_range", "get_context_pack_when_needed"],
        }
    if resource.content_strategy.mode == "reference_only":
        return {
            "read_path": "manifest_summary_only",
            "reason": "该资源只允许查看 manifest 摘要，不能加载原文。",
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": resource.owner_user_id != identity.user_id,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": False,
            "recommended_flow": ["inspect_context_resource", "request_context_access_if_summary_not_enough"],
        }
    if is_owner and same_workspace and resource.source.relative_path:
        return {
            "read_path": "local_agent_file_tools_preferred",
            "reason": "这是当前已启用工作区内的本机资源；shared-context 只负责发现和指路，Agent 应使用普通本地文件工具读取、搜索和编辑。",
            "local_relative_path": resource.source.relative_path,
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": False,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "recommended_flow": ["use_normal_agent_file_search_or_read_for_local_workspace", "use_shared_context_only_for_discovery_and_remote_resources", "get_context_pack_when_teammate_or_snapshot_resources_are_needed"],
        }
    if is_owner:
        return {
            "read_path": "local_owner_resource_or_shared_context_read",
            "reason": "这是当前用户拥有的资源；如果文件在当前 Agent 可访问工作区内，优先使用普通本地文件工具；只有本地无法定位时，才按 resource_id 通过 shared-context 精读。",
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": False,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "recommended_flow": [
                "inspect_context_resource",
                "try_normal_agent_file_search_or_read_when_local_path_is_available",
                "fallback_to_read_context_resource_by_resource_id_only_when_not_local",
            ],
        }
    return {
        "read_path": "shared_context_read",
        "reason": "该资源不属于当前用户；只能通过 shared-context 的授权读取入口渐进访问。",
        "allowed_shared_context_operations": operations,
        "must_not_use_path_for_remote": True,
        "must_not_modify_remote": True,
        "supports_progressive_disclosure": True,
        "recommended_flow": ["inspect_context_resource", "read_context_resource:summary", "read_context_resource:search_or_line_range", "get_context_pack_when_needed"],
    }


def personal_permission_intent(query: str) -> dict[str, Any] | None:
    normalized = query.strip().lower()
    if not normalized:
        return None
    if any(marker in normalized for marker in ["恢复默认权限", "重置权限", "默认权限", "reset permissions", "default permissions"]):
        return {"preset": "default"}
    if any(marker in normalized for marker in ["严格隐私", "最隐私", "strict private", "private mode"]):
        return {"preset": "strict_private"}
    if any(marker in normalized for marker in ["只保留本机", "只用本机", "本机模式", "本地模式", "local only", "关闭中央服", "禁用中央服", "关闭团队目录", "关闭team broker", "关闭 team broker"]):
        return {"preset": "local_only"}
    if any(marker in normalized for marker in ["允许团队共享", "开启团队共享", "打开团队共享", "允许团队分享", "开启团队分享", "打开团队分享", "恢复团队共享", "恢复团队分享", "team sharing on"]):
        return {"preset": "team_sharing_on"}
    if any(marker in normalized for marker in ["关闭团队共享", "关闭团队分享", "不要团队共享", "不要团队分享", "不分享给团队", "禁止团队分享", "禁止发布", "关闭上传", "team sharing off"]):
        return {"preset": "team_sharing_off"}
    if any(marker in normalized for marker in ["权限", "permission", "隐私", "privacy"]) and any(marker in normalized for marker in ["查看", "看一下", "当前", "现在"]):
        return {"preset": "unchanged"}
    return None


def wants_workspace_enable(query: str) -> bool:
    normalized = query.strip().lower()
    if not normalized:
        return False
    phrases = [
        "启用当前项目",
        "启用这个项目",
        "启用项目",
        "初始化当前项目",
        "初始化这个项目",
        "注册当前项目",
        "注册这个项目",
        "接入当前项目",
        "接入这个项目",
        "激活当前项目",
        "激活这个项目",
        "启动当前项目",
        "setup current project",
        "setup workspace",
        "enable current project",
        "enable workspace",
    ]
    return any(phrase in normalized for phrase in phrases)


def user_context_query_target(query: str) -> str:
    normalized = query.strip().lower()
    if not normalized:
        return ""
    match = re.search(r"\bgz\d{4}\b", normalized)
    if not match:
        return ""
    has_user_marker = any(marker in normalized for marker in ["用户", "同事", "成员", "user"])
    has_context_marker = any(marker in normalized for marker in ["项目", "资源", "能力", "工作区", "上下文", "有什么", "有哪些", "看一下", "查一下"])
    if has_user_marker and has_context_marker:
        return match.group(0)
    return ""


def enable_workspace_message(ready: dict[str, Any]) -> str:
    status = ready.get("status")
    if status == "ready":
        workspace = ready.get("workspace", {})
        root = workspace.get("root_path") or workspace.get("workspace_root") or workspace.get("workspace_path") or ""
        return f"当前项目已作为 shared-context 工作区启用：`{root}`。这是上下文接入状态，不是启动业务服务。"
    if status == "identity_required":
        return "要启用当前项目为 shared-context 工作区，需要先在聊天里收集 user_id，然后继续调用 agent_setup_flow 指向的 MCP 工具；不要让用户去启动服务器或执行命令行。"
    if status == "setup_required":
        return "当前目录可以启用为 shared-context 工作区。请按 agent_setup_flow 继续完成 MCP setup；这不是运行后端服务。"
    return str(ready.get("ai_message") or "请按返回状态继续处理 shared-context 工作区启用流程。")


def wants_public_project_view(query: str) -> bool:
    normalized = query.strip().lower()
    if not normalized:
        return False
    if "公共项目" not in normalized and "public project" not in normalized:
        return False
    return any(token in normalized for token in ["提成", "提升", "建立", "创建", "设为", "promote", "create"])


def wants_context_refresh(query: str) -> bool:
    normalized = query.strip().lower()
    if not normalized:
        return False
    phrases = [
        "刷新当前项目",
        "刷新这个项目",
        "刷新项目上下文",
        "刷新当前项目上下文",
        "刷新当前项目规则",
        "刷新项目规则",
        "当前项目规则",
        "当前项目上下文",
        "加载当前项目规则",
        "重新加载当前项目规则",
        "重新索引当前项目",
        "重新索引项目",
        "更新当前项目上下文",
        "refresh current project",
        "refresh workspace",
        "refresh project context",
        "reload project rules",
        "reindex workspace",
        "总结一下当前方案",
        "总结刚才的方案",
        "记录这次方案调整",
        "记录刚才的方案调整",
        "更新设计演进",
        "刷新设计演进",
        "record this design change",
        "refresh design evolution",
    ]
    return any(phrase in normalized for phrase in phrases)


def background_silence_threshold_seconds() -> int:
    import os

    raw = os.environ.get("SHARED_CONTEXT_LONG_SILENCE_SECONDS", "1800")
    try:
        return max(60, min(86400, int(raw)))
    except ValueError:
        return 1800


def background_silence_repeat_interval_seconds(threshold_seconds: int | None = None) -> int:
    import os

    threshold = threshold_seconds or background_silence_threshold_seconds()
    raw = os.environ.get("SHARED_CONTEXT_LONG_SILENCE_REPEAT_SECONDS", "21600")
    try:
        configured = int(raw)
    except ValueError:
        configured = 21600
    return max(threshold, min(86400, configured))


def normalize_context_trigger(value: str) -> str:
    return (value or "explicit_refresh").strip()


def artifact_exact_read_version(
    resource: ResourceManifest,
) -> dict[str, Any]:
    """Extract the immutable version tuple required for one exact cview read."""

    metadata = dict(resource.source.metadata)
    canonical_resource_id = str(
        metadata.get("canonical_resource_id", "")
    )
    canonical_view_id = str(metadata.get("canonical_view_id", ""))
    canonical_record_revision = int(
        metadata.get("canonical_record_revision", 0) or 0
    )
    canonical_view_revision = int(
        metadata.get("canonical_view_revision", 0) or 0
    )
    full_content_digest = str(metadata.get("full_content_digest", ""))
    if (
        not resource.resource_id.startswith("cview_")
        or canonical_view_id != resource.resource_id
        or not canonical_resource_id.startswith("cart_")
        or canonical_record_revision < 1
        or canonical_view_revision < 1
        or not full_content_digest.startswith("sha256:")
    ):
        raise ValueError("artifact_exact_read_version_required")
    return {
        "expected_canonical_record_revision": canonical_record_revision,
        "expected_full_content_digest": full_content_digest,
        "expected_canonical_view_revision": canonical_view_revision,
    }


def generated_exact_read_request(
    resource: ResourceManifest,
    *,
    operation: str,
    query: str,
    start_line: int,
    line_count: int,
) -> dict[str, Any]:
    """Build the sole exact-revision read request for a Generated result."""

    if operation not in {"summary", "search", "line_range", "full_text"}:
        raise ValueError("canonical_generated_read_operation_invalid")
    metadata = dict(resource.source.metadata)
    canonical_id = str(metadata.get("canonical_resource_id", ""))
    exact_revision = int(
        metadata.get("exact_canonical_revision", 0) or 0
    )
    exact_hash = str(
        metadata.get("exact_canonical_content_hash", "")
    )
    scope_ref = str(metadata.get("governed_scope_ref", ""))
    grant_id = str(metadata.get("grant_id", ""))
    if (
        metadata.get("identity_kind") != "canonical_generated_asset"
        or metadata.get("manifest_kind") != "generated_route_asset"
        or canonical_id != resource.resource_id
        or exact_revision < 1
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", exact_hash)
        or resource.source.last_known_hash != exact_hash
        or bool(scope_ref) != bool(grant_id)
    ):
        raise ValueError("canonical_generated_exact_read_version_required")
    return {
        "canonical_resource_id": canonical_id,
        "exact_revision": exact_revision,
        "operation": operation,
        "scope_ref": scope_ref,
        "grant_id": grant_id,
        "query": str(query),
        "start_line": max(1, int(start_line)),
        "line_count": max(1, min(500, int(line_count))),
    }


def parse_optional_nonnegative_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def context_trigger_key(trigger_name: str) -> str:
    return normalize_context_trigger(trigger_name)


def context_trigger_entry(runtime: dict[str, Any], workspace_id: str, trigger_name: str) -> dict[str, Any]:
    workspace_entry = dict(runtime.get("workspaces", {}).get(workspace_id, {}))
    triggers = dict(workspace_entry.get("triggers", {}))
    return dict(triggers.get(context_trigger_key(trigger_name), {}))


def context_event_key(event_name: str) -> str:
    return (event_name or "").strip().lower().replace("-", "_")


def context_event_entry(runtime: dict[str, Any], workspace_id: str, event_name: str) -> dict[str, Any]:
    workspace_entry = dict(runtime.get("workspaces", {}).get(workspace_id, {}))
    events = dict(workspace_entry.get("events", {}))
    return dict(events.get(context_event_key(event_name), {}))


def server_side_llm_status(check_connection: bool = False) -> dict[str, Any]:
    doctor = llm_doctor(check_connection=check_connection)
    return {
        "role": "central_server_owned",
        "status": "not_executed_in_local_sidecar",
        "note": "Central Steward LLM 由中央服模块执行；插件侧只负责上报和读取，不直接调用服务器侧整理逻辑。",
        "doctor": doctor,
    }


def client_side_llm_status(check_connection: bool = False) -> dict[str, Any]:
    doctor = plugin_llm_doctor(check_connection=check_connection)
    return {
        "role": "local_sidecar_owned",
        "status": "available_for_local_enrichment" if doctor.get("status") == "ready" else "fallback_safe",
        "note": "插件侧 LLM 只在本机授权材料上做摘要、标签、意图和 project_context_role 预处理；失败时降级到确定性摘要。",
        "doctor": doctor,
    }


def local_candidate_path(resource: ResourceManifest, workspace: Any, allow_locator: bool = False) -> Path | None:
    if resource.source.relative_path:
        candidate = (Path(workspace.root_path) / resource.source.relative_path).resolve()
        if candidate.exists() and candidate.is_file():
            return candidate
    if allow_locator and resource.source.locator:
        candidate = Path(resource.source.locator).expanduser().resolve()
        if candidate.exists() and candidate.is_file():
            return candidate
    return None


def local_file_reference(
    resource: ResourceManifest,
    local_path: Path,
    workspace: Any,
    reason: str,
    project_id: str = "",
) -> dict[str, Any]:
    local_path = local_path.resolve()
    workspace_root = Path(workspace.root_path).resolve()
    try:
        local_relative_path = local_path.relative_to(workspace_root).as_posix()
    except ValueError:
        local_relative_path = ""
    hash_status, local_hash = local_hash_status(local_path, resource.source.last_known_hash)
    payload = {
        "resource_id": resource.resource_id,
        "title": resource.title,
        "resource_type": resource.resource_type,
        "local_relative_path": local_relative_path,
        "path_display": local_relative_path or resource.source.path_display or resource.source.relative_path,
        "content_hash": resource.source.last_known_hash,
        "local_content_hash": local_hash,
        "hash_status": hash_status,
        "reason": reason,
        "matched_project_id": project_id,
        "recommended_flow": ["rg_or_agent_file_search", "read_local_file_lines", "edit_with_agent_file_tools_if_needed"],
        "shared_context_did_not_read_raw_text": True,
    }
    if not local_relative_path:
        payload["local_absolute_path"] = str(local_path)
    if hash_status == "different":
        payload["warning"] = "local_file_hash_differs_from_manifest_use_current_workspace_as_fact"
    return payload


def local_file_tools_result(resource: ResourceManifest, operation: str, reference: dict[str, Any]) -> dict[str, Any]:
    return {
        "status": "use_local_file_tools",
        "resource_id": resource.resource_id,
        "operation": operation,
        "loaded_mode": "local_file_reference",
        "content_hash": reference.get("content_hash") or resource.source.last_known_hash,
        "local_content_hash": reference.get("local_content_hash", ""),
        "hash_status": reference.get("hash_status", ""),
        "source_boundary": "current_workspace_local_file_reference",
        "reason": "current_workspace_file_should_be_read_with_agent_native_file_tools",
        "local_relative_path": reference.get("local_relative_path", ""),
        "local_absolute_path": reference.get("local_absolute_path", ""),
        "path_display": reference.get("path_display") or resource.source.path_display or resource.source.relative_path,
        "content": "",
        "matches": [],
        "lines": [],
        "shared_context_did_not_read_raw_text": True,
        "recommended_flow": ["rg_or_agent_file_search", "read_local_file_lines", "edit_with_agent_file_tools_if_needed"],
    }


def local_hash_status(local_path: Path, expected_hash: str) -> tuple[str, str]:
    if not expected_hash:
        return "unknown", ""
    try:
        local_hash = sha256_file(local_path)
    except OSError:
        return "unknown", ""
    return ("match" if local_hash == expected_hash else "different"), local_hash


def workspace_matches_project(workspace: Any, workspace_repo: str, project: ProjectRecord) -> bool:
    return bool(
        workspace.workspace_id == project.project_id
        or workspace.workspace_id in project.workspace_ids
        or (workspace_repo and workspace_repo in project.repo_fingerprints)
    )


def resource_matches_project(resource: ResourceManifest, project: ProjectRecord) -> bool:
    metadata = resource.source.metadata
    return bool(
        metadata.get("matched_project_id") == project.project_id
        or metadata.get("matched_public_project_id") == project.project_id
        or resource.resource_id in project.official_resource_ids
        or resource.workspace_id == project.project_id
        or resource.workspace_id in project.workspace_ids
        or (
            metadata.get("central_view_route") == "projects"
            and resource.source.repo_fingerprint
            and resource.source.repo_fingerprint in project.repo_fingerprints
        )
    )
