from __future__ import annotations

import shutil
import time
from copy import deepcopy
from pathlib import Path
from typing import Any

from ..contracts.audit import AuditLog
from ..contracts.auth import AuthManager
from ..contracts.config import broker_token, broker_url, load_runtime_config, owner_endpoint_token, owner_endpoint_url, public_config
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
from .pack import build_context_pack
from ..contracts.policy import PolicyError, PolicyGate
from ..contracts.risk import blocks_full_read_for_risks, blocks_snapshot_for_risks, central_risk_flags, requires_confirmation_for_risks, risk_reason
from .recommendation import RecommendationEngine
from .search_cache import CentralSearchResultCache
from .source_reader import LocalSourceReader, discover_context_files
from .state import LocalState, find_vcs_root, infer_workspace_id, repo_fingerprint_for_path
from .central_client import DisabledTeamClient, HttpTeamBrokerClient
from .extraction import ProjectContextAssetExtractionEngine
from .plugin_llm import plugin_llm_doctor
from ..central.steward_llm import llm_doctor
from ..contracts.utils import make_id, now_iso, sha256_file, stable_id, to_plain
from ..version import __version__

CONTEXT_TRIGGER_SCHEMA_VERSION = "context_triggers.v1"
CONTEXT_TRIGGER_CONFIGS: dict[str, dict[str, Any]] = {
    "explicit_refresh": {
        "route_event": "refresh_project_context_assets",
        "default_min_interval_seconds": 0,
        "idle_threshold_seconds": 0,
        "description": "用户、Agent 或 CLI 明确要求刷新当前项目上下文。",
    },
    "service_reconcile": {
        "route_event": "refresh_project_context_assets",
        "default_min_interval_seconds": 3600,
        "idle_threshold_seconds": 0,
        "description": "Sidecar 启动或恢复后，对已启用工作区做低频补偿刷新。",
    },
    "idle_tick": {
        "route_event": "refresh_project_context_assets",
        "default_min_interval_seconds": 600,
        "idle_threshold_seconds": 600,
        "description": "外部 Agent/脚本确认当前窗口已空闲一段时间后触发的低频刷新。",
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
        if central_url and self.owner_endpoint_url and not self.owner_endpoint_token:
            self.owner_endpoint_token = AuthManager(self.paths).get_or_create_token()
        self.recommender = RecommendationEngine()

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "shared-context",
            "version": __version__,
            "ctx_home": str(self.paths.root),
            "team_home": str(self.paths.team_root),
            "central": {
                "configured": bool(central_url := broker_url(self.runtime_config)),
                "url": central_url,
                "transport": "http_broker" if central_url else "not_configured",
            },
        }

    def set_personal_permissions(
        self,
        preset: str = "unchanged",
        route_enabled: bool | None = None,
        upload_enabled: bool | None = None,
        share_enabled: bool | None = None,
        workspace_index_enabled: bool | None = None,
        personal_asset_discovery_enabled: bool | None = None,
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
            "upload_enabled": upload_enabled,
            "share_enabled": share_enabled,
            "workspace_index_enabled": workspace_index_enabled,
            "personal_asset_discovery_enabled": personal_asset_discovery_enabled,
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

    def setup_workspace(
        self,
        workspace_path: str = ".",
        user_id: str = "",
        display_name: str = "",
        team_id: str = "default-team",
        workspace_id: str = "",
        opened_by_agent: str = "unknown",
        confirmed_by_user: bool = False,
        index_project_context: bool = True,
        force: bool = False,
    ) -> dict[str, Any]:
        probe = self.probe_workspace(workspace_path)
        if probe["status"] != "ok":
            return probe
        identity = self.state.get_identity()
        existing = self.state.find_workspace(workspace_path=Path(probe["workspace_root"]), exact=True)
        if existing and existing.enabled and identity and not force:
            return {
                "status": "ready",
                "already_enabled": True,
                "index_skipped": True,
                "requires_user_confirmation": False,
                "identity": identity_payload(identity),
                "workspace": to_plain(existing),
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
        else:
            if user_id or display_name or team_id:
                identity = self.state.register_identity(user_id or identity.user_id, display_name=display_name or identity.display_name, team_id=team_id or identity.team_id)
        workspace = self.state.enable_workspace(
            Path(probe["workspace_root"]),
            workspace_id=workspace_id or probe["suggested_workspace_id"],
            display_name=display_name or probe["suggested_display_name"],
            opened_by_agent=opened_by_agent,
        )
        index_result = None
        if index_project_context:
            index_result = self.index_workspace_assets(workspace.root_path, trigger_event="workspace_enabled")
        self.team.register_owner_endpoint(
            identity.local_device_id,
            identity.user_id,
            self.paths.root,
            status="online",
            url=self.owner_endpoint_url,
            token=self.owner_endpoint_token,
        )
        self.audit.record("setup_workspace", identity.user_id, "setup_workspace", "allow", "workspace_enabled", payload={"workspace_id": workspace.workspace_id})
        return {
            "status": "ready",
            "requires_user_confirmation": False,
            "identity": identity_payload(identity),
            "workspace": to_plain(workspace),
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

    def index_workspace_assets(self, workspace_path: str = ".", trigger_event: str = "index_workspace") -> dict[str, Any]:
        identity = self.state.require_identity()
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        if workspace is None or not workspace.enabled:
            return {"status": "workspace_not_enabled", "workspace_path": workspace_path}
        event = ContextEvent(
            identity.user_id,
            trigger_event,
            "local_sidecar",
            workspace_path=workspace.root_path,
            payload={"route_scope": "project_context_assets"},
        )
        try:
            PolicyGate(self.state.get_policies()).require(event, identity=identity, workspace=workspace)
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc)}
        result = ProjectContextAssetExtractionEngine(self.state).run(
            identity,
            workspace,
            self.state.get_policies(),
            trigger_event=trigger_event,
        )
        central_publish_ids = result.get("effects_applied", {}).get("central_publish_resource_ids", [])
        result["central_publish"] = self._auto_publish_project_context_assets(central_publish_ids, identity)
        self.audit.record(
            "project_context_assets_route",
            identity.user_id,
            trigger_event,
            "allow",
            "project_context_assets_effects_applied",
            payload={
                "indexed_resources": result.get("indexed_resources", 0),
                "signals": result.get("signals_detected", 0),
                "plans": result.get("plans_created", 0),
                "central_publish_requested": len(central_publish_ids),
                "central_publish_status": result["central_publish"].get("status", ""),
            },
        )
        return result

    def run_context_triggers(
        self,
        workspace_path: str = ".",
        trigger_name: str = "explicit_refresh",
        idle_seconds: int = 0,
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
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "trigger_name": trigger}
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
        results = [
            self._run_context_trigger_for_workspace(
                workspace,
                trigger_name=trigger,
                route_event=str(config["route_event"]),
                idle_seconds=int(idle_seconds or 0),
                idle_threshold_seconds=int(config["idle_threshold_seconds"]),
                min_interval_seconds=min_interval,
                force=force,
            )
            for workspace in workspaces
        ]
        executed = [item for item in results if item.get("status") == "ok" and item.get("route_result")]
        skipped = [item for item in results if item.get("status") == "skipped"]
        return {
            "status": "ok",
            "trigger_name": trigger,
            "description": config["description"],
            "all_workspaces": all_workspaces,
            "workspace_count": len(workspaces),
            "routes_executed": len(executed),
            "routes_skipped": len(skipped),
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
        route_event: str,
        idle_seconds: int,
        idle_threshold_seconds: int,
        min_interval_seconds: int,
        force: bool,
    ) -> dict[str, Any]:
        if idle_threshold_seconds and idle_seconds < idle_threshold_seconds:
            return {
                "status": "skipped",
                "reason": "idle_threshold_not_met",
                "trigger_name": trigger_name,
                "workspace_id": workspace.workspace_id,
                "workspace_path": workspace.root_path,
                "idle_seconds": idle_seconds,
                "idle_threshold_seconds": idle_threshold_seconds,
            }
        runtime = self._context_trigger_runtime()
        entry = context_trigger_entry(runtime, workspace.workspace_id, trigger_name, route_event)
        now_epoch = int(time.time())
        last_epoch = int(entry.get("last_run_epoch", 0) or 0)
        age_seconds = now_epoch - last_epoch if last_epoch else None
        if not force and min_interval_seconds > 0 and last_epoch and age_seconds is not None and age_seconds < min_interval_seconds:
            return {
                "status": "skipped",
                "reason": "min_interval_not_elapsed",
                "trigger_name": trigger_name,
                "workspace_id": workspace.workspace_id,
                "workspace_path": workspace.root_path,
                "route_event": route_event,
                "age_seconds": age_seconds,
                "min_interval_seconds": min_interval_seconds,
            }
        route_result = self.index_workspace_assets(workspace.root_path, trigger_event=route_event)
        self._record_context_trigger_run(
            runtime,
            workspace=workspace,
            trigger_name=trigger_name,
            route_event=route_event,
            route_result=route_result,
            idle_seconds=idle_seconds,
            min_interval_seconds=min_interval_seconds,
            forced=force,
        )
        return {
            "status": "ok",
            "trigger_name": trigger_name,
            "workspace_id": workspace.workspace_id,
            "workspace_path": workspace.root_path,
            "route_event": route_event,
            "route_result": route_result,
        }

    def _context_trigger_runtime(self) -> dict[str, Any]:
        return self.state.store.read_json(
            self.paths.runtime / "context_triggers.json",
            {"schema_version": CONTEXT_TRIGGER_SCHEMA_VERSION, "workspaces": {}},
        )

    def _record_context_trigger_run(
        self,
        runtime: dict[str, Any],
        workspace: Any,
        trigger_name: str,
        route_event: str,
        route_result: dict[str, Any],
        idle_seconds: int,
        min_interval_seconds: int,
        forced: bool,
    ) -> None:
        workspaces = dict(runtime.get("workspaces", {}))
        workspace_entry = dict(workspaces.get(workspace.workspace_id, {}))
        triggers = dict(workspace_entry.get("triggers", {}))
        key = context_trigger_key(trigger_name, route_event)
        triggers[key] = {
            "trigger_name": trigger_name,
            "route_event": route_event,
            "last_run_epoch": int(time.time()),
            "last_run_at": now_iso(),
            "idle_seconds": idle_seconds,
            "min_interval_seconds": min_interval_seconds,
            "forced": forced,
            "route_status": route_result.get("status", ""),
            "indexed_resources": route_result.get("indexed_resources", 0),
            "signals_detected": route_result.get("signals_detected", 0),
            "central_publish_status": route_result.get("central_publish", {}).get("status", ""),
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
        payload = {
            "schema_version": CONTEXT_TRIGGER_SCHEMA_VERSION,
            "updated_at": now_iso(),
            "workspaces": workspaces,
            "does_not_cache_raw_text": True,
        }
        self.state.store.write_json(self.paths.runtime / "context_triggers.json", payload)

    def discover_personal_assets(self, roots: list[str] | None = None) -> dict[str, Any]:
        identity = self.state.require_identity()
        policies = self.state.get_policies()
        try:
            PolicyGate(policies).require(
                ContextEvent(identity.user_id, "discover_personal_assets", "local_sidecar"),
                identity=identity,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc), "indexed_resources": 0}
        raw_roots = roots or policies.allowed_personal_asset_roots
        if not raw_roots:
            return {"status": "no_authorized_roots", "indexed_resources": 0}
        reader = LocalSourceReader(policies)
        resources = reader.discover_personal_assets([Path(item) for item in raw_roots], identity)
        self.state.upsert_resources(resources)
        for resource in resources:
            self.state.allow_owner_read_through(resource.resource_id)
        self.audit.record("discover_personal_assets", identity.user_id, "discover", "allow", "personal_assets_indexed", payload={"count": len(resources)})
        return {"status": "ok", "indexed_resources": len(resources), "resource_ids": [item.resource_id for item in resources]}

    def index_artifact(self, artifact_path: str, workspace_path: str = ".", title: str = "") -> dict[str, Any]:
        identity = self.state.require_identity()
        path = Path(artifact_path).expanduser().resolve()
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        if not path.exists():
            return {"status": "missing", "artifact_path": artifact_path}
        event = ContextEvent(identity.user_id, "index_artifact", "local_sidecar", workspace_path=str(Path(workspace_path).resolve()))
        try:
            PolicyGate(self.state.get_policies()).require(event, identity=identity, workspace=workspace)
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc)}
        reader = LocalSourceReader(self.state.get_policies())
        root = Path(workspace.root_path).resolve() if workspace else path.parent
        resource = reader.manifest_for_file(path, root, identity, workspace, space="workspace" if workspace else "personal", explicit_artifact=True)
        if title:
            resource.title = title
        self.state.upsert_resource(resource)
        self.state.allow_owner_read_through(resource.resource_id)
        self.audit.record("index_artifact", identity.user_id, "index_artifact", "allow", "artifact_manifest_created", resource.resource_id)
        return {"status": "ok", "resource_id": resource.resource_id, "does_not_cache_raw_text": True}

    def submit_context_resource(
        self,
        resource_id: str,
        visibility: str = "team",
        read_principals: list[str] | None = None,
        confirmed_by_user: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.require_identity()
        resource = self.state.find_resource(resource_id)
        if resource is None:
            return {"status": "not_found", "resource_id": resource_id}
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

    def _auto_publish_project_context_assets(self, resource_ids: list[str], identity: Identity) -> dict[str, Any]:
        unique_ids = [item for item in dict.fromkeys(str(resource_id) for resource_id in resource_ids if resource_id)]
        if not unique_ids:
            return {"status": "skipped", "reason": "no_publishable_project_context_assets", "published": [], "skipped": []}
        policies = self.state.get_policies()
        if not (policies.upload_enabled and policies.share_enabled and policies.team_broker_enabled and policies.owner_read_through_enabled):
            return {
                "status": "skipped",
                "reason": "local_policy_disallows_auto_publish",
                "published": [],
                "skipped": [{"resource_id": resource_id, "reason": "policy_disabled"} for resource_id in unique_ids],
            }
        broker_health = self.team.health()
        if broker_health.get("status") != "ok":
            return {
                "status": "skipped",
                "reason": "central_broker_unavailable",
                "central_status": broker_health,
                "published": [],
                "skipped": [
                    {
                        "resource_id": resource_id,
                        "status": broker_health.get("status", "broker_unavailable"),
                        "reason": broker_health.get("reason", "central_broker_unavailable"),
                    }
                    for resource_id in unique_ids
                ],
                "fast_failed": True,
            }
        self.team.register_owner_endpoint(
            identity.local_device_id,
            identity.user_id,
            self.paths.root,
            status="online",
            url=self.owner_endpoint_url,
            token=self.owner_endpoint_token,
        )
        published: list[dict[str, Any]] = []
        skipped: list[dict[str, Any]] = []
        for resource_id in unique_ids:
            resource = self.state.find_resource(resource_id)
            if resource is None:
                skipped.append({"resource_id": resource_id, "reason": "local_manifest_missing"})
                continue
            if resource.source.metadata.get("project_context_role") == "uncertain_project_context":
                skipped.append({"resource_id": resource_id, "reason": "uncertain_project_context"})
                continue
            if (
                resource.source.metadata.get("route1_auto_published_hash") == resource.source.last_known_hash
                and resource.source.metadata.get("route1_auto_publish_status") == "ok"
            ):
                skipped.append({"resource_id": resource_id, "reason": "already_auto_published_for_hash"})
                continue
            result = self._publish_manifest_only_resource(
                resource,
                identity,
                visibility="team",
                read_principals=None,
                publish_reason="route1_project_context_asset_auto_publish",
                register_owner_endpoint=False,
            )
            if result.get("status") == "ok":
                published.append({"resource_id": resource_id, "status": "ok"})
            else:
                skipped.append({"resource_id": resource_id, "status": result.get("status", ""), "reason": result.get("reason", "")})
        status = "ok" if published and not skipped else ("partial" if published else "skipped")
        return {"status": status, "published": published, "skipped": skipped}

    def _publish_manifest_only_resource(
        self,
        resource: ResourceManifest,
        identity: Identity,
        visibility: str = "team",
        read_principals: list[str] | None = None,
        publish_reason: str = "",
        register_owner_endpoint: bool = True,
    ) -> dict[str, Any]:
        resource.status = "shared"
        resource.access.publish_state = "shared"
        resource.source.metadata["last_publish_reason"] = publish_reason
        self.state.upsert_resource(resource)
        published = deepcopy(resource)
        published.visibility = visibility
        published.space = "team" if visibility == "team" else "project"  # type: ignore[assignment]
        published.status = "shared"
        published.access.publish_state = "shared"
        published.access.discover = read_principals[:] if read_principals else [f"team:{identity.team_id}"]
        published.access.read = read_principals[:] if read_principals else [f"team:{identity.team_id}"]
        published.content_strategy = ContentStrategy(
            mode="owner_read_through",
            snapshot_policy="summary_only",
            max_bytes=resource.content_strategy.max_bytes,
            allowed_load_modes=["summary", "full_text"],
        )
        published.source.owner_endpoint_id = identity.local_device_id
        published.source.metadata["publish_reason"] = publish_reason
        published.source.metadata["manifest_only_publish"] = True
        published.source.metadata["does_not_upload_raw_text"] = True
        published.updated_at = now_iso()
        self.state.allow_owner_read_through(resource.resource_id)
        if register_owner_endpoint:
            self.team.register_owner_endpoint(
                identity.local_device_id,
                identity.user_id,
                self.paths.root,
                status="online",
                url=self.owner_endpoint_url,
                token=self.owner_endpoint_token,
            )
        result = self.team.publish_resource(published, identity)
        if publish_reason == "route1_project_context_asset_auto_publish":
            resource.source.metadata["route1_auto_publish_status"] = str(result.get("status", ""))
            if result.get("status") == "ok":
                resource.source.metadata["route1_auto_published_hash"] = resource.source.last_known_hash
                resource.source.metadata["route1_auto_published_at"] = now_iso()
                resource.source.metadata.pop("route1_auto_publish_error", None)
            else:
                resource.source.metadata.pop("route1_auto_published_hash", None)
                resource.source.metadata["route1_auto_publish_error"] = str(result.get("reason", ""))
            self.state.upsert_resource(resource)
        return result

    def revoke_context_resource(self, resource_id: str) -> dict[str, Any]:
        identity = self.state.require_identity()
        local = self.state.find_resource(resource_id)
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
            return self.ensure_workspace_ready(workspace_path)
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(identity.user_id, "recommend", "local_sidecar", workspace_path=workspace_path, payload={"query": query, "scope": scope}),
                identity=identity,
                workspace=workspace,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc), "resources": []}
        local = self.state.list_resources()
        local_candidates = self.recommender.recommend(local, identity, workspace, query=query, scope=scope, limit=limit)
        central_result, cache_status = self._central_search_resources(identity, workspace, query=query, scope=scope, limit=max(limit * 2, limit))
        candidates = merge_candidate_payloads(local_candidates, central_result.get("resources", []), limit)
        self.audit.record("recommend", identity.user_id, "recommend", "allow", "returned_candidates", payload={"count": len(candidates), "query": query})
        return {
            "status": "ok",
            "resources": candidates,
            "resource_source": "central_search_index",
            "search_engine": central_result.get("search_engine", "central_index"),
            "query_plan": central_result.get("query_plan", {}),
            "does_not_return_raw_text": True,
            "central_search_cache": cache_status,
            "central_search": {
                "status": central_result.get("status", ""),
                "candidate_pool_size": central_result.get("candidate_pool_size", 0),
                "rerank": central_result.get("rerank", {}),
                "catalog_version": central_result.get("catalog_version", ""),
                "permission_version": central_result.get("permission_version", ""),
            },
            "requires_user_confirmation": False,
            "next_step_hint": "按任务需要选择候选资源并调用 get_context_pack；不需要走人工审核。",
        }

    def list_context_resources(self, **kwargs: Any) -> dict[str, Any]:
        return self.recommend_context_resources(**kwargs)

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
        ready = self.ensure_workspace_ready(workspace_path, user_id_hint=user_id_hint)
        if ready.get("status") != "ready":
            return ready
        if wants_public_project_view(query):
            return self.create_public_project_view(workspace_path=workspace_path, confirmed_by_user=True)
        if wants_context_refresh(query):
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
            created_by=identity.user_id,
        )
        result = self.team.upsert_project(project, identity)
        if result.get("status") == "ok":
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
        return self.team.set_project_maintainers(
            project_id,
            maintainer_user_ids,
            identity,
            display_name=display_name,
            create_if_missing=create_if_missing,
        )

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

    def reset_local_state(self) -> dict[str, Any]:
        root = self.paths.root
        if root.exists():
            shutil.rmtree(root)
        self.state = LocalState(root, self.paths.team_root)
        return {"status": "ok", "ctx_home": str(root)}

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
        if load_mode == "summary":
            return ReadResult(
                "readable_now",
                resource.resource_id,
                content=resource.content_index.summary,
                content_hash=resource.source.last_known_hash,
                loaded_mode="summary",
                source_boundary="manifest_summary",
            )
        if resource.content_strategy.mode == "owner_read_through" and resource.owner_user_id != identity.user_id:
            if not hasattr(self.team, "read_through"):
                return ReadResult("owner_offline", resource.resource_id, reason="central_broker_unavailable", loaded_mode=load_mode)
            return self.team.read_through(resource.resource_id, identity, load_mode=load_mode, workspace=workspace, nonce=make_id("nonce"))
        if resource.content_strategy.mode == "owner_read_through" and resource.owner_user_id == identity.user_id:
            local_resource = self.state.find_resource(resource.resource_id) or resource
            return LocalSourceReader(self.state.get_policies()).read_source_resource(local_resource, workspace, load_mode=load_mode)
        if resource.content_strategy.mode == "reference_only":
            return ReadResult("summary_only", resource.resource_id, content=resource.content_index.summary, loaded_mode="summary", reason="reference_only")
        return LocalSourceReader(self.state.get_policies()).read_source_resource(resource, workspace, load_mode=load_mode)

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
        if resource.content_strategy.mode == "owner_read_through" and resource.owner_user_id != identity.user_id:
            if not hasattr(self.team, "read_through_slice"):
                return {
                    "status": "owner_offline",
                    "resource_id": resource.resource_id,
                    "operation": operation,
                    "reason": "central_broker_unavailable",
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
            )
        if resource.content_strategy.mode == "owner_read_through" and resource.owner_user_id == identity.user_id:
            local_resource = self.state.find_resource(resource.resource_id) or resource
            return LocalSourceReader(self.state.get_policies()).read_source_resource_slice(
                local_resource,
                workspace,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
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
        return LocalSourceReader(self.state.get_policies()).read_source_resource_slice(
            resource,
            workspace,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        )

    def _upsert_resource_read_fingerprint(
        self,
        resource: ResourceManifest,
        identity: Identity,
        result: dict[str, Any],
        operation: str,
    ) -> dict[str, Any]:
        path = self.paths.cache / "hashes" / "source_fingerprints.json"
        data = self.state.store.read_json(path, {"items": {}})
        items = dict(data.get("items", {}))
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
        items[source_key] = payload
        self.state.store.write_json(path, {"updated_at": now_iso(), "items": items})
        return {
            "status": "updated",
            "cache_key": source_key,
            "does_not_cache_raw_text": True,
            "does_not_cache_query": True,
        }

    def _local_file_reference_for(self, resource: ResourceManifest, identity: Identity, workspace) -> dict[str, Any] | None:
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
        "upload_enabled": False,
        "share_enabled": False,
        "workspace_index_enabled": True,
        "personal_asset_discovery_enabled": True,
        "artifact_index_enabled": True,
        "owner_read_through_enabled": False,
        "team_broker_enabled": False,
        "snapshot_fallback_enabled": False,
    },
    "strict_private": {
        "route_enabled": True,
        "upload_enabled": False,
        "share_enabled": False,
        "workspace_index_enabled": True,
        "personal_asset_discovery_enabled": False,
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
            "when_false": "recommend_context_resources 会被 PolicyGate 拒绝，原因是 route_disabled。",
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
        "personal_asset_discovery_enabled": {
            "value": policies.personal_asset_discovery_enabled,
            "controls": "是否允许扫描用户显式配置的 allowed_personal_asset_roots。",
        },
        "artifact_index_enabled": {
            "value": policies.artifact_index_enabled,
            "controls": "是否允许用户把单个方案 / artifact 登记成本机资源。",
        },
        "snapshot_fallback_enabled": {
            "value": policies.snapshot_fallback_enabled,
            "controls": "是否允许使用授权摘要快照作为 owner 离线时的降级材料。",
        },
        "distill_enabled": {
            "value": policies.distill_enabled,
            "controls": "预留的本机蒸馏能力开关；当前默认关闭。",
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
        "index_project_context": True,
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
        return [path.relative_to(root).as_posix() for path in discover_context_files(root, policies, limit=limit)]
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
        "id": resource.resource_id,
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
    if "个人资产" in normalized and any(marker in normalized for marker in ["关闭", "禁用", "不要"]):
        return {"personal_asset_discovery_enabled": False}
    if "个人资产" in normalized and any(marker in normalized for marker in ["打开", "开启", "允许"]):
        return {"personal_asset_discovery_enabled": True}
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
    ]
    return any(phrase in normalized for phrase in phrases)


def normalize_context_trigger(value: str) -> str:
    normalized = (value or "explicit_refresh").strip().lower().replace("-", "_")
    aliases = {
        "refresh": "explicit_refresh",
        "explicit": "explicit_refresh",
        "manual": "explicit_refresh",
        "manual_refresh": "explicit_refresh",
        "startup": "service_reconcile",
        "service_start": "service_reconcile",
        "service_started": "service_reconcile",
        "resume": "service_reconcile",
        "reconcile": "service_reconcile",
        "idle": "idle_tick",
        "idle_refresh": "idle_tick",
    }
    return aliases.get(normalized, normalized)


def parse_optional_nonnegative_int(value: Any) -> int | None:
    if value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed >= 0 else None


def context_trigger_key(trigger_name: str, route_event: str) -> str:
    return f"{normalize_context_trigger(trigger_name)}:{route_event}"


def context_trigger_entry(runtime: dict[str, Any], workspace_id: str, trigger_name: str, route_event: str) -> dict[str, Any]:
    workspace_entry = dict(runtime.get("workspaces", {}).get(workspace_id, {}))
    triggers = dict(workspace_entry.get("triggers", {}))
    return dict(triggers.get(context_trigger_key(trigger_name, route_event), {}))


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
        "id": resource.resource_id,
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
