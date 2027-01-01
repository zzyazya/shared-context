from __future__ import annotations

import json
import os
import math
import time
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from copy import deepcopy
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError

from ..agent_identity import canonical_agent_name
from ..contracts.audit import AuditLog
from ..contracts.auth import AuthManager
from ..contracts.broker_runtime import (
    BROKER_BUILD_CONTRACT,
    BROKER_LLM_DOCTOR_CONTRACT,
    BROKER_SERVICE_CONTRACT,
    broker_contract_mismatches,
)
from ..contracts.config import (
    broker_token,
    broker_url,
    llm_budget_config,
    load_runtime_config,
    owner_endpoint_token,
    owner_endpoint_url,
    public_config,
)
from ..contracts.http_client import (
    RequestBudget,
    RequestBudgetExceeded,
    current_request_budget,
    request_budget_scope,
)
from ..contracts.design_member import validate_design_member_response
from ..contracts.design_member import safe_design_member_binding_display
from ..contracts.design_subject_resolution import (
    DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA,
    design_subject_unavailable_response,
    normalize_design_governed_aliases,
    validate_design_subject_resolution_request,
    validate_design_subject_resolution_response,
)
from ..contracts.generated_read import (
    validate_canonical_generated_exact_read_response,
)
from ..contracts.identity import (
    IdentityError,
    RESERVED_USER_IDS,
    USER_ID_BODY,
    USER_ID_FORMAT,
    USER_ID_PATTERN,
    normalize_user_id,
    validate_user_id,
)
from ..contracts.work_intent import (
    normalize_cli_permission_mode,
    normalize_recipients,
    work_handoff_display_name,
    work_intent_id,
)
from ..contracts.change_bundle import (
    is_change_bundle_media,
    normalize_change_bundle_mode,
)
from ..contracts.work_media import MEDIA_MAX_BYTES, MEDIA_TOTAL_BYTES, MEDIA_TYPES, receive_media, validate_media_id
from ..contracts.query import (
    bounded_search_query_terms,
    validate_search_query,
)
from ..contracts.playbooks import PLAYBOOK_ROUTE_SCOPE
from ..contracts.models import (
    ContentStrategy,
    ContextEvent,
    Identity,
    LocalPolicies,
    ProjectMaintainer,
    ProjectRecord,
    ReadResult,
    ResourceManifest,
    WorkspaceRecord,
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
from ..contracts.selectors import (
    exact_resource_selector,
    exact_selector_matches_manifest,
    validate_exact_resource_selector,
)
from ..contracts.serde import manifest_from_dict
from .pack import build_context_pack
from ..contracts.policy import PolicyError, PolicyGate, is_blocked
from ..contracts.risk import blocks_full_read_for_risks, blocks_snapshot_for_risks, central_risk_flags, requires_confirmation_for_risks, risk_reason
from .recommendation import RecommendationEngine
from .search_cache import CentralSearchResultCache
from .source_reader import (
    MAX_PROGRESSIVE_SOURCE_BYTES,
    SourceTextSnapshot,
    discover_context_inventory,
    progressive_line_page,
)
from .state import LocalState, find_vcs_root, infer_workspace_id, repo_fingerprint_for_path, repo_fingerprints_for_path
from .central_client import (
    DisabledTeamClient,
    HttpTeamBrokerClient,
    http_error_details,
    http_error_reason,
)
from .artifact_inbox import ArtifactInbox
from .conversation_inbox import ConversationInbox
from .default_routes import build_default_route_registry
from .event_definitions import EventDefinitionError, event_default_interval, prepare_event_payload
from .event_admission import DurableEventAdmissionLedger
from .event_outbox import (
    DurableContextEventOutbox,
    context_event_from_row,
)
from .event_authority import ProducerExecutionAuthority
from .events import ContextEventDispatcher, summarize_route_results
from .hook_adapter import infer_workspace_path, normalize_agent_hook
from .plugin_llm import plugin_llm_doctor
from .route_registry import RouteRuntimeServices
from .artifact_registry import (
    ArtifactStableReadError,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY,
    LocalArtifactRegistry,
    stable_full_file_snapshot,
)
from .conversation_runtime import (
    ConversationGovernanceRuntime,
    DESIGN_OWNER_DIALOGUE_PROFILE,
)
from .generated_assets import GeneratedProposalOutbox, LocalGeneratedAssetRepository
from .design_thinking.artifacts import DesignArtifactInboxObserver
from .governance_sync import GovernanceSyncService
from .work_intent import WorkIntentService
from .lease_heartbeat import LeaseLostError, lease_heartbeat
from .llm_budget import (
    LLMDeadlineExceeded,
    LocalLLMBudgetLedger,
    active_llm_deadline_monotonic,
    assert_llm_time_remaining,
    endpoint_llm_concurrency,
    event_llm_time_budget_seconds,
    llm_budget_scope,
    llm_route_scope,
    pop_active_llm_deferral,
)
from .window_activity import WindowActivityTracker
from .assist_runtime.adapters.persistence import SQLiteAssistTaskStore
from .assist_runtime.adapters import (
    AuthorizedEvidenceWorkFactExtractor,
    ComposerAdapterError,
    ComposerSourceAuthorityError,
    SidecarAuthorizedSourceHandleIssuer,
    SQLiteComposerSourceAuthority,
    WorkCatalogSourceCollector,
    WorkCatalogSourceCollectorError,
    build_sidecar_work_catalog_composer,
    composer_source_authority_database_path,
    source_collection_failure,
)
from .assist_runtime.application.assist_orchestrator import (
    AssistOrchestrator,
)
from .assist_runtime.application.consumption_kernel import ConsumptionKernel
from .assist_runtime.application.interaction_guidance import (
    checkpoint_terminal_result,
)
from .assist_runtime.domain.mode_instance import (
    normalize_professional_lens_focus_identity,
    professional_lens_focus_identity_is_valid,
)
from .assist_runtime.ports.consumption import (
    CallableDesignSubjectResolutionPort,
    CallableExactReadPort,
    CallableHandbookConsumptionPort,
    CallableProgressQueryPort,
    CallableRecallPort,
    UsagePorts,
)
from .assist_runtime.composer import (
    COMPOSITION_RESULT_SCHEMA,
    project_composition_result,
    ComposerContractError,
    CompositionSessionStore,
    CompositionStoreConflict,
)
from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
    GovernanceConflictError,
    GovernedScopeDirectory,
    owner_team_handbook_scope_ref,
)
from ..contracts.utils import (
    make_id,
    now_iso,
    sha256_file,
    sha256_text,
    stable_id,
    to_plain,
    utf8_safe_json_value,
)
from ..version import __version__

CONTEXT_TRIGGER_SCHEMA_VERSION = "context_triggers.v1"
CONTEXT_EVENT_SCHEMA_VERSION = "context_events.v1"
ROUTE1_ARTIFACT_CONVERGENCE_TIMEOUT_SECONDS = 3.0
ROUTE1_ARTIFACT_CONVERGENCE_POLL_SECONDS = 0.1
ROUTE1_ARTIFACT_CONVERGENCE_MAX_TARGETS = 512
ROUTE1_ARTIFACT_COMMAND_ID_MAX_LENGTH = 160
# A background pass has three independent stages.  Durable Route retries get
# bounded slices first; generic long-silence event production and the final
# service_reconcile event keep explicit reservations so Route work can never
# consume the entire discovery opportunity.
DURABLE_ROUTE_TIME_SLICE_SECONDS = 30.0
BACKGROUND_DISCOVERY_RESERVE_MAX_SECONDS = 60.0
BACKGROUND_RECONCILE_RESERVE_FRACTION = 0.5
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


def route_durable_time_slice_seconds(route: Any) -> float:
    value = getattr(route, "durable_time_slice_seconds", None)
    if value is None:
        return DURABLE_ROUTE_TIME_SLICE_SECONDS
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return DURABLE_ROUTE_TIME_SLICE_SECONDS
    return max(5.0, min(seconds, 300.0))


def route_durable_minimum_start_seconds(route: Any) -> float:
    """Return the full-call runway a Route requires before it may start."""

    value = getattr(route, "durable_minimum_start_seconds", 0.0)
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return 0.0
    return max(
        0.0,
        min(seconds, route_durable_time_slice_seconds(route)),
    )


def route_result_has_deferred_work(value: Any) -> bool:
    """Inspect structured deferred payloads without treating empty maps as work."""

    if isinstance(value, Mapping):
        return any(
            route_result_has_deferred_work(item)
            for item in value.values()
        )
    if isinstance(value, (list, tuple, set, frozenset)):
        return any(
            route_result_has_deferred_work(item)
            for item in value
        )
    return bool(value)


def _assist_catalog_composer_failure(
    status: str,
    error: Exception,
) -> dict[str, Any]:
    raw = str(error or "").strip()
    if (
        raw
        and len(raw) <= 192
        and all(
            character.islower()
            or character.isdigit()
            or character in "_:.-,"
            for character in raw
        )
    ):
        reason = raw
    else:
        reason = "assist_catalog_composer_" + status
        if raw:
            reason += ":" + sha256_text(raw).removeprefix("sha256:")[:16]
    return project_composition_result(
        status=status,
        session_id="",
        revision=0,
        proposal=None,
        decisions=(),
        validation_summary={
            "valid": False,
            "status": "not_run",
            "reason": reason,
        },
        application_business_args=None,
        reason=reason,
        retryable=status == "unavailable",
    )


class LocalSidecar:
    def __init__(self, home: Path | None = None, team_home: Path | None = None):
        self.state = LocalState(home, team_home)
        self.paths = self.state.paths
        self.audit = AuditLog(self.paths)
        from .value_ledger import LocalValueLedger
        self.value_ledger = LocalValueLedger(self.paths)
        self.runtime_config = load_runtime_config(self.paths)
        central_url = broker_url(self.runtime_config)
        central_token = broker_token(self.runtime_config)
        self.team = HttpTeamBrokerClient(central_url, central_token) if central_url else DisabledTeamClient()
        self.owner_endpoint_url = owner_endpoint_url(self.runtime_config, central_url)
        self.owner_endpoint_token = owner_endpoint_token(self.runtime_config)
        self._member_profile_synced: tuple[str, str] | None = None
        if central_url and not self.owner_endpoint_token:
            from ..service_manager import configure_service_token

            self.owner_endpoint_token = configure_service_token(self.paths, "sidecar")
        self.refresh_identity_binding()
        self._fast_sync_registered = False
        self.recommender = RecommendationEngine()
        self.conversation_inbox = ConversationInbox(self.state)
        self.artifact_inbox = ArtifactInbox(self.state)
        self.window_activity = WindowActivityTracker(self.state)
        self.llm_budget = LocalLLMBudgetLedger(
            self.paths.root,
            configuration_provider=lambda: llm_budget_config(
                load_runtime_config(self.paths)
            ),
        )
        self.event_admission = DurableEventAdmissionLedger(self.paths.root)
        self.event_outbox = DurableContextEventOutbox(self.paths.root)
        self.local_artifact_registry = LocalArtifactRegistry(self.paths.root)
        self.local_generated_assets = LocalGeneratedAssetRepository(
            self.paths,
            store=self.state.store,
        )
        self.generated_outboxes = {
            "design_thinking": GeneratedProposalOutbox(
                self.paths,
                "design_thinking",
                store=self.state.store,
                repository=self.local_generated_assets,
            )
        }
        self.scope_directory = GovernedScopeDirectory(
            self.paths,
            storage_plane="local_replica",
        )
        self.work_intents = WorkIntentService(self.paths)
        design_artifacts = DesignArtifactInboxObserver(
            self.state,
            self.artifact_inbox,
        )
        self.conversation_runtime = ConversationGovernanceRuntime(
            self.state,
            projection_profiles={
                "design_thinking": DESIGN_OWNER_DIALOGUE_PROFILE,
            },
            artifact_observers={
                "design_thinking": design_artifacts.observe_document_changes,
            },
        )
        self.governance_sync = GovernanceSyncService(
            central=self.team,
            generated_outboxes=self.generated_outboxes,
            artifact_registry=self.local_artifact_registry,
            scope_directory=self.scope_directory,
            policy_provider=self.state.get_policies,
        )
        route_services = RouteRuntimeServices(
            conversation_runtime=self.conversation_runtime,
            generated_repository=self.local_generated_assets,
            generated_outboxes=self.generated_outboxes,
            artifact_registry=self.local_artifact_registry,
            artifact_inbox=self.artifact_inbox,
            scope_directory=self.scope_directory,
            central_client=self.team,
            project_resolver=self._resolve_project_id_for_workspace,
        )
        self.route_registry = build_default_route_registry(self.state, route_services)
        self.playbooks_route = next(
            route
            for route in self.route_registry.all_routes()
            if route.route_scope == PLAYBOOK_ROUTE_SCOPE
        )
        self.event_dispatcher = ContextEventDispatcher(
            self.route_registry,
            producer_authority_verifier=(
                self.window_activity.assert_event_execution_authority
            ),
            llm_budget=self.llm_budget,
        )
        self.assist_task_store = SQLiteAssistTaskStore(self.paths)
        self.assist_usage_ports = UsagePorts(
            recall=CallableRecallPort(
                self.recommend_context_resources_for_assist
            ),
            design_subjects=CallableDesignSubjectResolutionPort(
                self.resolve_design_subjects_for_assist
            ),
            exact_read=CallableExactReadPort(self.read_context_resource),
            handbook=CallableHandbookConsumptionPort(
                self.consume_shared_user_handbook,
                self.read_user_handbook_card,
            ),
            progress=CallableProgressQueryPort(
                self.query_public_project_work_delta,
                self.read_public_project_work_item,
            ),
        )
        self.assist_orchestrator = AssistOrchestrator(
            self.assist_task_store,
            ConsumptionKernel(
                self.assist_usage_ports,
                explanation_soft_timeout_seconds=6.0,
                explanation_hard_timeout_seconds=10.0,
            ),
        )
        self.assist_catalog_source_authority = SQLiteComposerSourceAuthority(
            composer_source_authority_database_path(self)
        )
        self.assist_catalog_source_issuer = SidecarAuthorizedSourceHandleIssuer(
            self,
            source_authority=self.assist_catalog_source_authority,
        )
        self.assist_catalog_source_collector = WorkCatalogSourceCollector(
            self,
            source_authority=self.assist_catalog_source_authority,
            artifact_issuer=self.assist_catalog_source_issuer,
        )
        self._assist_catalog_composer_database_path = (
            self.paths.runtime
            / "assist-runtime"
            / "catalog-composer.sqlite3"
        )
        self.assist_catalog_composition_store = CompositionSessionStore(
            self._assist_catalog_composer_database_path
        )
        self._assist_catalog_composer = None

    def refresh_identity_binding(self) -> None:
        if not isinstance(self.team, HttpTeamBrokerClient):
            return
        identity = self.state.get_identity()
        if identity is not None:
            self.team.bind_endpoint_principal(
                identity.local_device_id,
                self.owner_endpoint_token,
                identity.user_id,
                identity.team_id,
            )

    def assist_checkpoint(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        # MCP may omit ids, but it may never author workspace/project
        # authority. Resolve every syntactically valid checkpoint against the
        # enabled WorkspaceRecord and current authorized Project scope. The
        # Orchestrator still checks an existing Hook Ticket against its
        # Aggregate. No id is derived from a path or path hash.
        task_id = payload.get("task_id")
        workspace_ref = payload.get("workspace_ref")
        if isinstance(task_id, str) and isinstance(workspace_ref, Mapping):
            workspace_path = workspace_ref.get("workspace_path")
            supplied_workspace_id = workspace_ref.get("workspace_id")
            supplied_project_id = workspace_ref.get("project_id")
            if all(
                isinstance(item, str)
                for item in (
                    workspace_path,
                    supplied_workspace_id,
                    supplied_project_id,
                )
            ):
                try:
                    workspace = self.state.find_enabled_hook_workspace(
                        workspace_path
                    )
                except (OSError, ValueError):
                    workspace = None
                if workspace is None:
                    return checkpoint_terminal_result(
                        "invalid_request", "assist_workspace_not_enabled"
                    )
                if (
                    supplied_workspace_id
                    and supplied_workspace_id != workspace.workspace_id
                ):
                    return checkpoint_terminal_result(
                        "invalid_request", "assist_workspace_id_mismatch"
                    )

                canonical_project_id = ""
                identity = self.state.get_identity()
                if identity is not None:
                    try:
                        project_scope = (
                            self.scope_directory.resolve_workspace_project_scope(
                                AuthenticatedPrincipal.from_identity(identity),
                                workspace.workspace_id,
                            )
                        )
                    except (
                        GovernanceAuthorizationError,
                        GovernanceConflictError,
                    ):
                        project_scope = None
                    if project_scope is not None:
                        canonical_project_id = str(project_scope.subject_id)
                if supplied_project_id and (
                    not canonical_project_id
                    or supplied_project_id != canonical_project_id
                ):
                    return checkpoint_terminal_result(
                        "invalid_request", "assist_project_id_mismatch"
                    )

                canonical_workspace_ref = dict(workspace_ref)
                canonical_workspace_ref["workspace_id"] = workspace.workspace_id
                canonical_workspace_ref["project_id"] = canonical_project_id
                if not task_id:
                    canonical_workspace_ref["workspace_path"] = workspace.root_path
                canonical_payload = dict(payload)
                canonical_payload["workspace_ref"] = canonical_workspace_ref
                payload = canonical_payload
        return self.assist_orchestrator.checkpoint(payload)

    def assist_control_task_attention(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        return self.assist_orchestrator.control_attention(payload)

    def assist_collect_work_catalog_sources(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Issue sealed Composer inputs without accepting source locators."""

        try:
            return self.assist_catalog_source_collector.collect(payload)
        except ComposerSourceAuthorityError as exc:
            status = (
                "stale"
                if "request_replay_stale_new_request_required" in str(exc)
                else "request_rejected"
            )
            return source_collection_failure(status, exc)
        except (
            WorkCatalogSourceCollectorError,
            ComposerAdapterError,
            ValueError,
        ) as exc:
            return source_collection_failure("request_rejected", exc)
        except Exception as exc:
            return source_collection_failure("unavailable", exc)

    def assist_compose_work_catalog(
        self,
        payload: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Compose a local Catalog proposal without any commit capability."""

        try:
            runtime = self._assist_catalog_composer_runtime()
            return runtime.compose(payload)
        except CompositionStoreConflict as exc:
            return _assist_catalog_composer_failure("conflict", exc)
        except (ComposerContractError, ValueError) as exc:
            return _assist_catalog_composer_failure(
                "invalid_request", exc
            )
        except ComposerAdapterError as exc:
            return _assist_catalog_composer_failure(
                "request_rejected", exc
            )
        except Exception as exc:
            return _assist_catalog_composer_failure("unavailable", exc)

    def _assist_catalog_composer_runtime(self) -> Any:
        current = self._assist_catalog_composer
        if current is not None:
            return current

        runtime = build_sidecar_work_catalog_composer(
            sidecar=self,
            session_store=self.assist_catalog_composition_store,
            work_fact_extractor=AuthorizedEvidenceWorkFactExtractor(),
            compile_catalog_business_request=(
                _compile_progress_catalog_business_request
            ),
            source_authority=self.assist_catalog_source_authority,
        )
        self._assist_catalog_composer = runtime
        return runtime

    def assist_runtime_maintenance(self, *, limit: int = 64) -> dict[str, Any]:
        """Run one bounded retention and crash-recovery pass for Assist."""

        if (
            isinstance(limit, bool)
            or not isinstance(limit, int)
            or not 1 <= limit <= 128
        ):
            raise ValueError("assist_runtime_maintenance_limit_invalid")
        return {
            "schema": "assist_runtime_maintenance.v1",
            "status": "ok",
            "task_aggregates": self.assist_orchestrator.maintain(limit=limit),
            "source_authority": self.assist_catalog_source_authority.prune_expired(
                limit=limit
            ),
            "artifact_seals": (
                self.local_artifact_registry
                .prune_composer_artifact_handle_seals(limit=limit)
            ),
            "composition_store": self.assist_catalog_composition_store.prune(
                max_rows=limit
            ),
            "hook_activity_receipts": (
                self.window_activity.prune_hook_activity_receipts(limit=limit)
            ),
        }

    def assist_hook_turn_start(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.assist_orchestrator.hook_turn_start(payload)

    def assist_hook_observable_event(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.assist_orchestrator.hook_observable_event(payload)

    def assist_hook_stop(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        return self.assist_orchestrator.hook_stop(payload)

    def assist_hook_status(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        if not payload:
            return {
                "status": "ok",
                "task_store": self.assist_task_store.health(),
                "contains_chat_or_content": False,
            }
        return self.assist_orchestrator.hook_status(payload)

    def _maintain_local_user_handbook(
        self,
        owner_user_id: str,
    ) -> dict[str, Any]:
        del owner_user_id
        return {"status": "ok", "mode": "v4_md_playbooks"}

    # ------------------------------------------------------------------
    # v4 MD-First Playbooks & Admin Plane helpers
    # ------------------------------------------------------------------
    def _resolve_project_id_for_workspace(self, workspace: WorkspaceRecord) -> str:
        identity = self.state.get_identity()
        if identity is not None:
            try:
                principal = AuthenticatedPrincipal.from_identity(identity)
                auth = self.scope_directory.collect_authorized_governed_scopes(
                    principal, "read"
                )
                for s in auth.get("items", []) if isinstance(auth, Mapping) else ():
                    if isinstance(s, Mapping) and s.get("scope_type") == "project":
                        subj = str(s.get("subject_id") or "")
                        if subj and workspace.workspace_id == subj:
                            return subj
            except Exception:
                pass
            if isinstance(self.team, HttpTeamBrokerClient):
                try:
                    projects = self.team.list_projects()
                    for p in projects:
                        if (
                            workspace.workspace_id == p.project_id
                            or workspace.workspace_id in set(p.workspace_ids or ())
                            or workspace.workspace_id in set(p.aliases or ())
                        ):
                            return str(p.project_id)
                except Exception:
                    pass
        return str(workspace.workspace_id or "")

    def search_playbooks(
        self,
        *,
        workspace_path: str = ".",
        query: str = "",
        member_id: str = "",
        kind: str = "",
        include_draft: bool = True,
        limit: int = 6,
        include_body: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "results": [], "count": 0}
        self.refresh_identity_binding()
        project_id = ""
        ws = self.state.find_workspace(workspace_path=Path(workspace_path))
        if ws is not None:
            project_id = self._resolve_project_id_for_workspace(ws)
        try:
            return self.team.search_playbooks(
                query=query,
                project_id=project_id,
                owner_user_id=member_id,
                kind=kind,
                include_draft=include_draft,
                limit=limit,
                include_body=include_body,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "results": [],
                "count": 0,
            }

    def list_playbooks(
        self,
        *,
        workspace_path: str = ".",
        project_id: str = "",
        owner_only: bool = False,
        kind: str = "",
        include_archived: bool = False,
        include_body: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "playbooks": [], "count": 0}
        self.refresh_identity_binding()
        pid = project_id
        if not pid and workspace_path:
            ws = self.state.find_workspace(workspace_path=Path(workspace_path))
            if ws is not None:
                pid = self._resolve_project_id_for_workspace(ws)
        try:
            return self.team.list_playbooks(
                project_id=pid,
                owner_user_id=(identity.user_id if owner_only else ""),
                kind=kind,
                include_archived=include_archived,
                include_body=include_body,
            )
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "playbooks": [],
                "count": 0,
            }

    def read_playbook(
        self,
        playbook_id: str,
        *,
        workspace_path: str = "",
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        self.refresh_identity_binding()
        try:
            res = self.team.read_playbook(playbook_id)
        except Exception as exc:
            return {"status": "error", "reason": f"{type(exc).__name__}:{exc}"}
        if isinstance(res, dict) and isinstance(res.get("playbook"), dict):
            ws_root: Path | None = None
            if str(workspace_path or "").strip() and str(workspace_path).strip() != ".":
                candidate = Path(workspace_path).expanduser()
                if candidate.is_dir():
                    ws_root = candidate.resolve()
            if ws_root is None:
                ws = self.state.find_workspace(
                    workspace_path=Path(workspace_path) if str(workspace_path or "").strip() else None
                )
                if ws is not None and ws.root_path:
                    ws_root = Path(ws.root_path).resolve()
            if ws_root is None:
                pb_proj = str(res["playbook"].get("project_id") or "").strip()
                if pb_proj:
                    for w in self.state.list_workspaces():
                        if w.root_path and (
                            w.workspace_id == pb_proj
                            or self._resolve_project_id_for_workspace(w) == pb_proj
                        ):
                            ws_root = Path(w.root_path).resolve()
                            break
            from .playbooks.engine import check_playbook_local_availability

            res = {
                **res,
                "local_availability": check_playbook_local_availability(
                    res["playbook"],
                    workspace_root=ws_root,
                ),
            }
        return res

    def manage_playbook(
        self,
        action: str,
        *,
        workspace_path: str = ".",
        playbook_id: str = "",
        title: str = "",
        summary: str = "",
        body: str = "",
        kind: str = "workflow",
        visibility: str = "project",
        triggers: list[str] | None = None,
        tools_used: list[str] | None = None,
        skills_used: list[str] | None = None,
        touched_patterns: list[str] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "shared_context_identity_required"}
        self.refresh_identity_binding()
        op = str(action or "").strip().casefold()
        if op in {"list", "status"}:
            return self.list_playbooks(
                workspace_path=workspace_path,
                owner_only=True,
                include_archived=True,
                include_body=(op == "status"),
            )
        if op in {"create", "teach", "draft"}:
            ws = self.state.find_workspace(workspace_path=Path(workspace_path))
            project_id = self._resolve_project_id_for_workspace(ws) if ws is not None else ""
            payload: dict[str, Any] = {
                "project_id": project_id,
                "kind": kind or "workflow",
                "status": "confirmed",
                "visibility": visibility or ("project" if project_id else "private"),
                "title": title,
                "summary": summary,
                "body": body,
                "triggers": list(triggers or []),
                "tools_used": list(tools_used or []),
                "skills_used": list(skills_used or []),
                "touched_patterns": list(touched_patterns or []),
            }
            if playbook_id:
                payload["id"] = playbook_id
            return self.team.upsert_playbook(payload)
        if op in {"confirm", "archive", "revoke", "restore", "delete", "set_visibility", "edit", "correct", "append"}:
            if not playbook_id:
                return {"status": "invalid_request", "reason": "playbook_id_required"}
            mapped_op = "edit" if op == "correct" else op
            updates: dict[str, Any] = {}
            if title:
                updates["title"] = title
            if summary:
                updates["summary"] = summary
            if body:
                updates["body"] = body
            if kind and mapped_op != "append":
                updates["kind"] = kind
            if visibility and mapped_op != "append":
                updates["visibility"] = visibility
            if triggers is not None:
                updates["triggers"] = list(triggers)
            if tools_used is not None:
                updates["tools_used"] = list(tools_used)
            if skills_used is not None:
                updates["skills_used"] = list(skills_used)
            if touched_patterns is not None:
                updates["touched_patterns"] = list(touched_patterns)
            try:
                return self.team.playbook_action(
                    playbook_id,
                    mapped_op,
                    updates=updates or None,
                    expected_revision=expected_revision,
                )
            except HTTPError as exc:
                reason = http_error_reason(exc)
                code = getattr(exc, "code", 0)
                return {
                    "status": "conflict" if code == 409 else "forbidden" if code in {401, 403} else "error",
                    "reason": reason or f"http_{code}",
                    "playbook_id": playbook_id,
                }
        return {"status": "invalid_request", "reason": f"unknown_playbook_action:{op}"}

    def manage_design(
        self,
        action: str,
        *,
        workspace_path: str = ".",
        design_id: str = "",
        title: str = "",
        summary: str = "",
        body: str = "",
        design_domain: str = "",
        tags: list[str] | None = None,
        expected_revision: int | None = None,
        include_archived: bool = True,
        limit: int = 10,
    ) -> dict[str, Any]:
        """List, search, read, create, collaboratively edit/append, archive, restore, or delete Designs."""

        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "shared_context_identity_required"}
        self.refresh_identity_binding()
        op = str(action or "").strip().casefold()
        ws = self.state.find_workspace(workspace_path=Path(workspace_path))
        project_id = self._resolve_project_id_for_workspace(ws) if ws is not None else ""

        if op in {"list", "status"}:
            return self.team.list_designs_v4(
                project_id=project_id,
                domain=(design_domain if design_domain in {"product", "technology", "art"} else ""),
                include_archived=include_archived,
                include_body=(op == "status"),
            )
        if op == "search":
            return self.team.search_designs_v4(
                query=(body or title or summary),
                limit=limit,
            )
        if op == "read":
            if not design_id:
                return {"status": "invalid_request", "reason": "design_id_required"}
            return self.team.read_design_v4(design_id, operation="full_text")
        if op in {"create", "teach", "draft"}:
            if not title and not body:
                return {"status": "invalid_request", "reason": "design_title_or_body_required"}
            payload: dict[str, Any] = {
                "project_id": project_id,
                "title": title or (body.splitlines()[0].lstrip("# ").strip()[:80] if body else "未命名方案"),
                "summary": summary,
                "body": body,
                "design_domain": design_domain if design_domain in {"product", "technology", "art"} else "product",
                "tags": list(tags or []),
            }
            if design_id:
                payload["design_id"] = design_id
            if expected_revision is not None:
                payload["expected_revision"] = expected_revision
            try:
                return self.team.upsert_design(payload)
            except HTTPError as exc:
                reason = http_error_reason(exc)
                code = getattr(exc, "code", 0)
                return {
                    "status": "conflict" if code == 409 else "forbidden" if code in {401, 403} else "error",
                    "reason": reason or f"http_{code}",
                    "design_id": design_id,
                }
        if op in {"edit", "correct", "append", "archive", "revoke", "restore", "unarchive", "delete"}:
            if not design_id:
                return {"status": "invalid_request", "reason": "design_id_required"}
            mapped_op = (
                "edit" if op == "correct"
                else "archive" if op == "revoke"
                else "restore" if op == "unarchive"
                else op
            )
            updates: dict[str, Any] = {}
            if title:
                updates["title"] = title
            if summary:
                updates["summary"] = summary
            if body:
                updates["body"] = body
            if design_domain in {"product", "technology", "art"}:
                updates["design_domain"] = design_domain
            if tags is not None:
                updates["tags"] = list(tags)
            try:
                return self.team.design_action_v4(
                    design_id,
                    mapped_op,
                    updates=updates or None,
                    expected_revision=expected_revision,
                )
            except HTTPError as exc:
                reason = http_error_reason(exc)
                code = getattr(exc, "code", 0)
                return {
                    "status": "conflict" if code == 409 else "forbidden" if code in {401, 403} else "error",
                    "reason": reason or f"http_{code}",
                    "design_id": design_id,
                }
        return {"status": "invalid_request", "reason": f"unknown_design_action:{op}"}

    def distill_playbooks_now(
        self,
        *,
        workspace_path: str = ".",
        dry_run: bool = False,
        max_sessions: int = 6,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        ws = self.state.find_workspace(workspace_path=Path(workspace_path))
        if ws is None:
            return {"status": "workspace_not_found", "workspace_path": workspace_path}
        policies = self.state.get_policies()
        return self.playbooks_route.distill_workspace(
            identity,
            ws,
            policies,
            dry_run=dry_run,
            max_sessions=max_sessions,
        )

    def admin_planes_status(self) -> dict[str, Any]:
        self.refresh_identity_binding()
        return self.team.admin_planes_status()

    def admin_planes_reindex(self, plane: str = "all") -> dict[str, Any]:
        self.refresh_identity_binding()
        return self.team.admin_planes_reindex(plane)

    def admin_planes_reset(
        self,
        plane: str,
        *,
        project_id: str = "",
        confirmed: bool = False,
    ) -> dict[str, Any]:
        self.refresh_identity_binding()
        try:
            return self.team.admin_planes_reset(
                plane, project_id=project_id, confirmed=confirmed
            )
        except Exception as exc:
            return {"status": "error", "reason": f"{type(exc).__name__}:{exc}"}

    def _design_extraction_health(self) -> dict[str, Any]:
        try:
            owner = self.state.get_identity().user_id
            if not owner:
                return {"status": "no_identity"}
            counts = self.conversation_runtime.design_extraction_counts(owner)
            sync = self.governance_sync.store.read_json(self.governance_sync.root / "last-sync.json", {})
            design = sync.get("generated", {}).get("design_thinking", {})
            return {
                "status": "ok",
                **counts,
                "last_sync": {
                    "completed_at": sync.get("completed_at"),
                    "submitted": design.get("submitted"),
                    "receipts": design.get("receipts"),
                    "pending": design.get("pending_count"),
                    "projection_conflicts": sync.get("projection_conflicts"),
                },
            }
        except Exception as exc:
            return {"status": "unavailable", "error_type": type(exc).__name__}

    def health(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "service": "shared-context",
            "version": __version__,
            "ctx_home": str(self.paths.root),
            "team_home": str(self.paths.team_root),
            "local_llm_budget": self.llm_budget.configuration(),
            "design_extraction": self._design_extraction_health(),
            "central": {
                "configured": bool(central_url := broker_url(self.runtime_config)),
                "url": central_url,
                "transport": "http_broker" if central_url else "not_configured",
            },
            "playbooks": {
                "route_scope": self.playbooks_route.route_scope,
                "cursor_file": str(self.playbooks_route.cursors.path),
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
        remote_agent_interaction_enabled: bool | None = None,
        collaboration_cli_permission_mode: str | None = None,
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
            "remote_agent_interaction_enabled": remote_agent_interaction_enabled,
        }
        for field_name, value in explicit_boolean_changes.items():
            if value is not None:
                setattr(proposed, field_name, bool(value))
        if collaboration_cli_permission_mode is not None:
            try:
                proposed.collaboration_cli_permission_mode = normalize_cli_permission_mode(
                    collaboration_cli_permission_mode
                )
            except ValueError:
                return {
                    "status": "invalid_request",
                    "reason": "collaboration_cli_permission_mode_invalid",
                    "allowed_values": ["default", "full_access"],
                    "scope": "local_personal_only",
                    "not_team_permission": True,
                }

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
        changed_fields: dict[str, Any] = dict(changed)
        changes_route_access = "distill_enabled" in changed
        base = {
            "scope": (
                "local_and_central_route_permission"
                if changes_route_access
                else "local_personal_only"
            ),
            "not_team_permission": not changes_route_access,
            "does_not_modify_team_roles": True,
            "does_not_modify_project_maintainers": True,
            "does_not_modify_central_acl": True,
            "modifies_central_route_access": changes_route_access,
            "preset": preset_name,
            "identity": identity_payload(identity),
            "before": to_plain(before),
            "after": to_plain(proposed),
            "changed_fields": changed_fields,
            "policy_logic": personal_permission_logic(proposed),
            "allowed_next_actions": ["recommend_context_resources", "doctor_context"],
        }
        if not changed_fields:
            return {
                **base,
                "status": "ok",
                "updated": False,
                "requires_user_confirmation": False,
                "ai_message": "当前权限没有变化；没有写入本机策略或中央 Route 3 访问状态。",
            }
        if dry_run:
            return {
                **base,
                "status": "preview",
                "updated": False,
                "requires_user_confirmation": False,
                "ai_message": (
                    "这是权限变更预览，尚未写入。Route 3 开关会同时控制自动蒸馏和团队访问；"
                    "请向用户确认后再用 confirmed_by_user=true 调用。"
                    if changes_route_access
                    else "这是个人权限变更预览，尚未写入。请向用户确认后再用 confirmed_by_user=true 调用。"
                ),
            }
        if not confirmed_by_user:
            return {
                **base,
                "status": "confirmation_required",
                "updated": False,
                "requires_user_confirmation": True,
                "ai_message": (
                    "Route 3 开关会写入本机并同步中央访问状态：开启后正式卡默认团队可见，关闭后非 owner 立即不可搜索和读取。"
                    "请先向用户复述 changed_fields 并取得明确确认。"
                    if changes_route_access
                    else "这些变更只会写入本机个人权限。请先用自然语言向用户复述 changed_fields，并取得明确确认，再带 confirmed_by_user=true 调用。"
                ),
            }
        if changed:
            self.state.save_policies(proposed)
        route_permission_sync: dict[str, Any] | None = None
        if changes_route_access and identity is not None:
            registration = self._register_owner_endpoint(identity)
            route_permission_sync = dict(
                registration.get("user_distillation_route_permission") or {}
            )
        self.audit.record(
            "set_personal_permissions",
            actor_user_id=identity.user_id if identity else "local_user",
            action="manage_personal_permissions",
            decision="allow",
            reason="local_policy_updated",
            payload={
                "preset": preset_name,
                "changed_fields": list(changed_fields),
                "scope": base["scope"],
                "not_team_permission": base["not_team_permission"],
                "modifies_central_route_access": changes_route_access,
            },
        )
        return {
            **base,
            "status": (
                "ok"
                if route_permission_sync is None
                or route_permission_sync.get("status")
                in {"updated", "unchanged", "central_not_configured"}
                else "partial"
            ),
            "updated": True,
            "requires_user_confirmation": False,
            "route_permission_sync": route_permission_sync,
            "retry_required": bool(
                route_permission_sync is not None
                and route_permission_sync.get("status")
                not in {"updated", "unchanged", "central_not_configured"}
            ),
            "ai_message": (
                "已更新 Route 3 权限；开启即团队共享，关闭即停止蒸馏并阻止非 owner 搜索和读取。"
                if changes_route_access
                else "已更新本机个人权限。团队角色、项目负责人和中央服资源 ACL 没有被修改。"
            ),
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
                "ai_message": "用户此前选择暂不共享该项目。等用户再次明确请求「共享当前项目」后再继续。",
                "allowed_next_actions": ["do_nothing", "setup_workspace_on_explicit_request"],
            }
        if identity is None and not user_id_hint:
            return {
                "status": "identity_required",
                "requires_user_confirmation": False,
                "identity": {"exists": False, "user_id": None, "recommended_user_id": None},
                "workspace": probe,
                "ai_message": f"请收集成员编号（{USER_ID_FORMAT}）、姓名和岗位，再调用 setup_workspace。姓名和岗位可以稍后补充。",
                "allowed_next_actions": ["ask_user_id"],
                "agent_setup_flow": agent_setup_flow(probe, identity, user_id_hint=user_id_hint),
            }
        if identity and workspace and workspace.enabled:
            return {
                "status": "ready",
                "requires_user_confirmation": False,
                "identity": identity_payload(identity),
                "workspace": {**probe, "workspace_id": workspace.workspace_id},
                "resource_count": sum(
                    item.workspace_id == workspace.workspace_id and item.status not in {"revoked", "deprecated"}
                    for item in self.state.list_resources_for_access(identity, workspace)
                ),
                "ai_message": "shared-context 已就绪，可以推荐或加载当前工作区上下文。",
                "allowed_next_actions": ["recommend_context_resources", "get_context_pack", "doctor_context"],
            }
        required_steps = []
        if identity is None:
            required_steps.append("register_identity")
        if workspace is None or not workspace.enabled:
            required_steps.append("enable_workspace")
        message = "当前目录尚未接入 shared-context，可以使用「共享当前项目」完成接入。"
        if containing:
            message = "当前目录位于已接入的上层工作区内。请确认是否单独共享当前 Agent 打开的目录。"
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

    def _format_shared_account_conflict(
        self,
        user_id: str,
        registration: dict[str, Any],
        *,
        workspace: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        devices = list(registration.get("existing_devices") or [])
        summary_parts: list[str] = []
        for item in devices:
            if not isinstance(item, dict):
                continue
            pieces = [str(item.get("endpoint_id") or "")]
            if item.get("url"):
                pieces.append(str(item["url"]))
            if item.get("display_name"):
                pieces.append(f"姓名:{item['display_name']}")
            if item.get("online_status"):
                pieces.append(str(item["online_status"]))
            if item.get("last_seen_at"):
                pieces.append(f"最后活跃:{item['last_seen_at']}")
            summary_parts.append(" / ".join(p for p in pieces if p))
        devices_text = "；".join(summary_parts) if summary_parts else "已有活跃设备"
        return {
            "status": "needs_user_confirmation",
            "reason": "user_id_already_bound_to_other_devices",
            "requires_user_confirmation": True,
            "user_id": user_id,
            "existing_devices": devices,
            **({"workspace": workspace} if workspace is not None else {}),
            "ai_message": (
                f"工号 {user_id} 已绑定在其他活跃设备上（{devices_text}）。"
                "请先向用户展示上述设备信息并明确询问：这台设备是否也是用户本人的电脑？"
                "如果用户明确回复是本人设备，请携带 options={'confirm_shared_user_id': true} 重新调用以确认多设备绑定；"
                "如果用户回复不是本人设备，严禁绑定，请让用户更换新的账号 ID（至少 4 位字母或数字）重新注册。"
            ),
            "allowed_next_actions": ["confirm_shared_user_id", "ask_new_user_id"],
        }

    def _call_register_owner_endpoint(
        self,
        identity: Identity,
        *,
        confirm_shared_user_id: bool = False,
    ) -> dict[str, Any]:
        if confirm_shared_user_id:
            return self._register_owner_endpoint(
                identity,
                confirm_shared_user_id=True,
            )
        return self._register_owner_endpoint(identity)

    def setup_identity(
        self,
        user_id: str,
        display_name: str = "",
        team_id: str = "",
        *,
        job_title: str = "",
        confirm_shared_user_id: bool = False,
    ) -> dict[str, Any]:
        try:
            candidate = self.state.preview_candidate_identity(
                user_id,
                display_name=display_name,
                team_id=team_id,
                job_title=job_title,
            )
        except ValueError as exc:
            reason = str(exc)
            immutable_binding = reason.startswith("local_identity_")
            invalid_profile = reason.startswith("identity_profile_")
            existing_uid = ""
            if immutable_binding:
                existing_id = self.state.get_identity()
                existing_uid = str(existing_id.user_id) if existing_id is not None else ""
            return {
                "status": "conflict" if immutable_binding else "invalid_request",
                "reason": reason,
                "user_id": user_id,
                **({"current_user_id": existing_uid} if existing_uid else {}),
                "expected_format": "" if immutable_binding or invalid_profile else USER_ID_FORMAT,
                **(
                    {
                        "ai_message": (
                            f"本机已绑定工号 {existing_uid or '现有账号'}，不能直接覆盖。"
                            f"如需切换为 {user_id}，请调用 shared_context_help(action='switch_account', new_user_id='{user_id}') "
                            "获取预览并经用户确认后安全切换（会完整保留 API Key 与本地策略）。"
                        ),
                    }
                    if immutable_binding
                    else {}
                ),
                "allowed_next_actions": (
                    ["use_separate_local_state", "shared_context_help:switch_account"]
                    if immutable_binding
                    else ["setup_identity_tool"] if invalid_profile else ["ask_user_id"]
                ),
            }
        registration = self._call_register_owner_endpoint(
            candidate,
            confirm_shared_user_id=confirm_shared_user_id,
        )
        if registration.get("status") == "needs_user_confirmation":
            return self._format_shared_account_conflict(
                candidate.user_id,
                registration,
            )
        if registration.get("reason") == "endpoint_revoked_reset_required":
            return {
                "status": "forbidden",
                "reason": "endpoint_revoked_reset_required",
                "requires_user_confirmation": False,
                "user_id": candidate.user_id,
                "ai_message": (
                    "本机设备凭据已在中央服被撤销或重置。"
                    "请调用 shared_context_help(action='reset_local_state') 获取清理预览并经用户确认后重置本机身份与设备凭证（保留 API Key 与本地策略），再重新登记工号。"
                ),
                "allowed_next_actions": ["cleanup_local_state", "shared_context_help:reset_local_state"],
            }
        identity = self.state.register_identity(
            user_id,
            display_name=display_name,
            team_id=team_id,
            job_title=job_title,
            device_id=candidate.local_device_id,
        )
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
        local_handbook_index = self._maintain_local_user_handbook(
            identity.user_id
        )
        central_convergence_status = central_identity_convergence_status(
            team=self.team,
            registration=registration,
            scope_sync=scope_sync,
        )
        central_complete = central_convergence_status in {
            "converged",
            "not_configured",
        }
        capability_mode = (
            "team"
            if central_convergence_status == "converged"
            else "local_only"
            if central_convergence_status == "not_configured"
            else "team_degraded"
        )
        return {
            "status": "ready" if central_complete else "partial",
            "requires_user_confirmation": False,
            "identity": identity_payload(identity),
            "workspace": {"enabled": False, "required_for_central_usage": False},
            "capability_mode": capability_mode,
            "central_registration": registration,
            "scope_sync": scope_sync,
            "central_convergence_status": central_convergence_status,
            "retry_required": not central_complete,
            "local_handbook_index": local_handbook_index,
            "ai_message": (
                "shared-context 身份和中央 endpoint 已就绪。可以直接搜索、检查和读取中央服可见资源；只有要治理/上传当前项目资产时才需要启用项目。"
                if capability_mode == "team"
                else "shared-context 本机身份已就绪，当前未配置中央服；本机能力可正常使用。"
                if capability_mode == "local_only"
                else "shared-context 本机身份已就绪，但已配置的中央服尚未收敛；本机能力可继续使用，团队搜索、上传与跨设备治理处于降级状态，请稍后重试或检查中央服。"
            ),
            "allowed_next_actions": [
                "recommend_context_resources",
                "list_context_resources",
                "inspect_context_resource",
                "read_context_resource",
                "get_context_pack",
            ],
        }

    def rename_account(
        self,
        new_user_id: str,
        *,
        target_user_id: str = "",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Rename current user's (or admin-targeted colleague's) account ID across central & local stores."""

        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "identity_required",
                "reason": "local_identity_missing",
                "ai_message": "请先完成本机身份登记后再修改账号 ID。",
            }
        try:
            clean_new = validate_user_id(new_user_id)
        except IdentityError as exc:
            return {
                "status": "invalid_request",
                "reason": str(exc),
                "expected_format": USER_ID_FORMAT,
                "ai_message": str(exc),
            }
        raw_target = str(target_user_id or "").strip()
        if raw_target:
            try:
                clean_old = validate_user_id(raw_target)
            except IdentityError as exc:
                return {"status": "invalid_request", "reason": str(exc), "ai_message": str(exc)}
        else:
            clean_old = identity.user_id
        if clean_old == clean_new:
            return {
                "status": "invalid_request",
                "reason": "new_user_id_must_differ",
                "ai_message": f"新账号与当前账号相同（{clean_old}），无需修改。",
            }
        is_self = clean_old == identity.user_id
        central_configured = (
            not isinstance(self.team, DisabledTeamClient)
            and self.state.get_policies().team_broker_enabled
        )
        if not is_self and not central_configured:
            return {
                "status": "unavailable",
                "reason": "central_broker_required_for_other_user_rename",
                "ai_message": "修改他人账号需要连接中央服。",
            }

        central_result: dict[str, Any] = {"status": "skipped", "mode": "local_only"}
        if central_configured:
            self.refresh_identity_binding()
            central_result = self.team.rename_user_account(
                clean_old,
                clean_new,
                dry_run=bool(dry_run),
            )
            if central_result.get("status") != "ok":
                return central_result
            if dry_run:
                return central_result
        elif dry_run:
            return {
                "status": "ok",
                "dry_run": True,
                "old_user_id": clean_old,
                "new_user_id": clean_new,
                "is_self": True,
                "preview": {
                    "projects": len(self.state.list_workspaces()),
                    "playbooks": 0,
                    "designs": 0,
                    "handoffs_sent": 0,
                    "handoffs_received": 0,
                    "active_endpoints": 1,
                },
                "ai_message": f"本机模式：将把本机账号从 {clean_old} 修改为 {clean_new}。",
            }

        updated_identity = identity
        if is_self:
            updated_identity = self.state.rename_local_identity(clean_old, clean_new)
            self.refresh_identity_binding()
            self._member_profile_synced = None
            if central_configured:
                try:
                    self._register_owner_endpoint(updated_identity)
                    self.governance_sync.sync_scopes(updated_identity)
                except Exception:
                    pass
            try:
                cache_dir = self.paths.central_search_results_cache
                if cache_dir.is_dir():
                    for p in cache_dir.glob("*.json"):
                        try:
                            p.unlink()
                        except OSError:
                            pass
            except OSError:
                pass

        self.audit.record(
            "rename_account",
            updated_identity.user_id,
            "rename_account",
            "allow",
            "account_renamed",
            payload={"old_user_id": clean_old, "new_user_id": clean_new, "is_self": is_self},
        )
        return {
            **central_result,
            "status": "ok",
            "old_user_id": clean_old,
            "new_user_id": clean_new,
            "is_self": is_self,
            "identity": identity_payload(updated_identity),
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
        *,
        user_display_name: str = "",
        job_title: str = "",
        confirm_shared_user_id: bool = False,
        target_project_id: str = "",
        access_mode: str = "",
    ) -> dict[str, Any]:
        probe = self.probe_workspace(workspace_path)
        if probe["status"] != "ok":
            return probe
        identity = self.state.get_identity()
        existing = self.state.find_workspace(workspace_path=Path(probe["workspace_root"]), exact=True)
        if existing is not None and workspace_id and (
            workspace_id != existing.workspace_id
        ):
            return {
                "status": "conflict",
                "reason": "workspace_root_id_is_immutable",
                "requires_user_confirmation": False,
                "workspace": probe,
                "existing_workspace": to_plain(existing),
                "allowed_next_actions": [
                    "use_existing_workspace_id",
                ],
            }
        if existing and existing.enabled and identity and not force:
            if user_id and normalize_user_id(user_id) != identity.user_id:
                return {
                    "status": "conflict",
                    "reason": "local_identity_owner_is_immutable",
                    "current_user_id": identity.user_id,
                    "workspace": probe,
                    "ai_message": (
                        f"本机已绑定工号 {identity.user_id}，不能直接覆盖。"
                        f"如需切换为 {user_id}，请调用 shared_context_help(action='switch_account', new_user_id='{user_id}') "
                        "预览并经用户确认后安全切换（保留 API Key 与本地策略）。"
                    ),
                    "allowed_next_actions": ["use_separate_local_state", "shared_context_help:switch_account"],
                }
            if team_id and team_id != identity.team_id:
                return {
                    "status": "conflict",
                    "reason": "local_identity_team_is_immutable",
                    "workspace": probe,
                    "allowed_next_actions": ["use_separate_local_state"],
                }
            if user_display_name or job_title:
                try:
                    identity = self.state.register_identity(
                        identity.user_id, display_name=user_display_name, job_title=job_title,
                    )
                except ValueError as exc:
                    return {"status": "invalid_request", "reason": str(exc)}
            publication = self._publish_workspace_enabled_event(
                identity,
                existing,
                source="workspace_setup_recovery",
            )
            project_binding: dict[str, Any] | None = None
            if (target_project_id or access_mode) and not isinstance(self.team, DisabledTeamClient) and self.state.get_policies().team_broker_enabled:
                try:
                    reg = self._register_owner_endpoint(identity)
                    if reg.get("status") == "ok":
                        project_binding = self._ensure_project_scope(
                            identity,
                            existing,
                            central_ready=True,
                            target_project_id=target_project_id,
                            access_mode=access_mode,
                        )
                        if project_binding.get("status") == "ok":
                            self._sync_scopes_after_registration(identity, central_ready=True)
                except Exception:
                    project_binding = None
            resp = self._workspace_setup_ready_response(
                identity,
                existing,
                publication,
                already_enabled=True,
            )
            if project_binding is not None:
                resp["project_binding"] = project_binding
            return resp
        requested_workspace_id = (
            workspace_id
            or (
                existing.workspace_id
                if existing is not None
                else probe["suggested_workspace_id"]
            )
        )
        id_binding = self.state.find_workspace(
            workspace_id=requested_workspace_id
        )
        if id_binding is not None and Path(
            id_binding.root_path
        ).resolve() != Path(probe["workspace_root"]).resolve():
            return {
                "status": "conflict",
                "reason": "workspace_id_root_is_immutable",
                "requires_user_confirmation": False,
                "workspace": probe,
                "existing_workspace": to_plain(id_binding),
                "allowed_next_actions": [
                    "choose_distinct_workspace_id",
                ],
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
                        "ai_message": f"请提供成员编号（{USER_ID_FORMAT}）。姓名和岗位可以同时填写。",
                        "allowed_next_actions": ["ask_user_id"],
                        "agent_setup_flow": agent_setup_flow(probe, identity, user_id_hint=user_id),
                    }
                candidate = self.state.preview_candidate_identity(
                    user_id,
                    display_name=user_display_name,
                    team_id=team_id,
                    job_title=job_title,
                )
                if not isinstance(self.team, DisabledTeamClient) and self.state.get_policies().team_broker_enabled:
                    registration = self._call_register_owner_endpoint(
                        candidate,
                        confirm_shared_user_id=confirm_shared_user_id,
                    )
                    if registration.get("status") == "needs_user_confirmation":
                        return self._format_shared_account_conflict(
                            candidate.user_id,
                            registration,
                            workspace=probe,
                        )
                    if registration.get("reason") == "endpoint_revoked_reset_required":
                        return {
                            "status": "forbidden",
                            "reason": "endpoint_revoked_reset_required",
                            "requires_user_confirmation": False,
                            "user_id": candidate.user_id,
                            "workspace": probe,
                            "ai_message": (
                                "本机设备凭据已在中央服被撤销或重置。"
                                "请先执行「清理本地缓存」（会重置本机身份和设备 ID），再重新登记工号。"
                            ),
                            "allowed_next_actions": ["cleanup_local_state"],
                        }
                identity = self.state.register_identity(
                    user_id,
                    display_name=user_display_name,
                    team_id=team_id,
                    job_title=job_title,
                    device_id=candidate.local_device_id,
                )
            elif user_id or user_display_name or team_id or job_title:
                identity = self.state.register_identity(
                    user_id or identity.user_id,
                    display_name=user_display_name,
                    team_id=team_id or identity.team_id,
                    job_title=job_title,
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
                    else ["setup_workspace"] if reason.startswith("identity_profile_") else ["ask_user_id"]
                ),
            }
        suggested_ws_name = str(probe.get("suggested_display_name") or "").strip()
        effective_ws_display_name = str(display_name or "").strip()
        if (
            effective_ws_display_name
            and identity.display_name
            and effective_ws_display_name == identity.display_name.strip()
            and effective_ws_display_name.casefold() != suggested_ws_name.casefold()
        ):
            effective_ws_display_name = ""
        try:
            workspace = self.state.enable_workspace(
                Path(probe["workspace_root"]),
                workspace_id=requested_workspace_id,
                display_name=effective_ws_display_name or suggested_ws_name,
                opened_by_agent=opened_by_agent,
            )
        except ValueError as exc:
            reason = str(exc)
            if reason not in {
                "workspace_id_root_is_immutable",
                "workspace_root_id_is_immutable",
            }:
                raise
            existing_workspace = (
                self.state.find_workspace(
                    workspace_id=requested_workspace_id
                )
                or self.state.find_workspace(
                    workspace_path=Path(probe["workspace_root"]),
                    exact=True,
                )
            )
            return {
                "status": "conflict",
                "reason": reason,
                "requires_user_confirmation": False,
                "workspace": probe,
                "existing_workspace": (
                    to_plain(existing_workspace)
                    if existing_workspace is not None
                    else None
                ),
                "allowed_next_actions": [
                    (
                        "use_existing_workspace_id"
                        if reason == "workspace_root_id_is_immutable"
                        else "choose_distinct_workspace_id"
                    )
                ],
            }
        publication = self._publish_workspace_enabled_event(
            identity,
            workspace,
            source="workspace_setup",
        )
        project_binding: dict[str, Any] | None = None
        if (target_project_id or access_mode) and not isinstance(self.team, DisabledTeamClient) and self.state.get_policies().team_broker_enabled:
            try:
                reg = self._register_owner_endpoint(identity)
                if reg.get("status") == "ok":
                    project_binding = self._ensure_project_scope(
                        identity,
                        workspace,
                        central_ready=True,
                        target_project_id=target_project_id,
                        access_mode=access_mode,
                    )
                    if project_binding.get("status") == "ok":
                        self._sync_scopes_after_registration(identity, central_ready=True)
            except Exception:
                project_binding = None
        self.audit.record("setup_workspace", identity.user_id, "setup_workspace", "allow", "workspace_enabled", payload={"workspace_id": workspace.workspace_id})
        resp = self._workspace_setup_ready_response(
            identity,
            workspace,
            publication,
            already_enabled=False,
        )
        if project_binding is not None:
            resp["project_binding"] = project_binding
        return resp

    def _publish_workspace_enabled_event(
        self,
        identity: Identity,
        workspace: Any,
        *,
        source: str,
    ) -> dict[str, Any]:
        generation = int(workspace.enable_generation)
        if generation < 1 or not str(workspace.enabled_at):
            raise RuntimeError("workspace_enable_generation_required")
        event = ContextEvent(
            actor_user_id=identity.user_id,
            action="workspace_enabled",
            source=source,
            workspace_path=workspace.root_path,
            activation="background_opportunity",
            payload=prepare_event_payload(
                "workspace_enabled",
                {
                    "workspace_id": workspace.workspace_id,
                    "enable_generation": generation,
                    "enabled_at": workspace.enabled_at,
                },
            ),
        )
        publication = self.event_outbox.publish(
            event,
            workspace,
            dedupe_key=(
                f"workspace_enabled:{workspace.workspace_id}:{generation}"
            ),
        )
        if publication["status"] == "published":
            self.audit.record(
                "context_event_publish",
                identity.user_id,
                "workspace_enabled",
                "allow",
                "context_event_persisted",
                payload={
                    "workspace_id": workspace.workspace_id,
                    "event_id": publication["event_id"],
                    "enable_generation": generation,
                },
            )
        return publication

    def _ensure_workspace_enabled_events_published(
        self,
        identity: Identity,
    ) -> list[dict[str, Any]]:
        """Heal a crash between the workspace fact write and event publish."""

        return [
            self._publish_workspace_enabled_event(
                identity,
                workspace,
                source="workspace_enable_event_reconcile",
            )
            for workspace in self.state.list_workspaces()
            if workspace.enabled
        ]

    def reconcile_workspace_enabled_event_publications(
        self,
    ) -> dict[str, Any]:
        """One startup pass that heals workspace-fact/event crash gaps."""

        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "skipped",
                "reason": "identity_required",
                "workspace_count": 0,
                "published_count": 0,
            }
        publications = self._ensure_workspace_enabled_events_published(
            identity
        )
        return {
            "status": "ok",
            "workspace_count": len(publications),
            "published_count": sum(
                1
                for item in publications
                if item.get("status") == "published"
            ),
            "event_ids": [
                str(item.get("event_id", ""))
                for item in publications
                if item.get("event_id")
            ],
        }

    def _workspace_setup_ready_response(
        self,
        identity: Identity,
        workspace: Any,
        publication: dict[str, Any],
        *,
        already_enabled: bool,
    ) -> dict[str, Any]:
        self.refresh_identity_binding()
        central_configured = not isinstance(self.team, DisabledTeamClient)
        delivery = {
            key: publication[key]
            for key in (
                "event_id",
                "event_action",
                "delivery_status",
                "attempt_count",
                "created_at",
            )
            if key in publication
        }
        delivery["publication_status"] = publication["status"]
        return {
            "status": "ready",
            "already_enabled": already_enabled,
            "requires_user_confirmation": False,
            "identity": identity_payload(identity),
            "workspace": to_plain(workspace),
            "workspace_enable_completed": True,
            "event_delivery": delivery,
            "route_processing": "background",
            "sharing_notice": "启用工作区会启动后台同步。项目成员和原文读取权限沿用当前授权，公共工作进度需要单独启用公共项目。",
            "route_results": None,
            "route_failures_do_not_change_workspace_state": True,
            "central_convergence_status": (
                "pending_background"
                if central_configured
                else "not_configured"
            ),
            "capability_mode": (
                "team_pending" if central_configured else "local_only"
            ),
            "retry_required": False,
            "background_retry_managed": True,
            "allowed_next_actions": [
                "recommend_context_resources",
                "get_context_pack",
                "doctor_context",
            ],
        }

    def drain_context_event_outbox_once(
        self,
        *,
        limit: int = 1,
        include_route_details: bool = False,
    ) -> dict[str, Any]:
        """Deliver persisted facts independently of their producer request."""

        identity = self.state.get_identity()
        if identity is None:
            return {"status": "skipped", "reason": "identity_required"}
        claims = self.event_outbox.claim_due(limit=limit)
        results: list[dict[str, Any]] = []
        for claim in claims:
            event_id = str(claim["event_id"])
            lease_token = str(claim["lease_token"])
            workspace = self.state.find_workspace(
                workspace_id=str(claim["workspace_id"])
            )
            if workspace is None or not workspace.enabled:
                completion = self.event_outbox.discard(
                    event_id=event_id,
                    lease_token=lease_token,
                    reason="workspace_not_enabled",
                )
                results.append(
                    {
                        "event_id": event_id,
                        "status": "discarded",
                        "reason": "workspace_not_enabled",
                        "completion": completion,
                    }
                )
                continue
            if int(workspace.enable_generation) != int(
                claim["workspace_generation"]
            ):
                completion = self.event_outbox.discard(
                    event_id=event_id,
                    lease_token=lease_token,
                    reason="workspace_enable_generation_superseded",
                )
                results.append(
                    {
                        "event_id": event_id,
                        "status": "discarded",
                        "reason": "workspace_enable_generation_superseded",
                        "completion": completion,
                    }
                )
                continue
            preparation = self._prepare_governance_prerequisites(
                identity,
                [workspace],
            )
            try:
                event = context_event_from_row(claim)
                pending_scopes = frozenset(
                    str(item)
                    for item in claim.get("pending_route_scopes", [])
                    if str(item)
                )
                renew_event_lease = lambda: self.event_outbox.renew(
                    event_id=event_id,
                    lease_token=lease_token,
                )
                with lease_heartbeat(
                    renew_event_lease,
                    interval_seconds=60.0,
                ) as event_lease_guard:
                    dispatch_result = self.event_dispatcher.dispatch(
                        event,
                        identity,
                        workspace,
                        self.state.get_policies(),
                        execution_guard=event_lease_guard.assert_owned,
                        target_route_scopes=(
                            pending_scopes if pending_scopes else None
                        ),
                    )
                    event_lease_guard.assert_owned()
                self.audit.record(
                    "context_event_dispatch",
                    identity.user_id,
                    event.action,
                    "allow",
                    "durable_context_event_dispatched",
                    payload={
                        "event_id": event_id,
                        "workspace_id": workspace.workspace_id,
                        "routes_executed": dispatch_result.get(
                            "routes_executed", 0
                        ),
                        "routes_considered": dispatch_result.get(
                            "routes_considered", []
                        ),
                    },
                )
                completion = self.event_outbox.complete_delivery(
                    event_id=event_id,
                    lease_token=lease_token,
                    dispatch_result=dispatch_result,
                )
            except Exception as exc:
                completion = self.event_outbox.fail_delivery(
                    event_id=event_id,
                    lease_token=lease_token,
                    error=f"{type(exc).__name__}:{exc}",
                )
                results.append(
                    {
                        "event_id": event_id,
                        "workspace_id": workspace.workspace_id,
                        "status": "retryable",
                        "reason": f"{type(exc).__name__}:{exc}",
                        "completion": completion,
                    }
                )
                continue
            route_work_ran = bool(dispatch_result.get("route_results", []))
            governance_sync = self._sync_after_route_execution(
                identity,
                central_ready=bool(preparation["central_ready"]),
                route_work_ran=route_work_ran,
            )
            delivered = {
                "event_id": event_id,
                "workspace_id": workspace.workspace_id,
                "event_action": claim["event_action"],
                "status": completion["status"],
                "dispatch_status": dispatch_result.get("status"),
                "routes_considered": dispatch_result.get(
                    "routes_considered", []
                ),
                "routes_executed": dispatch_result.get(
                    "routes_executed", 0
                ),
                "route_results": summarize_route_results(
                    dispatch_result.get("route_results", [])
                ),
                "completion": completion,
                "central_registration": preparation[
                    "central_registration"
                ],
                "project_scopes": preparation["project_scopes"],
                "scope_sync": preparation["scope_sync"],
                "governance_sync": governance_sync,
            }
            if include_route_details:
                delivered["dispatch_result"] = dispatch_result
            results.append(delivered)
        summary = self.event_outbox.status_summary()
        failed = [
            item
            for item in results
            if item.get("status") in {"retryable", "error"}
        ]
        return {
            "status": "partial" if failed else "ok",
            "claimed_count": len(claims),
            "results": results,
            "outbox": summary,
            "continuous_drain_recommended": bool(
                summary["runnable_count"]
            ),
        }

    def _ensure_project_scope(
        self,
        identity: Identity,
        workspace: Any,
        *,
        central_ready: bool,
        target_project_id: str = "",
        access_mode: str = "",
    ) -> dict[str, Any]:
        """Materialize an enabled workspace as a governed project scope.

        The private/public value is only a governance state. Access is an
        independent project policy and defaults to the authenticated team
        unless explicitly narrowed (e.g. ``owner_only``).
        """

        if not central_ready:
            return {
                "status": "not_run",
                "reason": "central_endpoint_not_ready",
            }
        if isinstance(self.team, DisabledTeamClient):
            return {
                "status": "not_run",
                "reason": "central_not_configured",
            }
        ws_root = Path(workspace.root_path)
        folder_name = ws_root.name or workspace.workspace_id
        ws_display = str(workspace.display_name or "").strip()
        if (
            ws_display
            and identity.display_name
            and ws_display == identity.display_name.strip()
            and ws_display.casefold() != folder_name.casefold()
        ):
            ws_display = folder_name
        safe_display = ws_display or workspace.workspace_id
        kwargs: dict[str, Any] = {
            "workspace_id": workspace.workspace_id,
            "display_name": safe_display,
            "aliases": [safe_display] if safe_display else [],
            "repo_fingerprints": repo_fingerprints_for_path(ws_root),
        }
        if str(target_project_id or "").strip():
            kwargs["target_project_id"] = str(target_project_id).strip()
        if str(access_mode or "").strip():
            kwargs["access_mode"] = str(access_mode).strip()
        return self.team.ensure_workspace_project(**kwargs)

    def _sync_scopes_after_registration(
        self,
        identity: Identity,
        *,
        central_ready: bool,
    ) -> dict[str, Any] | None:
        if not central_ready or isinstance(self.team, DisabledTeamClient):
            return None
        try:
            return self.governance_sync.sync_scopes(identity)
        except Exception as exc:
            return {
                "status": "central_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
            }

    def _sync_after_route_execution(
        self,
        identity: Identity,
        *,
        central_ready: bool,
        route_work_ran: bool,
    ) -> dict[str, Any]:
        if not route_work_ran:
            return {"status": "not_run", "reason": "route_work_not_run"}
        if not central_ready or isinstance(self.team, DisabledTeamClient):
            return {"status": "not_run", "reason": "central_endpoint_not_ready"}
        try:
            return self.governance_sync.sync_once(identity)
        except Exception as exc:
            return {
                "status": "central_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "retry_required": True,
            }

    def _prepare_governance_prerequisites(
        self,
        identity: Identity,
        workspaces: list[Any],
    ) -> dict[str, Any]:
        """Prepare endpoint identity and governed workspace scopes for Routes."""

        try:
            registration = self._register_owner_endpoint(identity)
        except Exception as exc:
            registration = {
                "status": "central_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "retry_required": True,
            }
        central_ready = registration.get("status") == "ok"
        project_scopes: list[dict[str, Any]] = []
        for workspace in workspaces:
            try:
                result = self._ensure_project_scope(
                    identity,
                    workspace,
                    central_ready=central_ready,
                )
            except Exception as exc:
                result = {
                    "status": "central_unavailable",
                    "reason": f"{type(exc).__name__}:{exc}",
                    "retry_required": True,
                }
            project_scopes.append(
                {
                    "workspace_id": workspace.workspace_id,
                    "result": result,
                }
            )
        scope_sync = self._sync_scopes_after_registration(
            identity,
            central_ready=central_ready,
        )
        return {
            "central_registration": registration,
            "central_ready": central_ready,
            "project_scopes": project_scopes,
            "scope_sync": scope_sync,
        }

    def run_explicit_route1_workflow(
        self,
        workspace_path: str = ".",
        *,
        source: str = "explicit_route1_workflow",
        payload: dict[str, Any] | None = None,
        user_id_hint: str = "",
    ) -> dict[str, Any]:
        """Run the complete explicit Route 1 convergence workflow.

        Registration, project materialization and scope convergence are
        deliberately outside the generic event dispatcher.  An enabled local
        workspace can therefore recover after a central reset without adding
        route-specific side effects to ``emit_context_event``.
        """

        ready = self.ensure_workspace_ready(
            workspace_path,
            user_id_hint=user_id_hint,
        )
        if ready.get("status") != "ready":
            return ready
        identity = self.state.require_identity()
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        if workspace is None or not workspace.enabled:
            return {
                "status": "workspace_not_enabled",
                "workspace_path": workspace_path,
            }
        preparation = self._prepare_governance_prerequisites(
            identity,
            [workspace],
        )
        indexed = self.emit_context_event(
            workspace.root_path,
            event_name="index_workspace",
            source=source,
            payload=payload,
            activation="explicit_context",
        )
        route1_results = [
            route_result
            for route_result in indexed.get("route_results", [])
            if isinstance(route_result, Mapping)
            and route_result.get("route_scope")
            == "project_context_assets"
        ]
        route1_result = (
            route1_results[0] if len(route1_results) == 1 else None
        )
        target_command_ids = sorted(
            {
                str(command_id)
                for route_result in route1_results
                for command_id in route_result.get("artifact_command_ids", [])
                if str(command_id)
            }
        )
        if isinstance(self.team, DisabledTeamClient):
            artifact_convergence = {
                "status": "not_configured",
                "reason": "central_not_configured",
                "closed": True,
                "target_count": 0,
                "pending_count": 0,
                "completed_count": 0,
                "terminal_failure_count": 0,
                "grant_failure_count": 0,
                "attempts": 0,
                "last_sync": {
                    "status": "not_run",
                    "reason": "central_not_configured",
                },
            }
        elif not preparation["central_ready"]:
            artifact_convergence = {
                "status": "not_run",
                "reason": "central_endpoint_not_ready",
                "closed": False,
                "target_count": len(target_command_ids),
                "pending_count": len(target_command_ids),
                "completed_count": 0,
                "terminal_failure_count": 0,
                "grant_failure_count": 0,
                "attempts": 0,
                "last_sync": {
                    "status": "not_run",
                    "reason": "central_endpoint_not_ready",
                },
            }
        else:
            artifact_convergence = (
                self._await_route1_artifact_convergence(
                    identity,
                    target_command_ids,
                )
            )
        governance_sync = dict(artifact_convergence["last_sync"])
        if not artifact_convergence["closed"]:
            governance_sync = {
                **governance_sync,
                "upstream_status": governance_sync.get("status", ""),
                "status": "partial",
                "reason": artifact_convergence["reason"],
                "retry_required": True,
            }
        local_index_completed = bool(
            indexed.get("status") == "ok"
            and route1_result is not None
            and route1_result.get("status") == "ok"
        )
        local_index_reason = ""
        if not local_index_completed:
            local_index_reason = str(
                (
                    route1_result.get("reason")
                    or route1_result.get("status")
                )
                if route1_result is not None
                else (
                    indexed.get("reason")
                    or (
                        indexed.get("status")
                        if indexed.get("status") != "ok"
                        else ""
                    )
                    or "route1_index_incomplete"
                )
            )
        project_scope = preparation["project_scopes"][0][
            "result"
        ]
        central_convergence_status = central_route_convergence_status(
            team=self.team,
            registration=preparation["central_registration"],
            project_scopes=preparation["project_scopes"],
            scope_sync=preparation["scope_sync"],
            governance_sync=governance_sync,
            artifact_convergence=artifact_convergence,
            require_generated_convergence=False,
        )
        central_complete = central_convergence_status in {
            "converged",
            "not_configured",
        }
        workflow_reason = ""
        if not local_index_completed:
            workflow_reason = local_index_reason
        elif not central_complete:
            workflow_reason = central_convergence_status
        return {
            "status": (
                "ok"
                if local_index_completed and central_complete
                else "partial"
            ),
            "reason": workflow_reason,
            "event_name": "index_workspace",
            "workspace_id": workspace.workspace_id,
            "workspace_path": workspace.root_path,
            "central_registration": preparation["central_registration"],
            "project_scope": project_scope,
            "scope_sync": preparation["scope_sync"],
            "index": indexed,
            "governance_sync": governance_sync,
            "artifact_convergence": {
                key: value
                for key, value in artifact_convergence.items()
                if key != "last_sync"
            },
            "local_index_completed": local_index_completed,
            "central_convergence_status": central_convergence_status,
            "capability_mode": (
                "team"
                if central_convergence_status == "converged"
                else "local_only"
                if central_convergence_status == "not_configured"
                else "team_degraded"
            ),
            "routes_executed": int(indexed.get("routes_executed", 0) or 0),
            "retry_required": (
                not local_index_completed
                or not central_complete
            ),
        }

    def _await_route1_artifact_convergence(
        self,
        identity: Identity,
        target_command_ids: list[str],
        *,
        timeout_seconds: float = ROUTE1_ARTIFACT_CONVERGENCE_TIMEOUT_SECONDS,
        poll_seconds: float = ROUTE1_ARTIFACT_CONVERGENCE_POLL_SECONDS,
    ) -> dict[str, Any]:
        if (
            isinstance(timeout_seconds, bool)
            or not isinstance(timeout_seconds, (int, float))
            or not math.isfinite(float(timeout_seconds))
            or timeout_seconds <= 0
        ):
            raise ValueError("route1_artifact_convergence_timeout_invalid")
        if (
            isinstance(poll_seconds, bool)
            or not isinstance(poll_seconds, (int, float))
            or not math.isfinite(float(poll_seconds))
            or poll_seconds <= 0
        ):
            raise ValueError("route1_artifact_convergence_poll_invalid")
        targets = tuple(
            dict.fromkeys(str(item).strip() for item in target_command_ids)
        )
        if (
            len(targets) > ROUTE1_ARTIFACT_CONVERGENCE_MAX_TARGETS
            or any(
                not item
                or len(item) > ROUTE1_ARTIFACT_COMMAND_ID_MAX_LENGTH
                for item in targets
            )
        ):
            return {
                "status": "target_invalid",
                "reason": "route1_artifact_convergence_target_invalid",
                "closed": False,
                "target_count": len(targets),
                "pending_count": len(targets),
                "completed_count": 0,
                "terminal_failure_count": 0,
                "grant_failure_count": 0,
                "attempts": 0,
                "last_sync": {
                    "status": "conflict",
                    "reason": "route1_artifact_convergence_target_invalid",
                },
            }
        if not targets:
            return {
                "status": "closed",
                "reason": "no_target_commands",
                "closed": True,
                "target_count": 0,
                "pending_count": 0,
                "completed_count": 0,
                "terminal_failure_count": 0,
                "grant_failure_count": 0,
                "attempts": 0,
                "last_sync": {
                    "status": "ok",
                    "artifact": {
                        "submitted": 0,
                        "receipts": 0,
                        "pending_count": 0,
                        "targeted_command_sync": True,
                    },
                },
            }
        deadline = time.monotonic() + timeout_seconds
        outer_budget = current_request_budget()
        if outer_budget is not None:
            deadline = min(
                deadline,
                time.monotonic() + outer_budget.remaining_seconds(),
            )
        request_budget = RequestBudget(deadline)
        attempts = 0
        last_sync: dict[str, Any] = {}
        while True:
            attempts += 1
            budget_exhausted = False
            try:
                with request_budget_scope(request_budget):
                    last_sync = (
                        self.governance_sync.sync_artifact_commands_once(
                            identity,
                            targets,
                        )
                    )
            except RequestBudgetExceeded:
                budget_exhausted = True
            commands = [
                self.local_artifact_registry.get_command(command_id)
                for command_id in targets
            ]
            missing_count = sum(item is None for item in commands)
            statuses = [
                str(item.get("status", ""))
                for item in commands
                if item is not None
            ]
            pending_count = sum(
                status in {"queued", "leased", "retryable", "review_required"}
                for status in statuses
            )
            completed_count = statuses.count("completed")
            terminal_failure_count = sum(
                status in {"rejected", "conflict", "cancelled"}
                for status in statuses
            ) + missing_count
            artifact_sync = last_sync.get("artifact", {})
            artifact_sync = (
                dict(artifact_sync)
                if isinstance(artifact_sync, Mapping)
                else {}
            )
            grant_sync = artifact_sync.get("grant_directives", {})
            grant_sync = (
                dict(grant_sync)
                if isinstance(grant_sync, Mapping)
                else {}
            )
            grant_failure_count = sum(
                str(item.get("status", "")) == "retryable"
                for item in grant_sync.get("items", [])
                if isinstance(item, Mapping)
            )
            snapshot = {
                "target_count": len(targets),
                "pending_count": pending_count,
                "completed_count": completed_count,
                "terminal_failure_count": terminal_failure_count,
                "grant_failure_count": grant_failure_count,
                "attempts": attempts,
                "last_sync": last_sync,
            }
            if budget_exhausted:
                return {
                    **snapshot,
                    "status": "deadline_exceeded",
                    "reason": "artifact_target_convergence_deadline_exceeded",
                    "closed": False,
                }
            if str(last_sync.get("status", "")) != "ok":
                return {
                    **snapshot,
                    "status": "sync_failed",
                    "reason": str(
                        last_sync.get("reason")
                        or last_sync.get("status")
                        or "artifact_target_sync_failed"
                    ),
                    "closed": False,
                }
            if terminal_failure_count:
                return {
                    **snapshot,
                    "status": "terminal_failure",
                    "reason": "artifact_target_terminal_failure",
                    "closed": False,
                }
            if grant_failure_count:
                return {
                    **snapshot,
                    "status": "sync_failed",
                    "reason": "artifact_target_grant_sync_failed",
                    "closed": False,
                }
            if completed_count == len(targets):
                return {
                    **snapshot,
                    "status": "closed",
                    "reason": "artifact_targets_completed",
                    "closed": True,
                }
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return {
                    **snapshot,
                    "status": "deadline_exceeded",
                    "reason": "artifact_target_convergence_deadline_exceeded",
                    "closed": False,
                }
            time.sleep(min(max(0.001, poll_seconds), remaining))

    def dismiss_workspace_setup(self, workspace_path: str = ".", decision: str = "dismissed", reason: str = "") -> dict[str, Any]:
        probe = self.probe_workspace(workspace_path)
        if probe["status"] != "ok":
            return probe
        existing = self.state.find_workspace(
            workspace_path=Path(probe["workspace_root"]),
            exact=True,
        )
        workspace = self.state.mark_workspace_decision(
            Path(probe["workspace_root"]),
            decision=decision,
            workspace_id=(
                existing.workspace_id if existing is not None else ""
            ),
            display_name=(
                existing.display_name if existing is not None else ""
            ),
        )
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
        target_route_scopes: frozenset[str] | None = None,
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
            target_route_scopes=target_route_scopes,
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
        observed_order: int | None = None,
        window_activity_pre_recorded: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(window_activity_pre_recorded, bool):
            raise ValueError("window_activity_pre_recorded_boolean_required")
        payload = utf8_safe_json_value(raw_input or {})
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
        hook_workspace = self.state.find_enabled_hook_workspace(
            inferred_workspace_path
        )
        if hook_workspace is None:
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
        # Direct callers still get the historical atomic behavior.  The
        # persistent Hook ingress commits this lightweight fact synchronously
        # before publishing durable governance work, then marks the worker
        # dispatch so replay/retry cannot advance the activity generation a
        # second time.
        if not window_activity_pre_recorded:
            self._record_window_activity(
                hook_workspace,
                normalized_events[0].payload,
            )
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
        if canonical_agent_name(agent_name) == "antigravity":
            inbox_capture, transcript_capture = self.conversation_inbox.capture_antigravity_turn(
                native_hook_event, payload, hook_workspace, normalized_events[0].payload, identity,
            )
        else:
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
        # Activity is recorded before potentially blocking capture IO.  Once
        # capture completes, attach its monotonic inbox checkpoint without
        # creating a second activity generation.  A later silence claim can
        # therefore freeze an exact per-window cursor boundary.
        self.window_activity.record_inbox_checkpoint(
            workspace_id=hook_workspace.workspace_id,
            window_id_hash=str(
                normalized_events[0].payload.get("window_id_hash", "")
            ),
            inbox_ref_id=str(inbox_event_fields["inbox_ref_id"]),
            inbox_high_watermark=int(
                inbox_event_fields["inbox_high_watermark"]
            ),
        )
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

    def record_agent_hook_activity(
        self,
        agent_name: str,
        native_hook_event: str,
        raw_input: dict[str, Any] | None = None,
        workspace_path: str = "",
        observed_order: int | None = None,
        observation_id: str = "",
        observation_digest: str = "",
    ) -> dict[str, Any]:
        """Commit only the Route-neutral activity fact for a native Hook."""

        payload = utf8_safe_json_value(raw_input or {})
        has_observation_authority = bool(
            str(observation_id).strip() or str(observation_digest).strip()
        )
        if has_observation_authority and not (
            str(observation_id).strip() and str(observation_digest).strip()
        ):
            raise ValueError("hook_activity_observation_authority_incomplete")

        def committed_noop(result: dict[str, Any]) -> dict[str, Any]:
            if not has_observation_authority:
                return result
            return self.window_activity.record_hook_noop(
                observation_id=observation_id,
                payload_digest=observation_digest,
                result=result,
            )

        identity = self.state.get_identity()
        if identity is None:
            return committed_noop({
                "status": "skipped",
                "reason": "identity_required",
                "activity_recorded": False,
            })
        inferred_workspace_path = infer_workspace_path(payload, workspace_path)
        hook_workspace = self.state.find_enabled_hook_workspace(
            inferred_workspace_path
        )
        if hook_workspace is None:
            return committed_noop({
                "status": "skipped",
                "reason": "workspace_not_enabled",
                "activity_recorded": False,
            })
        normalized_events = normalize_agent_hook(
            agent_name,
            native_hook_event,
            payload,
            hook_workspace.root_path,
            observed_order=observed_order,
        )
        if not normalized_events:
            return committed_noop({
                "status": "skipped",
                "reason": "no_normalized_events",
                "activity_recorded": False,
            })
        activity = (
            self.window_activity.record_hook_observation(
                hook_workspace,
                normalized_events[0].payload,
                observation_id=observation_id,
                payload_digest=observation_digest,
            )
            if has_observation_authority
            else self.window_activity.record(
                hook_workspace,
                normalized_events[0].payload,
            )
        )
        return {
            "status": "recorded",
            "reason": "window_activity_committed",
            "activity_recorded": True,
            "workspace_id": hook_workspace.workspace_id,
            "tracked": bool(activity.get("tracked")),
            "lifecycle_status": str(
                activity.get("lifecycle_status", "")
            ),
            "active_operation_count": int(
                activity.get("active_operation_count", 0) or 0
            ),
            "activity_generation": int(
                activity.get("activity_generation", 0) or 0
            ),
            "observation_replayed": bool(
                activity.get("observation_replayed", False)
            ),
            "raw_text_returned": False,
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
            "structured_patch_or_owner_text": structured_patch_or_owner_text,
            "evidence_claim_ids": list(evidence_claim_ids or []),
            "expected_ledger_revisions": list(expected_ledger_revisions or []),
            "affected_card_controls": list(affected_card_controls or []),
            "component_control": dict(component_control or {}),
            "card_evidence_mode": card_evidence_mode,
        }
        if draft_card is not None:
            intent["draft_card"] = dict(draft_card)
        return {
            "status": "retired",
            "reason": "user_knowledge_commands_retired_use_manage_playbook",
            "command_id": command_id,
        }

    def retry_user_knowledge_command(self, command_id: str) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "shared_context_identity_required"}
        return {
            "status": "retired",
            "reason": "user_knowledge_commands_retired_use_manage_playbook",
            "command_id": command_id,
        }

    def get_user_knowledge_command_status(self, command_id: str) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "reason": "shared_context_identity_required"}
        return {"status": "not_found", "reason": "user_knowledge_commands_retired", "command_id": command_id}

    def _artifact_control_call(
        self,
        operation: str,
        call: Callable[[], dict[str, Any]],
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "identity_required",
                "reason": "shared_context_identity_required",
            }
        if not self.state.get_policies().team_broker_enabled:
            return {
                "status": "disabled",
                "reason": "team_broker_disabled",
            }
        try:
            result = call()
        except HTTPError as exc:
            return {
                "status": (
                    "forbidden"
                    if exc.code in {401, 403}
                    else "conflict"
                    if exc.code in {400, 409}
                    else "central_error"
                ),
                "reason": http_error_reason(exc),
            }
        except (PermissionError, ValueError) as exc:
            return {
                "status": "invalid_request",
                "reason": str(exc),
            }
        except Exception as exc:
            return {
                "status": "central_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
            }
        self.audit.record(
            "artifact_command_control",
            identity.user_id,
            operation,
            "allow",
            str(result.get("status", result.get("terminal_status", "ok"))),
            payload={
                "command_id": str(result.get("command_id", "")),
                "status_cursor": int(result.get("status_cursor", 0) or 0),
            },
        )
        return result

    def list_pending_artifact_commands(
        self,
        cursor: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._artifact_control_call(
            "list_pending",
            lambda: self.team.list_pending_artifact_commands(
                cursor=int(cursor),
                limit=int(limit),
            ),
        )

    def list_artifact_reviews(
        self,
        cursor: int = 0,
        limit: int = 50,
    ) -> dict[str, Any]:
        return self._artifact_control_call(
            "list_reviews",
            lambda: self.team.list_artifact_reviews(
                cursor=int(cursor),
                limit=int(limit),
            ),
        )

    def resolve_artifact_review(
        self,
        command_id: str,
        decision: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        return self._artifact_control_call(
            f"review_{decision}",
            lambda: self.team.resolve_artifact_review(
                command_id,
                decision,
                int(expected_status_cursor),
            ),
        )

    def withdraw_artifact_command(
        self,
        command_id: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        return self._artifact_control_call(
            "withdraw",
            lambda: self.team.withdraw_artifact_command(
                command_id,
                int(expected_status_cursor),
            ),
        )

    def cancel_artifact_command(
        self,
        command_id: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        return self._artifact_control_call(
            "cancel",
            lambda: self.team.cancel_artifact_command(
                command_id,
                int(expected_status_cursor),
            ),
        )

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

        handoff_delivery: dict[str, Any] = {"status": "skipped"}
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
                handoff_delivery = run_stage(
                    "work_intent_handoffs", lambda: self._sync_work_handoffs(identity)
                )
                owner_purge = run_stage(
                    "owner_purge",
                    lambda: self._process_owner_purge_directives(identity),
                )
                sync = run_stage(
                    "governance_sync",
                    lambda: self.governance_sync.sync_once(identity),
                )
                owner_controls = {"status": "ok", "mode": "v4_md_playbooks"}
            else:
                owner_purge = {
                    "status": "authenticated_endpoint_required",
                    "registration": registration,
                }
                sync = dict(owner_purge)
                owner_controls = dict(owner_purge)
        # Owner deletion takes priority over low-frequency route maintenance.
        # A throttled (or slow) reconcile must never defer a pending purge ack.
        maintenance_budget_seconds = min(
            300.0,
            event_llm_time_budget_seconds("service_reconcile"),
        )
        maintenance_started = time.monotonic()
        maintenance_deadline = maintenance_started + maintenance_budget_seconds
        discovery_reserve_seconds = background_discovery_reserve_seconds(
            maintenance_budget_seconds
        )
        reconcile_reserve_seconds = (
            discovery_reserve_seconds
            * BACKGROUND_RECONCILE_RESERVE_FRACTION
        )
        durable_work_deadline = (
            maintenance_deadline - discovery_reserve_seconds
        )
        silence_deadline = maintenance_deadline - reconcile_reserve_seconds
        with llm_budget_scope(
            self.llm_budget,
            owner_user_id=identity.user_id,
            workspace_id="",
            event_action="service_reconcile",
            deadline_monotonic=maintenance_deadline,
        ):
            with llm_budget_scope(
                self.llm_budget,
                owner_user_id=identity.user_id,
                workspace_id="",
                event_action="service_reconcile",
                deadline_monotonic=durable_work_deadline,
            ):
                durable_work = run_stage(
                    "durable_route_work",
                    lambda: self._drain_due_route_work(
                        identity,
                        maintenance_deadline=durable_work_deadline,
                    ),
                )
            if time.monotonic() >= maintenance_deadline:
                silence = []
                silence_deferral_reason = "maintenance_deadline_exceeded"
                silence_maintenance_coverage = []
                reconcile = {
                    "status": "partial",
                    "reason": "maintenance_deadline_exceeded",
                    "trigger_name": "service_reconcile",
                    "results": [],
                    "deadline_deferred_workspace_ids": [
                        workspace.workspace_id
                        for workspace in self.state.list_workspaces()
                        if workspace.enabled
                    ],
                }
            else:
                if time.monotonic() >= silence_deadline:
                    silence = []
                    silence_deferral_reason = (
                        "silence_phase_deadline_reserved_for_service_reconcile"
                    )
                else:
                    with llm_budget_scope(
                        self.llm_budget,
                        owner_user_id=identity.user_id,
                        workspace_id="",
                        event_action="service_reconcile",
                        deadline_monotonic=silence_deadline,
                    ):
                        silence = run_stage(
                            "window_long_silence",
                            lambda: self._emit_long_silence_events(identity),
                        )
                    silence_deferral_reason = pop_active_llm_deferral()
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
        if (
            isinstance(durable_work, dict)
            and durable_work.get("status") == "partial"
        ):
            stage_failures.append(
                {
                    "status": "error",
                    "stage": "durable_route_work",
                    "reason": "durable_route_work_partial",
                    "retry_required": True,
                }
            )
        if isinstance(silence, list) and any(
            str(item.get("central_convergence_status", ""))
            not in {"", "converged", "not_configured"}
            for item in silence
        ):
            stage_failures.append(
                {
                    "status": "error",
                    "stage": "window_long_silence",
                    "reason": "central_convergence_partial_after_local_route",
                    "retry_required": True,
                }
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
        local_handbook_index = {"status": "ok", "mode": "v4_md_playbooks"}
        return {
            "status": "partial" if stage_failures else "ok",
            "durable_route_work": durable_work,
            "silence_events": silence,
            "silence_deferral_reason": silence_deferral_reason,
            "silence_maintenance_coverage": silence_maintenance_coverage,
            "reconcile": reconcile,
            "owner_purge": owner_purge,
            "owner_controls": owner_controls,
            "work_intent_handoffs": handoff_delivery,
            "governance_sync": sync,
            "conversation_retention": conversation_retention,
            "local_handbook_index": local_handbook_index,
            "stage_failures": stage_failures,
            "continuous_drain_recommended": bool(
                isinstance(durable_work, dict)
                and durable_work.get("continuous_drain_recommended", False)
            ),
            "next_due_at_epoch": (
                int(durable_work.get("next_due_at_epoch", 0) or 0)
                if isinstance(durable_work, dict)
                else 0
            ),
            "maintenance_time_budget": {
                "total_seconds": maintenance_budget_seconds,
                "durable_route_deadline_offset_seconds": (
                    maintenance_budget_seconds - discovery_reserve_seconds
                ),
                "downstream_event_reserve_seconds": (
                    discovery_reserve_seconds
                ),
                "service_reconcile_reserve_seconds": (
                    reconcile_reserve_seconds
                ),
                "durable_route_time_slice_seconds": (
                    DURABLE_ROUTE_TIME_SLICE_SECONDS
                ),
            },
            "completed_at": now_iso(),
        }

    def run_fast_artifact_sync_once(self) -> dict[str, Any]:
        """Converge Artifact receipts without running any Route or LLM work."""

        identity = self.state.get_identity()
        if identity is None:
            return {
                "status": "skipped",
                "reason": "identity_required",
                "contains_route_work": False,
                "contains_llm_work": False,
            }
        if isinstance(self.team, DisabledTeamClient):
            return {
                "status": "central_not_configured",
                "contains_route_work": False,
                "contains_llm_work": False,
            }
        registration: dict[str, Any] = {
            "status": "already_registered"
        }
        if not self._fast_sync_registered:
            registration = self._register_owner_endpoint(identity)
            if registration.get("status") != "ok":
                return {
                    "status": "central_unavailable",
                    "reason": str(
                        registration.get(
                            "reason",
                            "endpoint_registration_failed",
                        )
                    ),
                    "registration": registration,
                    "contains_route_work": False,
                    "contains_llm_work": False,
                }
            self._fast_sync_registered = True
        result = self.governance_sync.sync_artifacts_once(identity)
        if result.get("status") != "ok" and any(
            marker in str(result.get("reason", "")).casefold()
            for marker in (
                "authenticated_endpoint",
                "endpoint_credential",
                "unauthorized",
                "forbidden",
            )
        ):
            self._fast_sync_registered = False
        return {
            **result,
            "registration": registration,
            "contains_route_work": False,
            "contains_llm_work": False,
        }

    def _execute_durable_route(
        self,
        route: Any,
        identity: Identity,
        workspace: Any,
        policies: LocalPolicies,
        *,
        route_deadline: float,
        route_time_slice_seconds: float,
        provider_concurrency_limit: int,
        execution_guard: Callable[..., None],
        window_partition_aware: bool,
        excluded_origin_window_id_hashes: tuple[str, ...],
    ) -> dict[str, Any]:
        """Run one Route in its own budget context."""

        try:
            with llm_budget_scope(
                self.llm_budget,
                owner_user_id=identity.user_id,
                workspace_id=workspace.workspace_id,
                route_scope=route.route_scope,
                event_action="service_reconcile",
                deadline_monotonic=route_deadline,
                provider_concurrency_limit=provider_concurrency_limit,
            ), llm_route_scope(route.route_scope):
                execution_guard()
                if window_partition_aware:
                    result = route.drain_due_work(
                        identity,
                        workspace,
                        policies,
                        execution_guard=execution_guard,
                        excluded_origin_window_id_hashes=(
                            excluded_origin_window_id_hashes
                        ),
                    )
                else:
                    result = route.drain_due_work(
                        identity,
                        workspace,
                        policies,
                        execution_guard=execution_guard,
                    )
                route_deferral_reason = pop_active_llm_deferral()
            route_result = {
                **dict(result),
                "route_scope": route.route_scope,
                "workspace_id": workspace.workspace_id,
                "workspace_path": workspace.root_path,
                "provider_concurrency_limit": provider_concurrency_limit,
            }
            if route_deferral_reason:
                route_result["llm_deferral_reason"] = (
                    route_deferral_reason
                )
            return {"kind": "result", "result": route_result}
        except LLMDeadlineExceeded as exc:
            return {
                "kind": "result",
                "result": {
                    "status": "deferred",
                    "route_scope": route.route_scope,
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "reason": str(exc),
                    "failure_class": "deadline",
                    "retry_required": True,
                    "route_time_slice_seconds": route_time_slice_seconds,
                    "provider_concurrency_limit": provider_concurrency_limit,
                },
            }
        except LeaseLostError as exc:
            current = (
                self.window_activity.durable_detached_work_admission(
                    workspace.workspace_id
                )
                if window_partition_aware
                else self.window_activity.durable_work_admission(
                    workspace.workspace_id
                )
            )
            if window_partition_aware or not current["allowed"]:
                return {
                    "kind": "skipped",
                    "skipped": {
                        "workspace_id": workspace.workspace_id,
                        "workspace_path": workspace.root_path,
                        "route_scope": route.route_scope,
                        "reason": str(exc),
                        "background_admission": current,
                        "cancelled_during_execution": True,
                        "window_partition_aware": window_partition_aware,
                        "provider_concurrency_limit": (
                            provider_concurrency_limit
                        ),
                    },
                }
            return {
                "kind": "result",
                "result": {
                    "status": "error",
                    "route_scope": route.route_scope,
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "reason": f"{type(exc).__name__}:{exc}",
                    "retry_required": True,
                    "provider_concurrency_limit": provider_concurrency_limit,
                },
            }
        except Exception as exc:
            return {
                "kind": "result",
                "result": {
                    "status": "error",
                    "route_scope": route.route_scope,
                    "workspace_id": workspace.workspace_id,
                    "workspace_path": workspace.root_path,
                    "reason": f"{type(exc).__name__}:{exc}",
                    "retry_required": True,
                    "provider_concurrency_limit": provider_concurrency_limit,
                },
            }

    def _drain_due_route_work(
        self,
        identity: Identity,
        *,
        maintenance_deadline: float,
    ) -> dict[str, Any]:
        """Resume admitted durable work without synthesizing a Route event."""

        routes = self.route_registry.durable_work_routes()
        by_workspace_id = {
            workspace.workspace_id: workspace
            for workspace in self.state.list_workspaces()
            if workspace.enabled
        }
        ordered_ids = self.llm_budget.rotate_workspaces(
            "durable_route_work",
            list(by_workspace_id),
        )
        workspaces = [by_workspace_id[item] for item in ordered_ids]
        preparation = self._prepare_governance_prerequisites(
            identity,
            workspaces,
        )
        route_results: list[dict[str, Any]] = []
        skipped_workspaces: list[dict[str, Any]] = []
        deadline_deferred_workspace_ids: list[str] = []
        deadline_deferred_routes: list[dict[str, str]] = []
        route_order_by_workspace: dict[str, list[str]] = {}
        policies = self.state.get_policies()
        policy_baseline = to_plain(policies)

        for workspace_index, workspace in enumerate(workspaces):
            if time.monotonic() >= maintenance_deadline:
                deadline_deferred_workspace_ids = [
                    item.workspace_id for item in workspaces[workspace_index:]
                ]
                break
            route_by_scope = {route.route_scope: route for route in routes}
            ordered_route_scopes = self.llm_budget.rotate_fair_items(
                f"durable_route_work_routes:{workspace.workspace_id}",
                list(route_by_scope),
            )
            workspace_routes = [
                route_by_scope[route_scope]
                for route_scope in ordered_route_scopes
            ]
            route_order_by_workspace[workspace.workspace_id] = list(
                ordered_route_scopes
            )

            def make_route_guard(
                *,
                window_partition_aware: bool,
            ) -> Callable[..., None]:
                workspace_id = workspace.workspace_id

                def guard(origin_window_id_hash: str = "") -> None:
                    assert_llm_time_remaining()
                    if to_plain(self.state.get_policies()) != policy_baseline:
                        raise LeaseLostError(
                            "route_policy_changed_during_due_dispatch"
                        )
                    if window_partition_aware:
                        origin_window = str(origin_window_id_hash).strip()
                        current = (
                            self.window_activity.durable_work_admission(
                                workspace_id,
                                origin_window_id_hash=origin_window,
                            )
                            if origin_window
                            else self.window_activity.durable_detached_work_admission(
                                workspace_id
                            )
                        )
                    else:
                        current = self.window_activity.durable_work_admission(
                            workspace_id
                        )
                    if not current["allowed"]:
                        raise LeaseLostError(str(current["reason"]))

                return guard

            route_execution_context: dict[
                str,
                tuple[Callable[..., None], tuple[str, ...], bool],
            ] = {}
            runnable_routes: list[Any] = []
            for route in workspace_routes:
                window_partition_aware = bool(
                    getattr(route, "durable_window_partition_aware", False)
                )
                admission = (
                    self.window_activity.durable_detached_work_admission(
                        workspace.workspace_id
                    )
                    if window_partition_aware
                    else self.window_activity.durable_work_admission(
                        workspace.workspace_id
                    )
                )
                if not admission["allowed"]:
                    skipped_workspaces.append(
                        {
                            "workspace_id": workspace.workspace_id,
                            "workspace_path": workspace.root_path,
                            "route_scope": route.route_scope,
                            "reason": admission["reason"],
                            "background_admission": admission,
                            "window_partition_aware": (
                                window_partition_aware
                            ),
                        }
                    )
                    self.llm_budget.advance_fair_cursor(
                        (
                            "durable_route_work_routes:"
                            f"{workspace.workspace_id}"
                        ),
                        route.route_scope,
                    )
                    continue
                excluded_origins = (
                    tuple(
                        self.window_activity.blocked_origin_window_ids(
                            workspace.workspace_id
                        )
                    )
                    if window_partition_aware
                    else ()
                )
                route_execution_context[route.route_scope] = (
                    make_route_guard(
                        window_partition_aware=window_partition_aware
                    ),
                    excluded_origins,
                    window_partition_aware,
                )
                runnable_routes.append(route)

            run_concurrently = (
                len(runnable_routes) > 1
                and all(
                    bool(
                        getattr(route, "durable_concurrency_safe", False)
                    )
                    for route in runnable_routes
                )
            )
            # A concurrency-safe wave may occupy every endpoint Provider slot.
            # Keeping a separate, smaller worker limit makes the third long
            # Route wait behind a 240-second first wave even though Provider
            # capacity is still available.  The endpoint gate remains the
            # single global ceiling.
            max_wave_size = (
                endpoint_llm_concurrency() if run_concurrently else 1
            )
            pending_routes = list(runnable_routes)
            while pending_routes:
                if time.monotonic() >= maintenance_deadline:
                    deadline_deferred_routes.extend(
                        {
                            "workspace_id": workspace.workspace_id,
                            "route_scope": pending_route.route_scope,
                        }
                        for pending_route in pending_routes
                    )
                    break

                wave: list[tuple[Any, float]] = []
                while pending_routes and len(wave) < max_wave_size:
                    route = pending_routes.pop(0)
                    route_time_slice_seconds = (
                        route_durable_time_slice_seconds(route)
                    )
                    route_minimum_start_seconds = (
                        route_durable_minimum_start_seconds(route)
                    )
                    remaining_seconds = max(
                        0.0,
                        maintenance_deadline - time.monotonic(),
                    )
                    if remaining_seconds < route_minimum_start_seconds:
                        deadline_deferred_routes.append(
                            {
                                "workspace_id": workspace.workspace_id,
                                "route_scope": route.route_scope,
                                "reason": "insufficient_route_start_window",
                                "required_seconds": str(
                                    route_minimum_start_seconds
                                ),
                                "remaining_seconds": str(remaining_seconds),
                            }
                        )
                        continue
                    wave.append((route, route_time_slice_seconds))

                if not wave:
                    continue

                # A wave owns both its worker slots and a fair bounded share
                # of the endpoint provider slots.  Deadlines are created here, when
                # the wave can actually start, never while a Route is queued
                # behind earlier work.
                endpoint_slots = endpoint_llm_concurrency()
                base_provider_share, extra_provider_slots = divmod(
                    endpoint_slots,
                    len(wave),
                )
                provider_limit_by_scope = {
                    route.route_scope: max(
                        1,
                        base_provider_share
                        + (1 if index < extra_provider_slots else 0),
                    )
                    for index, (route, _route_slice) in enumerate(wave)
                }
                outcomes_by_scope: dict[str, dict[str, Any]] = {}
                if len(wave) > 1:
                    with ThreadPoolExecutor(
                        max_workers=len(wave),
                        thread_name_prefix="durable-route",
                    ) as executor:
                        future_by_scope = {}
                        for route, route_slice in wave:
                            (
                                route_guard,
                                excluded_origins,
                                window_partition_aware,
                            ) = route_execution_context[route.route_scope]
                            route_deadline = min(
                                maintenance_deadline,
                                time.monotonic() + route_slice,
                            )
                            future = executor.submit(
                                self._execute_durable_route,
                                route,
                                identity,
                                workspace,
                                policies,
                                route_deadline=route_deadline,
                                route_time_slice_seconds=route_slice,
                                provider_concurrency_limit=(
                                    provider_limit_by_scope[route.route_scope]
                                ),
                                execution_guard=route_guard,
                                window_partition_aware=(
                                    window_partition_aware
                                ),
                                excluded_origin_window_id_hashes=(
                                    excluded_origins
                                ),
                            )
                            future_by_scope[future] = route.route_scope
                        for future in as_completed(future_by_scope):
                            outcomes_by_scope[future_by_scope[future]] = (
                                future.result()
                            )
                else:
                    route, route_slice = wave[0]
                    (
                        route_guard,
                        excluded_origins,
                        window_partition_aware,
                    ) = route_execution_context[route.route_scope]
                    route_deadline = min(
                        maintenance_deadline,
                        time.monotonic() + route_slice,
                    )
                    outcomes_by_scope[route.route_scope] = (
                        self._execute_durable_route(
                            route,
                            identity,
                            workspace,
                            policies,
                            route_deadline=route_deadline,
                            route_time_slice_seconds=route_slice,
                            provider_concurrency_limit=(
                                provider_limit_by_scope[route.route_scope]
                            ),
                            execution_guard=route_guard,
                            window_partition_aware=(
                                window_partition_aware
                            ),
                            excluded_origin_window_id_hashes=(
                                excluded_origins
                            ),
                        )
                    )

                for route, _route_slice in wave:
                    outcome = outcomes_by_scope[route.route_scope]
                    if outcome["kind"] == "skipped":
                        skipped_workspaces.append(outcome["skipped"])
                    else:
                        route_results.append(outcome["result"])
                    self.llm_budget.advance_fair_cursor(
                        (
                            "durable_route_work_routes:"
                            f"{workspace.workspace_id}"
                        ),
                        route.route_scope,
                    )
            if time.monotonic() >= maintenance_deadline:
                deadline_deferred_workspace_ids = [
                    item.workspace_id
                    for item in workspaces[workspace_index + 1 :]
                ]
            self.llm_budget.advance_workspace_cursor(
                "durable_route_work",
                workspace.workspace_id,
            )
            if (
                deadline_deferred_workspace_ids
                or time.monotonic() >= maintenance_deadline
            ):
                break

        failed = [
            item
            for item in route_results
            if item.get("status") in {"error", "failed", "partial"}
            or int(item.get("failed_count", 0) or 0) > 0
        ]
        deferred = [
            item
            for item in route_results
            if item.get("status") == "deferred"
            or int(item.get("deferred_count", 0) or 0) > 0
            or route_result_has_deferred_work(item.get("deferred"))
        ]
        route_work_ran = bool(route_results)
        governance_sync = self._sync_after_route_execution(
            identity,
            central_ready=bool(preparation["central_ready"]),
            route_work_ran=route_work_ran,
        )
        central_convergence_status = central_route_convergence_status(
            team=self.team,
            registration=preparation["central_registration"],
            project_scopes=preparation["project_scopes"],
            scope_sync=preparation["scope_sync"],
            governance_sync=governance_sync,
            route_work_ran=route_work_ran,
        )
        central_complete = central_convergence_status in {
            "converged",
            "not_configured",
        }
        return {
            "status": (
                "partial"
                if failed
                or deferred
                or deadline_deferred_workspace_ids
                or deadline_deferred_routes
                or not central_complete
                else "ok"
            ),
            "routes_considered": [route.route_scope for route in routes],
            "route_order_by_workspace": route_order_by_workspace,
            "workspace_count": len(workspaces),
            "workspaces_attempted": len(
                {
                    str(item.get("workspace_id", ""))
                    for item in route_results
                    if item.get("workspace_id")
                }
            ),
            "route_results": route_results,
            "central_registration": preparation["central_registration"],
            "project_scopes": preparation["project_scopes"],
            "scope_sync": preparation["scope_sync"],
            "governance_sync": governance_sync,
            "central_convergence_status": central_convergence_status,
            "routes_failed_or_partial": len(failed),
            "routes_deferred": len(deferred),
            "skipped_workspaces": skipped_workspaces,
            "deadline_deferred_workspace_ids": (
                deadline_deferred_workspace_ids
            ),
            "deadline_deferred_routes": deadline_deferred_routes,
            "discovery_ran": False,
            "event_marker_written": False,
            "event_admission_used": False,
            "maintenance_deadline_seconds": min(
                300.0,
                event_llm_time_budget_seconds("service_reconcile"),
            ),
            "route_time_slice_seconds": DURABLE_ROUTE_TIME_SLICE_SECONDS,
            "durable_route_concurrency": endpoint_llm_concurrency(),
            "workspace_route_cursor_persisted": True,
            "continuous_drain_recommended": bool(
                deadline_deferred_workspace_ids
                or deadline_deferred_routes
                or any(
                    bool(item.get("runnable_backlog", False))
                    for item in route_results
                )
            ),
            "next_due_at_epoch": earliest_route_due_epoch(route_results),
        }

    def _run_conversation_retention_once(self) -> dict[str, Any]:
        return {
            "status": "ok",
            "inbox": self.conversation_inbox.prune_expired(),
            "queued_projections": (
                self.conversation_runtime.prune_expired_projection_payloads()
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
        del identity
        return {"status": "ok", "items": [], "mode": "v4_md_playbooks"}

    def _emit_long_silence_events(self, identity: Identity) -> list[dict[str, Any]]:
        threshold = background_silence_threshold_seconds()
        repeat_interval = background_silence_repeat_interval_seconds(threshold)
        results: list[dict[str, Any]] = []
        preparations: dict[str, dict[str, Any]] = {}
        route_workspaces: set[str] = set()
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
            admission = self.window_activity.begin_silence_dispatch(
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
                    self.window_activity.finish_silence_dispatch(
                        admission["authority"],
                        success=True,
                        now_epoch=int(time.time()),
                    )
                continue
            preparation = preparations.get(workspace.workspace_id)
            if preparation is None:
                preparation = self._prepare_governance_prerequisites(
                    identity,
                    [workspace],
                )
                preparations[workspace.workspace_id] = preparation
            if admission.get("status") != "claimed":
                continue
            producer_authority: ProducerExecutionAuthority = admission[
                "authority"
            ]
            renew_silence = lambda: (
                self.window_activity.renew_silence_dispatch(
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
                    def assert_silence(
                        *,
                        origin_window_id_hash: str = "",
                    ) -> None:
                        assert_llm_time_remaining()
                        if (
                            origin_window_id_hash
                            and origin_window_id_hash
                            != str(claim["window_id_hash"])
                        ):
                            raise LeaseLostError(
                                "window_silence_origin_mismatch"
                            )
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
                            "window_identity_reliable": True,
                            "window_episode_id": str(
                                claim["window_episode_id"]
                            ),
                            "inbox_ref_id": str(claim["inbox_ref_id"]),
                            "inbox_high_watermark": int(
                                claim["inbox_high_watermark"]
                            ),
                            "conversation_slice_available": bool(
                                claim["conversation_slice_available"]
                            ),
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
                    if result.get("route_results"):
                        route_workspaces.add(workspace.workspace_id)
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
            claim_status = self.window_activity.finish_silence_dispatch(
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
        convergence_by_workspace: dict[str, dict[str, Any]] = {}
        for workspace_id in sorted(route_workspaces):
            preparation = preparations[workspace_id]
            governance_sync = self._sync_after_route_execution(
                identity,
                central_ready=bool(preparation["central_ready"]),
                route_work_ran=True,
            )
            convergence = central_route_convergence_status(
                team=self.team,
                registration=preparation["central_registration"],
                project_scopes=preparation["project_scopes"],
                scope_sync=preparation["scope_sync"],
                governance_sync=governance_sync,
            )
            convergence_by_workspace[workspace_id] = {
                "governance_prerequisites": preparation,
                "governance_sync": governance_sync,
                "central_convergence_status": convergence,
                "capability_mode": (
                    "team"
                    if convergence == "converged"
                    else "local_only"
                    if convergence == "not_configured"
                    else "team_degraded"
                ),
            }
        for item in results:
            item.update(
                convergence_by_workspace.get(
                    str(item.get("workspace_id", "")),
                    {},
                )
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
        target_route_scopes: frozenset[str] | None = None,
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
        workspaces = self._trigger_target_workspaces(workspace_path, all_workspaces=all_workspaces)
        preparation = self._prepare_governance_prerequisites(
            identity,
            workspaces,
        )
        registration = preparation["central_registration"]
        scope_sync = preparation["scope_sync"]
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
        quota_deferred_workspace_ids: list[str] = []
        deadline_deferred_workspace_ids: list[str] = []
        llm_quota_exhausted_reason = ""
        llm_deadline_exceeded_reason = ""
        workspace_quota_exhaustions: list[dict[str, str]] = []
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
                    llm_deadline_exceeded_reason = (
                        "maintenance_llm_deadline_exceeded"
                    )
                    deadline_deferred_workspace_ids = [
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
                            target_route_scopes=target_route_scopes,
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
                exhaustion = pop_active_llm_deferral()
                if exhaustion.startswith("endpoint_"):
                    llm_quota_exhausted_reason = exhaustion
                    quota_deferred_workspace_ids = [
                        item.workspace_id for item in workspaces[index + 1 :]
                    ]
                    break
                if exhaustion.startswith("maintenance_"):
                    llm_deadline_exceeded_reason = exhaustion
                    deadline_deferred_workspace_ids = [
                        item.workspace_id for item in workspaces[index + 1 :]
                    ]
                    break
                if exhaustion.startswith("workspace_"):
                    workspace_quota_exhaustions.append(
                        {
                            "workspace_id": workspace.workspace_id,
                            "reason": exhaustion,
                        }
                    )
        executed_count = sum(int(item.get("dispatch_result", {}).get("routes_executed", 0) or 0) for item in results if item.get("status") == "ok")
        skipped = [item for item in results if item.get("status") == "skipped"]
        failed = [
            item
            for item in results
            if item.get("status") == "error"
            or item.get("dispatch_result", {}).get("status") == "partial"
        ]
        route_work_ran = any(
            bool(
                item.get("dispatch_result", {}).get("route_results", [])
            )
            for item in results
        )
        governance_sync = self._sync_after_route_execution(
            identity,
            central_ready=bool(preparation["central_ready"]),
            route_work_ran=route_work_ran,
        )
        central_convergence_status = central_route_convergence_status(
            team=self.team,
            registration=preparation["central_registration"],
            project_scopes=preparation["project_scopes"],
            scope_sync=scope_sync,
            governance_sync=governance_sync,
            route_work_ran=route_work_ran,
        )
        central_complete = central_convergence_status in {
            "converged",
            "not_configured",
        }
        local_handbook_index = self._maintain_local_user_handbook(
            identity.user_id
        )
        return {
            "status": (
                "partial"
                if failed
                or quota_deferred_workspace_ids
                or deadline_deferred_workspace_ids
                or not central_complete
                else "ok"
            ),
            "trigger_name": trigger,
            "description": config["description"],
            "all_workspaces": all_workspaces,
            "workspace_count": len(workspaces),
            "workspaces_attempted": len(results),
            "workspaces_quota_deferred": len(
                quota_deferred_workspace_ids
            ),
            "quota_deferred_workspace_ids": quota_deferred_workspace_ids,
            "workspaces_deadline_deferred": len(
                deadline_deferred_workspace_ids
            ),
            "deadline_deferred_workspace_ids": (
                deadline_deferred_workspace_ids
            ),
            "llm_quota_exhausted_reason": llm_quota_exhausted_reason,
            "llm_deadline_exceeded_reason": llm_deadline_exceeded_reason,
            "workspace_quota_exhaustions": workspace_quota_exhaustions,
            "routes_executed": executed_count,
            "routes_skipped": len(skipped),
            "workspaces_failed": len(failed),
            "scope_sync": scope_sync,
            "central_registration": registration,
            "project_scopes": preparation[
                "project_scopes"
            ],
            "governance_sync": governance_sync,
            "central_convergence_status": central_convergence_status,
            "capability_mode": (
                "team"
                if central_convergence_status == "converged"
                else "local_only"
                if central_convergence_status == "not_configured"
                else "team_degraded"
            ),
            "local_handbook_index": local_handbook_index,
            "target_route_scopes": (
                sorted(target_route_scopes)
                if target_route_scopes is not None
                else []
            ),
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
        target_route_scopes: frozenset[str] | None = None,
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
                target_route_scopes=target_route_scopes,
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
                    target_route_scopes=target_route_scopes,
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

    def _register_owner_endpoint(
        self,
        identity: Identity,
        *,
        confirm_shared_user_id: bool = False,
    ) -> dict[str, Any]:
        extra_kwargs: dict[str, Any] = (
            {"confirm_shared_user_id": True} if confirm_shared_user_id else {}
        )
        registration = self.team.register_owner_endpoint(
            identity.local_device_id,
            identity.user_id,
            team_id=identity.team_id,
            status="online",
            url=self.owner_endpoint_url,
            token=self.owner_endpoint_token,
            **extra_kwargs,
        )
        if registration.get("status") != "ok":
            return registration
        canonical_uid = str(registration.get("canonical_user_id") or "").strip()
        if canonical_uid and canonical_uid != identity.user_id:
            try:
                identity = self.state.rename_local_identity(identity.user_id, canonical_uid)
                self.refresh_identity_binding()
                self._member_profile_synced = None
            except Exception:
                pass
        profile_sync = None
        profile = (identity.display_name, identity.job_title)
        if (
            isinstance(self.team, HttpTeamBrokerClient)
            and self.state.get_policies().team_broker_enabled
            and any(profile)
            and profile != self._member_profile_synced
        ):
            profile_fields = {
                name: value for name, value in zip(("display_name", "job_title"), profile)
                if value
            }
            try:
                profile_result = self.team.register_member_profile(**profile_fields)
            except (OSError, ValueError, RequestBudgetExceeded):
                profile_result = {}
            profile_sync = profile_result.get("status") == "ok"
            if profile_sync:
                self._member_profile_synced = profile
        try:
            permission = self.team.set_user_distillation_route_permission(
                bool(self.state.get_policies().distill_enabled)
            )
        except Exception as exc:
            permission = {
                "status": "central_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
            }
        return {
            **registration,
            "user_distillation_route_permission": permission,
            **({"member_profile_sync": "synced" if profile_sync else "pending"}
               if profile_sync is not None else {}),
        }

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
        return self._recommend_context_resources(
            query=query,
            scope=scope,
            workspace_path=workspace_path,
            limit=limit,
            rerank="auto",
        )

    def recommend_context_resources_for_assist(
        self,
        query: str = "",
        scope: str = "all",
        workspace_path: str = ".",
        limit: int = 10,
    ) -> dict[str, Any]:
        """Bounded deterministic recall for the latency-sensitive Assist gate."""

        return self._recommend_context_resources(
            query=query,
            scope=scope,
            workspace_path=workspace_path,
            limit=limit,
            rerank="off",
            prefer_canonical_artifacts=True,
        )

    def resolve_design_subjects_for_assist(
        self,
        *,
        subjects: tuple[str, ...],
        workspace_path: str,
        reference_selectors: tuple[dict[str, Any], ...] = (),
    ) -> dict[str, Any]:
        selected = validate_design_subject_resolution_request(
            {
                "schema": DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA,
                "subjects": list(subjects),
            }
        )
        identity = self.state.get_identity()
        if identity is None:
            return design_subject_unavailable_response(
                selected,
                reason="design_subject_identity_required",
                retryable=False,
            )
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(
                    identity.user_id,
                    "recommend",
                    "assist_design_subject_resolution",
                    workspace_path=workspace_path,
                    payload={
                        "subject_count": len(selected),
                        "subject_fingerprint": sha256_text(
                            json.dumps(
                                list(selected),
                                ensure_ascii=False,
                                separators=(",", ":"),
                            )
                        ),
                    },
                ),
                identity=identity,
                workspace=workspace,
            )
        except PolicyError as exc:
            return design_subject_unavailable_response(
                selected,
                reason=f"design_subject_policy_denied:{type(exc).__name__}",
                retryable=False,
            )
        if reference_selectors:
            reference_scope, reference_error = self._design_reference_workspace(
                selected, reference_selectors, identity, workspace
            )
            if reference_error:
                return design_subject_unavailable_response(
                    selected, reason=reference_error, retryable=False
                )
            if reference_scope is not None:
                workspace = reference_scope
        result = self.team.resolve_design_subjects(
            identity,
            workspace,
            subjects=selected,
        )
        try:
            validated = validate_design_subject_resolution_response(
                result,
                expected_subjects=selected,
            )
        except (TypeError, ValueError):
            validated = design_subject_unavailable_response(
                selected,
                reason="design_subject_resolution_invalid_response",
                retryable=True,
            )
        self.audit.record(
            "resolve_design_subjects",
            identity.user_id,
            "recommend",
            "allow" if validated["status"] == "ok" else "deny",
            str(validated.get("reason", "")),
            payload={
                "subject_count": len(selected),
                "unique_count": sum(
                    1
                    for item in validated["frontiers"]
                    if item["status"] == "unique"
                ),
                "partial_count": sum(
                    1
                    for item in validated["frontiers"]
                    if item["status"] == "partial"
                ),
            },
        )
        return validated

    def _design_reference_workspace(
        self,
        subjects: tuple[str, ...],
        selectors: tuple[dict[str, Any], ...],
        identity: Identity,
        workspace: Any,
    ) -> tuple[WorkspaceRecord | None, str]:
        from ..contracts.design_subject_resolution import normalize_design_subject_identity

        required = {normalize_design_subject_identity(item) for item in subjects}
        scopes: dict[str, set[str]] = {item: set() for item in required}
        for selector in selectors[:32]:
            resource, error, selected = self._resolve_selected_resource(
                str(selector.get("resource_id", "")),
                identity=identity, workspace=workspace, exact_selector=selector,
            )
            if error is not None or resource is None or selected is None:
                return None, "design_subject_reference_selector_unavailable"
            if resource.resource_type not in {"design_artifact", "design_evolution"}:
                continue
            metadata = resource.source.metadata
            names = {
                normalize_design_subject_identity(item)
                for item in (
                    metadata.get("canonical_name", ""),
                    metadata.get("design_object_key", ""),
                    *metadata.get("object_aliases", []),
                )
                if isinstance(item, str) and item.strip()
            }
            for name in names.intersection(required):
                scopes[name].add(str(selected.get("scope_ref", "")))
        if not any(scopes.values()):
            return None, ""
        source_scopes = set().union(*scopes.values())
        if len(source_scopes) != 1:
            return None, "design_subject_reference_scope_ambiguous"
        scope_ref = next(iter(source_scopes))
        scope = self.scope_directory.get_governed_scope(scope_ref)
        if scope is None or scope.scope_type != "project" or scope.lifecycle_status != "active":
            return None, "design_subject_reference_scope_unavailable"
        workspace_ids = sorted({
            item.removeprefix("workspace:")
            for item in scope.identity_fact_refs
            if item.startswith("workspace:") and item.removeprefix("workspace:")
        })
        if not workspace_ids:
            return None, "design_subject_reference_workspace_unavailable"
        return WorkspaceRecord(
            workspace_id=workspace_ids[0], root_path="", display_name=scope.subject_id
        ), ""

    def _recommend_context_resources(
        self,
        *,
        query: str,
        scope: str,
        workspace_path: str,
        limit: int,
        rerank: str,
        prefer_canonical_artifacts: bool = False,
    ) -> dict[str, Any]:
        query_contract = validate_search_query(query)
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(query=query, workspace_path=workspace_path)
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        try:
            PolicyGate(self.state.get_policies()).require(
                ContextEvent(
                    identity.user_id,
                    "recommend",
                    "local_sidecar",
                    workspace_path=workspace_path,
                    payload={
                        **query_contract.audit_fields(),
                        "scope": scope,
                    },
                ),
                identity=identity,
                workspace=workspace,
            )
        except PolicyError as exc:
            return {"status": "forbidden", "reason": str(exc), "resources": []}
        local = self.state.list_resources_for_access(identity, workspace)
        local_candidates = self.recommender.recommend(local, identity, workspace, query=query, scope=scope, limit=limit)
        central_result, cache_status = self._central_search_resources(
            identity,
            workspace,
            query=query,
            scope=scope,
            limit=max(limit * 2, limit),
            rerank=rerank,
        )
        candidates = merge_candidate_payloads(
            local_candidates,
            central_result.get("resources", []),
            limit,
            local_artifact_registry=self.local_artifact_registry,
            local_generated_repository=self.local_generated_assets,
            prefer_canonical_artifacts=prefer_canonical_artifacts,
        )
        central_search = {
            "status": central_result.get("status", ""),
            "reason": central_result.get("reason", ""),
            "retryable": bool(central_result.get("retryable", False)),
            "partial_reasons": list(
                central_result.get("partial_reasons", [])
            ),
            "catalog_version": central_result.get("catalog_version", ""),
            "permission_version": central_result.get("permission_version", ""),
            "design_evolution_judgment": dict(
                central_result.get("design_evolution_judgment", {})
            ),
        }
        if isinstance(central_result.get("source_statistics"), Mapping):
            central_search["source_statistics"] = dict(
                central_result["source_statistics"]
            )
            central_search["truncated"] = bool(
                central_result.get("truncated", False)
            )
        central_status = str(central_result.get("status", ""))
        overall_status = "ok" if central_status == "ok" else "partial"
        self.audit.record(
            "recommend",
            identity.user_id,
            "recommend",
            "allow",
            "returned_candidates",
            payload={
                "count": len(candidates),
                **query_contract.audit_fields(),
            },
        )
        return {
            "status": overall_status,
            "reason": (
                ""
                if overall_status == "ok"
                else str(
                    central_result.get("reason")
                    or central_status
                    or "central_search_partial"
                )
            ),
            "retryable": bool(central_result.get("retryable", False)),
            "partial_reasons": list(
                central_result.get("partial_reasons", [])
            ),
            "resources": candidates,
            "resource_source": "central_search_index",
            "search_engine": central_result.get("search_engine", "central_index"),
            "query_plan": central_result.get("query_plan", {}),
            "does_not_return_raw_text": True,
            "central_search_cache": cache_status,
            "central_search": central_search,
            "design_evolution_judgment": dict(
                central_result.get("design_evolution_judgment", {})
            ),
            "requires_user_confirmation": False,
            "next_step_hint": "按任务需要选择候选资源并调用 get_context_pack；不需要走人工审核。",
        }

    def list_context_resources(self, **kwargs: Any) -> dict[str, Any]:
        return self.recommend_context_resources(**kwargs)

    def get_public_project_work_context(
        self,
        workspace_path: str = ".",
        *,
        query: str | None = None,
        limit: int | None = None,
        filters: Mapping[str, Any] | None = None,
        cursor: Mapping[str, Any] | None = None,
        include_authorized_source_handles: bool = False,
    ) -> dict[str, Any]:
        result = self._request_public_project_work(
            workspace_path,
            query=query,
            limit=limit,
            filters=filters,
            cursor=cursor,
            operation="context",
        )
        if include_authorized_source_handles:
            return self._attach_assist_progress_source_handles(
                result,
                workspace_path=workspace_path,
            )
        return result

    def _attach_assist_progress_source_handles(
        self,
        result: Mapping[str, Any],
        *,
        workspace_path: str,
    ) -> dict[str, Any]:
        response = dict(result)
        if str(response.get("status", "")) not in {"ok", "partial"}:
            return response
        project = response.get("project")
        if not isinstance(project, Mapping):
            return response
        project_id = str(project.get("project_id", ""))
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        if workspace is None or not workspace.enabled or not project_id:
            return response
        values = response.get("relevant_work_items")
        if not isinstance(values, list):
            return response
        attached: list[dict[str, Any]] = []
        attached_count = 0
        for raw in values:
            if not isinstance(raw, Mapping):
                continue
            item = dict(raw)
            selector = item.get("exact_selector")
            if not isinstance(selector, Mapping):
                attached.append(item)
                continue
            try:
                handle = self.assist_catalog_source_issuer.issue_progress_item_from_context(
                    workspace_id=workspace.workspace_id,
                    project_id=project_id,
                    project_context=response,
                    exact_selector=selector,
                )
                item["authorized_source_handle"] = handle.to_dict()
                item["authorized_source_handle_status"] = "ready"
                attached_count += 1
            except Exception as exc:
                item["authorized_source_handle_status"] = "unavailable"
                item["authorized_source_handle_reason"] = (
                    _assist_catalog_composer_failure(
                        "request_rejected", exc
                    )["reason"]
                )
            attached.append(item)
        response["relevant_work_items"] = attached
        response["authorized_source_handle_count"] = attached_count
        response["authorized_source_handles_are_composer_only"] = True
        return response

    def query_public_project_work_delta(
        self,
        workspace_path: str = ".",
        *,
        query: str,
        focus_workstream_ids: tuple[str, ...],
        focus_feature_ids: tuple[str, ...],
        focus_work_package_ids: tuple[str, ...],
        known_work_view_token: Mapping[str, Any] | None,
        max_total_items: int,
        result_extent: str,
        page_size: int = 3,
        continuation: Mapping[str, Any] | None = None,
        analysis_kind: str = "none",
        baseline_mode: str,
    ) -> dict[str, Any]:
        """Internal conditional query used only by the Assist consumption port."""

        return self._request_public_project_work(
            workspace_path,
            query=query,
            max_total_items=max_total_items,
            operation="context",
            assist_delta=True,
            assist_focus_workstream_ids=focus_workstream_ids,
            assist_focus_feature_ids=focus_feature_ids,
            assist_focus_work_package_ids=focus_work_package_ids,
            known_work_view_token=known_work_view_token,
            assist_page_size=page_size,
            assist_continuation=continuation,
            assist_analysis_kind=analysis_kind,
            assist_result_extent=result_extent,
            assist_baseline_mode=baseline_mode,
        )

    def _request_public_project_work(
        self,
        workspace_path: str,
        *,
        query: str | None = None,
        limit: int | None = None,
        filters: Mapping[str, Any] | None = None,
        cursor: Mapping[str, Any] | None = None,
        operation: str,
        selector: Mapping[str, Any] | None = None,
        start_line: int | None = None,
        line_count: int | None = None,
        assist_delta: bool = False,
        assist_focus_workstream_ids: tuple[str, ...] = (),
        assist_focus_feature_ids: tuple[str, ...] = (),
        assist_focus_work_package_ids: tuple[str, ...] = (),
        known_work_view_token: Mapping[str, Any] | None = None,
        assist_page_size: int = 3,
        assist_continuation: Mapping[str, Any] | None = None,
        assist_analysis_kind: str = "none",
        assist_result_extent: str = "bounded",
        assist_baseline_mode: str = "establish",
        max_total_items: int | None = None,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        policies = self.state.get_policies()
        if not policies.team_broker_enabled:
            return {
                "status": "disabled",
                "reason": "team_broker_disabled",
            }
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        if workspace is None or not workspace.enabled:
            return {
                "status": "workspace_not_enabled",
                "workspace_path": workspace_path,
            }
        if isinstance(self.team, DisabledTeamClient):
            return {
                "status": "central_not_configured",
                "reason": "central_broker_url_required",
            }
        registration = self._register_owner_endpoint(identity)
        if registration.get("status") != "ok":
            return registration
        workspace_repo = repo_fingerprint_for_path(Path(workspace.root_path))
        try:
            team_projects = self.team.list_projects()
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "workspace_id": workspace.workspace_id,
            }
        projects = [
            item
            for item in team_projects
            if item.governance_state == "public"
            and item.status == "active"
            and workspace_matches_project(workspace, workspace_repo, item)
        ]
        if not projects:
            return {
                "status": "not_public_project",
                "reason": "workspace_public_project_not_found",
                "workspace_id": workspace.workspace_id,
            }
        if len(projects) > 1:
            return {
                "status": "ambiguous_project_binding",
                "reason": "multiple_active_public_projects_match_workspace",
                "workspace_id": workspace.workspace_id,
            }
        project = projects[0]
        exact_selector = (
            validate_public_project_work_selector(
                selector,
                expected_project_id=project.project_id,
            )
            if selector is not None
            else None
        )
        exact_filters = validate_public_project_work_filters(filters)
        query_cursor = (
            validate_public_project_work_query_cursor(cursor)
            if cursor is not None
            else None
        )
        if assist_delta:
            if (
                exact_selector is not None
                or filters is not None
                or query_cursor is not None
            ):
                raise ValueError(
                    "assist_public_project_work_delta_context_only"
                )
            if operation != "context":
                raise ValueError(
                    "assist_public_project_work_delta_operation_invalid"
                )
            if query is None or not isinstance(query, str):
                raise ValueError(
                    "assist_public_project_work_delta_query_string_required"
                )
            if (
                isinstance(max_total_items, bool)
                or not isinstance(max_total_items, int)
                or not 1 <= max_total_items <= 256
                or (
                    assist_result_extent == "bounded"
                    and max_total_items > 16
                )
            ):
                raise ValueError(
                    "assist_public_project_work_delta_max_total_items_range_invalid"
                )
            if assist_result_extent not in {"bounded", "exhaustive"}:
                raise ValueError(
                    "assist_public_project_work_delta_result_extent_invalid"
                )
            if (
                isinstance(assist_page_size, bool)
                or not isinstance(assist_page_size, int)
                or not 1 <= assist_page_size <= 3
            ):
                raise ValueError(
                    "assist_public_project_work_delta_page_size_range_invalid"
                )
            focus_values: dict[str, list[str]] = {}
            for field, raw_values in (
                ("workstream_ids", assist_focus_workstream_ids),
                ("feature_ids", assist_focus_feature_ids),
                ("work_package_ids", assist_focus_work_package_ids),
            ):
                if len(raw_values) > 64:
                    raise ValueError(
                        "assist_public_project_work_delta_focus_too_many_items"
                    )
                singular = field.removesuffix("s")
                selected: list[str] = []
                for item in raw_values:
                    validated = validate_public_project_work_filters(
                        {singular: item}
                    )[singular]
                    if validated in selected:
                        raise ValueError(
                            "assist_public_project_work_delta_focus_duplicate"
                        )
                    selected.append(validated)
                focus_values[field] = selected
            if known_work_view_token is not None and not isinstance(
                known_work_view_token, Mapping
            ):
                raise ValueError(
                    "assist_public_project_work_delta_token_object_required"
                )
            if assist_continuation is not None and not isinstance(
                assist_continuation, Mapping
            ):
                raise ValueError(
                    "assist_public_project_work_delta_continuation_object_required"
                )
            if assist_analysis_kind not in {"none", "priority_entry"}:
                raise ValueError(
                    "assist_public_project_work_delta_analysis_kind_invalid"
                )
            if assist_baseline_mode not in {"establish", "recheck"}:
                raise ValueError(
                    "assist_public_project_work_delta_baseline_mode_invalid"
                )
            if assist_baseline_mode == "establish" and (
                known_work_view_token is not None
                or assist_continuation is not None
            ):
                raise ValueError(
                    "assist_public_project_work_delta_establish_state_invalid"
                )
            if (
                assist_baseline_mode == "recheck"
                and known_work_view_token is None
            ):
                raise ValueError(
                    "assist_public_project_work_delta_recheck_token_required"
                )
            request_payload = {
                "schema_version": (
                    ASSIST_PUBLIC_PROJECT_WORK_DELTA_REQUEST_SCHEMA
                ),
                "project_id": project.project_id,
                "query": query,
                "max_total_items": max_total_items,
                "result_extent": assist_result_extent,
                "page_size": assist_page_size,
                "focus": focus_values,
                "known_work_view_token": (
                    dict(known_work_view_token)
                    if known_work_view_token is not None
                    else None
                ),
                "continuation": (
                    dict(assist_continuation)
                    if assist_continuation is not None
                    else None
                ),
                "analysis_kind": assist_analysis_kind,
                "baseline_mode": assist_baseline_mode,
            }
            try:
                return self.team.query_public_project_work_assist_delta(
                    request_payload
                )
            except HTTPError as exc:
                error = http_error_details(exc)
                return {
                    "status": (
                        error["status"]
                        if int(exc.code) == 409
                        and error["status"] in {"stale", "conflict"}
                        else "request_rejected"
                    ),
                    "reason": error["reason"],
                    "project_id": project.project_id,
                }
            except Exception as exc:
                return {
                    "status": "broker_unavailable",
                    "reason": f"{type(exc).__name__}:{exc}",
                    "project_id": project.project_id,
                }
        if exact_selector is not None and filters is not None:
            raise ValueError(
                "public_project_work_exact_read_filters_forbidden"
            )
        read_operation = str(operation)
        request_payload: dict[str, Any] = {
            "project_id": project.project_id,
            "operation": read_operation,
        }
        if exact_selector is None:
            if read_operation != "context":
                raise ValueError(
                    "public_project_work_context_operation_requires_selector"
                )
            if start_line is not None or line_count is not None:
                raise ValueError(
                    "public_project_work_context_read_parameters_require_selector"
                )
            if query is not None:
                if not isinstance(query, str):
                    raise ValueError(
                        "public_project_work_context_query_string_required"
                    )
                request_payload["query"] = query
            selected_limit = 20 if limit is None else limit
            if (
                isinstance(selected_limit, bool)
                or not isinstance(selected_limit, int)
                or not 1 <= selected_limit <= 20
            ):
                raise ValueError(
                    "public_project_work_context_limit_range_invalid"
                )
            request_payload["limit"] = selected_limit
            if filters is not None:
                request_payload["filters"] = exact_filters
            if query_cursor is not None:
                request_payload["cursor"] = query_cursor
        else:
            if query_cursor is not None:
                raise ValueError(
                    "public_project_work_exact_read_cursor_forbidden"
                )
            if limit is not None:
                raise ValueError(
                    "public_project_work_exact_read_limit_forbidden"
                )
            kind = str(exact_selector["object_kind"])
            note_available = kind == "work_package" and int(
                exact_selector["note_revision"]
            ) > 0
            allowed_operations = (
                {"summary", "search", "line_range", "full_text"}
                if kind == "catalog" or note_available
                else {"summary"}
            )
            if read_operation not in allowed_operations:
                raise ValueError(
                    f"public_project_work_{kind}_read_operation_invalid"
                )
            request_payload["selector"] = exact_selector
            if read_operation == "search":
                if not isinstance(query, str) or not query.strip():
                    raise ValueError(
                        "public_project_work_exact_search_query_required"
                    )
                request_payload["query"] = query
            elif query not in {None, ""}:
                raise ValueError(
                    "public_project_work_exact_read_query_forbidden"
                )
            start_line_allowed = (
                kind == "catalog"
                and read_operation in {"search", "line_range", "full_text"}
            ) or (note_available and read_operation == "line_range")
            if start_line is not None:
                if not start_line_allowed:
                    raise ValueError(
                        "public_project_work_exact_read_start_line_forbidden"
                    )
                if (
                    isinstance(start_line, bool)
                    or not isinstance(start_line, int)
                    or start_line < 1
                ):
                    raise ValueError(
                        "public_project_work_context_start_line_positive_required"
                    )
                request_payload["start_line"] = start_line
            line_count_allowed = (
                kind == "catalog"
                and read_operation in {"search", "line_range", "full_text"}
            ) or (
                note_available
                and read_operation in {"summary", "search", "line_range"}
            )
            if line_count is not None:
                maximum = 100 if kind == "catalog" else 400
                if not line_count_allowed:
                    raise ValueError(
                        "public_project_work_exact_read_line_count_forbidden"
                    )
                if (
                    isinstance(line_count, bool)
                    or not isinstance(line_count, int)
                    or not 1 <= line_count <= maximum
                ):
                    raise ValueError(
                        "public_project_work_context_line_count_range_invalid"
                    )
                request_payload["line_count"] = line_count
        try:
            return self.team.public_project_work_context(request_payload)
        except HTTPError as exc:
            error = http_error_details(exc)
            return {
                "status": (
                    error["status"]
                    if int(exc.code) == 409
                    and error["status"] in {"stale", "conflict"}
                    else "request_rejected"
                ),
                "reason": error["reason"],
                "project_id": project.project_id,
            }
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "project_id": project.project_id,
            }

    def read_public_project_work_item(
        self,
        selector: Mapping[str, Any],
        workspace_path: str = ".",
        *,
        operation: str = "summary",
        query: str | None = None,
        start_line: int | None = None,
        line_count: int | None = None,
    ) -> dict[str, Any]:
        return self._request_public_project_work(
            workspace_path,
            selector=selector,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
        )

    def apply_public_project_work_catalog(
        self,
        *,
        workspace_path: str = ".",
        expected_catalog_revision: int,
        confirmed_by_user: bool,
        dry_run: bool = False,
        workstream_creates: list[Mapping[str, Any]] | None = None,
        workstream_updates: list[Mapping[str, Any]] | None = None,
        feature_creates: list[Mapping[str, Any]] | None = None,
        feature_updates: list[Mapping[str, Any]] | None = None,
        work_package_creates: list[Mapping[str, Any]] | None = None,
        work_package_updates: list[Mapping[str, Any]] | None = None,
        proposal_acceptances: list[str] | None = None,
        proposal_rejections: list[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if not dry_run and not confirmed_by_user:
            return {
                "status": "confirmation_required",
                "reason": "catalog_transaction_user_confirmation_required",
                "allowed_next_actions": ["ask_user_confirmation"],
            }
        command_context = self._public_project_work_command_context(
            workspace_path, require_explicit_write=True
        )
        if command_context.get("status") not in {"ok", "partial"}:
            return command_context
        identity = self.state.get_identity()
        assert identity is not None
        project = dict(command_context["project"])
        business_request = {
            "expected_catalog_revision": int(expected_catalog_revision),
            "workstream_creates": [
                dict(item) for item in (workstream_creates or [])
            ],
            "workstream_updates": [
                dict(item) for item in (workstream_updates or [])
            ],
            "feature_creates": [dict(item) for item in (feature_creates or [])],
            "feature_updates": [dict(item) for item in (feature_updates or [])],
            "work_package_creates": [
                dict(item) for item in (work_package_creates or [])
            ],
            "work_package_updates": [
                dict(item) for item in (work_package_updates or [])
            ],
            "proposal_acceptances": [
                str(item) for item in (proposal_acceptances or [])
            ],
            "proposal_rejections": [
                dict(item) for item in (proposal_rejections or [])
            ],
        }
        try:
            compiled = _compile_progress_catalog_business_request(
                project_id=str(project["project_id"]),
                principal_user_id=identity.user_id,
                request=business_request,
            )
            command_material = {
                "kind": "catalog",
                "project_id": str(project["project_id"]),
                "principal_user_id": identity.user_id,
                "business_request": business_request,
                "compiled_changes": compiled["changes"],
                "dry_run": bool(dry_run),
            }
            command_id = stable_id(
                "pwpcmd", _progress_canonical_json(command_material)
            )
            transaction: dict[str, Any] = {
                "transaction_schema": (
                    PUBLIC_PROJECT_WORK_CATALOG_TRANSACTION_SCHEMA
                ),
                "command_id": command_id,
                "payload_hash": "",
                "project_id": str(project["project_id"]),
                "governed_scope_ref": str(project["governed_scope_ref"]),
                "expected_acl_version": int(project["acl_version"]),
                "observed_scope_lifecycle_epoch": int(
                    project["lifecycle_epoch"]
                ),
                "expected_catalog_revision": int(expected_catalog_revision),
                "changes": compiled["changes"],
                "proposal_acceptance_ids": business_request[
                    "proposal_acceptances"
                ],
                "proposal_rejections": business_request[
                    "proposal_rejections"
                ],
                "dry_run": bool(dry_run),
            }
            transaction["payload_hash"] = public_project_work_payload_hash(
                transaction
            )
            validated = validate_public_project_work_catalog_transaction(
                transaction
            )
            validated["payload_hash"] = public_project_work_payload_hash(
                validated
            )
            validated = validate_public_project_work_catalog_transaction(
                validated
            )
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc)}
        return self._call_public_project_work_command(
            "catalog",
            validated,
            project_id=str(project["project_id"]),
        )

    def submit_public_project_work_contribution(
        self,
        *,
        submission_target_selector: Mapping[str, Any],
        workspace_path: str = ".",
        observed_stage: str = "",
        understanding_delta: str = "",
        approach_delta: str = "",
        execution_plan_delta: str = "",
        progress_delta: str = "",
        blockers: list[str] | None = None,
        next_actions: list[str] | None = None,
        completion_claim: bool = False,
        verification_claims: list[str] | None = None,
        opaque_evidence_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        command_context = self._public_project_work_command_context(
            workspace_path, require_explicit_write=True
        )
        if command_context.get("status") not in {"ok", "partial"}:
            return command_context
        identity = self.state.get_identity()
        assert identity is not None
        project = dict(command_context["project"])
        try:
            target = validate_public_project_work_target_selector(
                submission_target_selector
            )
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc)}
        if str(target["project_id"]) != str(project["project_id"]):
            return {
                "status": "conflict",
                "reason": "submission_target_project_binding_mismatch",
            }
        facts = {
            "observed_stage": str(observed_stage),
            "understanding_delta": str(understanding_delta),
            "approach_delta": str(approach_delta),
            "execution_plan_delta": str(execution_plan_delta),
            "progress_delta": str(progress_delta),
            "blockers": [str(item) for item in (blockers or [])],
            "next_actions": [str(item) for item in (next_actions or [])],
            "completion_claim": bool(completion_claim),
            "verification_claims": [
                str(item) for item in (verification_claims or [])
            ],
            "opaque_evidence_refs": [
                str(item) for item in (opaque_evidence_refs or [])
            ],
        }
        role_result = self._public_project_work_contributor_role(
            workspace_path,
            target,
            verification_only=_progress_contribution_is_verification_only(
                facts
            ),
        )
        if "role" not in role_result:
            return role_result
        command_id = stable_id(
            "pwpcmd",
            _progress_canonical_json(
                {
                    "kind": "contribution",
                    "principal_user_id": identity.user_id,
                    "target": target,
                    "facts": facts,
                }
            ),
        )
        command: dict[str, Any] = {
            "command_schema": PUBLIC_PROJECT_WORK_CONTRIBUTION_COMMAND_SCHEMA,
            "command_id": command_id,
            "payload_hash": "",
            "project_id": str(project["project_id"]),
            "governed_scope_ref": str(project["governed_scope_ref"]),
            "expected_acl_version": int(project["acl_version"]),
            "observed_scope_lifecycle_epoch": int(project["lifecycle_epoch"]),
            "catalog_revision": int(target["catalog_revision"]),
            "target_selector": target,
            "contributor_role": str(role_result["role"]),
            "observed_stage": facts["observed_stage"],
            "understanding_delta": facts["understanding_delta"],
            "approach_delta": facts["approach_delta"],
            "execution_plan_delta": facts["execution_plan_delta"],
            "progress_delta": facts["progress_delta"],
            "blocker_delta": "\n".join(facts["blockers"]),
            "next_action_delta": "\n".join(facts["next_actions"]),
            "completion_claim": facts["completion_claim"],
            "verification_claim": "\n".join(facts["verification_claims"]),
            "evidence_refs": _progress_evidence_refs(
                facts["opaque_evidence_refs"]
            ),
        }
        command["payload_hash"] = public_project_work_payload_hash(command)
        try:
            validated = validate_public_project_work_contribution_command(
                command
            )
            validated["payload_hash"] = public_project_work_payload_hash(
                validated
            )
            validated = validate_public_project_work_contribution_command(
                validated
            )
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc)}
        return self._call_public_project_work_command(
            "contribution",
            validated,
            project_id=str(project["project_id"]),
        )

    def submit_public_project_work_verification(
        self,
        *,
        action: str,
        submission_target_selector: Mapping[str, Any],
        expected_verification_revision: int,
        workspace_path: str = ".",
        attestation_selector: str = "",
        delivery_subject_selector: Mapping[str, Any] | None = None,
        check_results: list[Mapping[str, Any]] | None = None,
        opaque_evidence_refs: list[str] | None = None,
    ) -> dict[str, Any]:
        command_context = self._public_project_work_command_context(
            workspace_path, require_explicit_write=True
        )
        if command_context.get("status") not in {"ok", "partial"}:
            return command_context
        identity = self.state.get_identity()
        assert identity is not None
        project = dict(command_context["project"])
        try:
            target = validate_public_project_work_target_selector(
                submission_target_selector
            )
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc)}
        if str(target["project_id"]) != str(project["project_id"]):
            return {
                "status": "conflict",
                "reason": "submission_target_project_binding_mismatch",
            }
        delivery = dict(delivery_subject_selector or {})
        delivery_command = {
            "subject_kind": str(delivery.get("subject_kind", "")),
            "subject_id": str(delivery.get("subject_id", "")),
            "subject_revision": str(delivery.get("subject_revision", "")),
            "subject_digest": str(delivery.get("subject_digest", "")),
            "source_system": str(delivery.get("source_system", "")),
        }
        common_evidence = [str(item) for item in (opaque_evidence_refs or [])]
        normalized_checks = []
        for item in check_results or []:
            normalized_checks.append(
                {
                    "check_id": str(item.get("check_id", "")),
                    "result": str(item.get("result", "")),
                    "summary": str(item.get("summary", "")),
                    "evidence_refs": _progress_evidence_refs(
                        [
                            *common_evidence,
                            *[
                                str(value)
                                for value in item.get(
                                    "opaque_evidence_refs", []
                                )
                            ],
                        ]
                    ),
                }
            )
        business_material = {
            "action": str(action),
            "target": target,
            "expected_verification_revision": int(
                expected_verification_revision
            ),
            "attestation_selector": str(attestation_selector),
            "delivery_subject": delivery_command,
            "check_results": normalized_checks,
        }
        command_id = stable_id(
            "pwpcmd",
            _progress_canonical_json(
                {
                    "kind": "verification",
                    "principal_user_id": identity.user_id,
                    **business_material,
                }
            ),
        )
        command: dict[str, Any] = {
            "command_schema": PUBLIC_PROJECT_WORK_VERIFICATION_COMMAND_SCHEMA,
            "command_id": command_id,
            "payload_hash": "",
            "project_id": str(project["project_id"]),
            "governed_scope_ref": str(project["governed_scope_ref"]),
            "expected_acl_version": int(project["acl_version"]),
            "observed_scope_lifecycle_epoch": int(project["lifecycle_epoch"]),
            "catalog_revision": int(target["catalog_revision"]),
            "expected_verification_revision": int(
                expected_verification_revision
            ),
            "target_selector": target,
            "attestation_action": str(action),
            "supersedes_attestation_id": str(attestation_selector),
            "check_results": normalized_checks,
            "delivery_subject": delivery_command,
            "result_source_ref": (
                f"mcp-verification:{command_id}"
                if str(action) == "attest"
                else ""
            ),
        }
        command["payload_hash"] = public_project_work_payload_hash(command)
        try:
            validated = validate_public_project_work_verification_command(
                command
            )
            validated["payload_hash"] = public_project_work_payload_hash(
                validated
            )
            validated = validate_public_project_work_verification_command(
                validated
            )
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc)}
        return self._call_public_project_work_command(
            "verification",
            validated,
            project_id=str(project["project_id"]),
        )

    def set_public_project_work_participation(
        self,
        *,
        target_mode: str,
        allowed_attention_modes: list[str] | None = None,
        workspace_path: str = ".",
        dry_run: bool = True,
        confirmed_by_user: bool = False,
        participation_preview_selector: str = "",
    ) -> dict[str, Any]:
        command_context = self._public_project_work_command_context(
            workspace_path, require_explicit_write=False
        )
        if command_context.get("status") not in {"ok", "partial"}:
            return command_context
        identity = self.state.get_identity()
        assert identity is not None
        project = dict(command_context["project"])
        participation = dict(command_context.get("participation", {}))
        target_modes = sorted({str(item) for item in (allowed_attention_modes or [])})
        preview_material = self._progress_participation_preview_material(
            project=project,
            participation=participation,
            target_mode=str(target_mode),
            allowed_attention_modes=target_modes,
        )
        preview_selector = (
            PUBLIC_PROJECT_WORK_PARTICIPATION_PREVIEW_SELECTOR_VERSION
            + ":"
            + sha256_text(_progress_canonical_json(preview_material))[7:]
        )
        preview = {
            "status": "preview",
            "project": {
                "project_id": str(project["project_id"]),
                "display_name": str(project.get("display_name", "")),
            },
            "current": {
                "participation_mode": str(
                    participation.get("participation_mode", "explicit_only")
                ),
                "allowed_attention_modes": list(
                    participation.get("allowed_attention_modes", [])
                ),
                "grant_revision": int(participation.get("grant_revision", 0)),
            },
            "target": {
                "participation_mode": str(target_mode),
                "allowed_attention_modes": target_modes,
            },
            "participation_preview_selector": preview_selector,
            "will_read": [
                "本机已授权 Agent 窗口的新安全增量",
                "contribute 模式下已绑定开发文档的新 revision",
            ],
            "will_submit": [
                "maintainer 的 pending Catalog Proposal",
                "本人 hot Work Package 的有界 Contribution 或 verification claim",
            ],
            "will_not_submit": [
                "原始聊天、完整文档、思维链、命令、diff、完整测试日志或本机绝对路径"
            ],
            "will_not_do": [
                "创建角色、扩大 ACL、自动正式 Attestation、自动 done 或替其他成员授权"
            ],
            "local_gate_gaps": preview_material["local_gate_gaps"],
            "requires_user_confirmation": True,
            "allowed_next_actions": ["ask_user_confirmation"],
        }
        if dry_run:
            return preview
        if not confirmed_by_user:
            return {
                **preview,
                "status": "confirmation_required",
                "reason": "participation_user_confirmation_required",
            }
        if participation_preview_selector != preview_selector:
            return {
                **preview,
                "status": "conflict",
                "reason": "participation_preview_stale",
            }
        command_material = {
            "kind": "participation",
            "principal_user_id": identity.user_id,
            "preview_selector": preview_selector,
            "target_mode": str(target_mode),
            "allowed_attention_modes": target_modes,
        }
        command_id = stable_id(
            "pwpcmd", _progress_canonical_json(command_material)
        )
        command: dict[str, Any] = {
            "command_schema": PUBLIC_PROJECT_WORK_PARTICIPATION_COMMAND_SCHEMA,
            "command_id": command_id,
            "payload_hash": "",
            "project_id": str(project["project_id"]),
            "governed_scope_ref": str(project["governed_scope_ref"]),
            "expected_acl_version": int(project["acl_version"]),
            "observed_scope_lifecycle_epoch": int(project["lifecycle_epoch"]),
            "participation_mode": str(target_mode),
            "allowed_attention_modes": target_modes,
            "expected_grant_revision": int(
                participation.get("grant_revision", 0)
            ),
        }
        command["payload_hash"] = public_project_work_payload_hash(command)
        try:
            validated = validate_public_project_work_participation_command(
                command
            )
            validated["payload_hash"] = public_project_work_payload_hash(
                validated
            )
            validated = validate_public_project_work_participation_command(
                validated
            )
        except ValueError as exc:
            return {"status": "invalid_request", "reason": str(exc)}
        return self._call_public_project_work_command(
            "participation",
            validated,
            project_id=str(project["project_id"]),
        )

    def _public_project_work_command_context(
        self,
        workspace_path: str,
        *,
        require_explicit_write: bool,
    ) -> dict[str, Any]:
        if require_explicit_write:
            policies = self.state.get_policies()
            for enabled, reason in (
                (policies.team_broker_enabled, "team_broker_disabled"),
                (policies.upload_enabled, "upload_disabled"),
                (policies.share_enabled, "share_disabled"),
            ):
                if not enabled:
                    return {"status": "disabled", "reason": reason}
        return self.get_public_project_work_context(
            workspace_path,
            query="",
            limit=20,
        )

    def _public_project_work_contributor_role(
        self,
        workspace_path: str,
        target: Mapping[str, Any],
        *,
        verification_only: bool,
    ) -> dict[str, Any]:
        result = self.get_public_project_work_context(
            workspace_path,
            query=str(target["work_package_id"]),
            filters={"work_package_id": str(target["work_package_id"])},
            limit=5,
        )
        if result.get("status") not in {"ok", "partial"}:
            return result
        item = next(
            (
                value
                for value in result.get("relevant_work_items", [])
                if str(value.get("feature_id", ""))
                == str(target["feature_id"])
                and str(value.get("work_package_id", ""))
                == str(target["work_package_id"])
            ),
            None,
        )
        if item is None:
            return {
                "status": "not_found",
                "reason": "public_project_work_target_not_visible",
            }
        roles = {str(value) for value in item.get("roles", [])}
        preference = (
            ("tester", "acceptance_owner")
            if verification_only
            else (
                "primary_owner",
                "contributor",
                "coordinator",
                "reviewer",
                "maintainer",
            )
        )
        role = next((value for value in preference if value in roles), "")
        if not role:
            return {
                "status": "rejected",
                "reason": "public_project_work_contributor_role_not_authorized",
                "current_roles": sorted(roles),
            }
        return {"role": role}

    def _progress_participation_preview_material(
        self,
        *,
        project: Mapping[str, Any],
        participation: Mapping[str, Any],
        target_mode: str,
        allowed_attention_modes: list[str],
    ) -> dict[str, Any]:
        policies = self.state.get_policies()
        gates = {
            "team_broker_enabled": bool(policies.team_broker_enabled),
            "upload_enabled": bool(policies.upload_enabled),
            "share_enabled": bool(policies.share_enabled),
            "hook_observation_enabled": bool(
                policies.hook_observation_enabled
            ),
            "workspace_index_enabled": bool(
                policies.workspace_index_enabled
            ),
        }
        return {
            "selector_version": (
                PUBLIC_PROJECT_WORK_PARTICIPATION_PREVIEW_SELECTOR_VERSION
            ),
            "project_id": str(project["project_id"]),
            "governed_scope_ref": str(project["governed_scope_ref"]),
            "acl_version": int(project["acl_version"]),
            "lifecycle_epoch": int(project["lifecycle_epoch"]),
            "grant_revision": int(participation.get("grant_revision", 0)),
            "target_mode": target_mode,
            "allowed_attention_modes": allowed_attention_modes,
            "local_gates": gates,
            "local_gate_gaps": [
                name for name, enabled in gates.items() if not enabled
            ],
        }

    def _call_public_project_work_command(
        self,
        kind: str,
        command: Mapping[str, Any],
        *,
        project_id: str,
    ) -> dict[str, Any]:
        method = {
            "catalog": self.team.apply_public_project_work_catalog,
            "contribution": self.team.submit_public_project_work_contribution,
            "verification": self.team.submit_public_project_work_verification,
            "participation": self.team.set_public_project_work_participation,
        }[kind]
        try:
            return method(command)
        except HTTPError as exc:
            error = http_error_details(exc)
            return {
                "status": (
                    error["status"]
                    if int(exc.code) == 409
                    and error["status"] in {"stale", "conflict"}
                    else "request_rejected"
                ),
                "reason": error["reason"],
                "command_id": str(command["command_id"]),
                "project_id": project_id,
            }
        except Exception as exc:
            return {
                "status": "broker_unavailable",
                "reason": f"{type(exc).__name__}:{exc}",
                "command_id": str(command["command_id"]),
                "project_id": project_id,
            }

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
            "allow"
            if result.get("status") in {"ok", "not_found", "partial"}
            else "deny",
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
        _central_shared_only: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(include_inferred, bool):
            raise ValueError("handbook_include_inferred_boolean_required")
        if isinstance(limit, bool) or not isinstance(limit, int) or limit < 1:
            raise ValueError("handbook_limit_positive_integer_required")
        term_values = handbook_string_list(terms, "terms")
        validate_search_query(text, reason_prefix="handbook_query")
        query_contract = validate_search_query(
            " ".join([text, *term_values]),
            reason_prefix="handbook_query",
        )
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(
                query=text or " ".join(terms or []),
            )
        policies = self.state.get_policies()
        query_payload = {
            "owner_user_id": owner_user_id,
            "question_type": question_type,
            "text": text,
            "resource_types": handbook_string_list(resource_types, "resource_types"),
            "work_domains": handbook_string_list(work_domains, "work_domains"),
            "terms": term_values,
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
        local_result = {
            "status": "not_applicable",
            "reason": "local_user_handbook_retired_use_playbooks",
            "retryable": False,
            "results": [],
            "count": 0,
            "candidate_scan_budget": 0,
            "candidate_scanned": 0,
            "truncated": False,
            "index_kind": "",
            "catalog_version": "",
        }
        if not policies.team_broker_enabled:
            central_result: dict[str, Any] = {
                "status": "disabled",
                "reason": "team_broker_disabled",
                "retryable": False,
                "results": [],
                "count": 0,
                "candidate_scan_budget": 0,
                "candidate_scanned": 0,
                "truncated": False,
                "index_kind": "",
                "catalog_version": "",
            }
        else:
            try:
                raw_central = self.team.search_user_handbook(
                    query_payload,
                    limit=limit,
                )
                if not isinstance(raw_central, Mapping) or not isinstance(
                    raw_central.get("results", []), list
                ):
                    raise ValueError(
                        "handbook_central_search_response_invalid"
                    )
                central_result = _validate_central_handbook_search_response(
                    raw_central
                )
            except Exception as exc:
                central_result = _unavailable_handbook_search(exc)

        central_items: list[dict[str, Any]] = []
        if central_result.get("status") not in {
            "broker_unavailable",
            "central_unavailable",
        }:
            try:
                for source_rank, raw in enumerate(
                    central_result.get("results", [])
                ):
                    if not isinstance(raw, Mapping):
                        raise ValueError(
                            "handbook_central_search_item_invalid"
                        )
                    item = dict(raw)
                    selector = validate_user_handbook_read_selector(
                        item.get("handbook_read_selector")
                    )
                    if (
                        selector["source"] != "central"
                        or selector["owner_user_id"]
                        != str(item.get("owner_user_id", ""))
                        or selector["canonical_resource_id"]
                        != str(item.get("canonical_resource_id", ""))
                        or int(selector["exact_revision"])
                        != int(item.get("resolved_revision", 0) or 0)
                        or selector["expected_content_hash"]
                        != str(item.get("content_hash", ""))
                        or selector["scope_ref"]
                        != str(item.get("scope_ref", ""))
                        or selector["grant_id"]
                        != str(item.get("grant_id", ""))
                    ):
                        raise ValueError(
                            "handbook_central_search_selector_invalid"
                        )
                    item["handbook_read_selector"] = selector
                    item["_source_rank"] = source_rank
                    item["_source_kind"] = "central"
                    central_items.append(item)
            except (TypeError, ValueError) as exc:
                central_result = _unavailable_handbook_search(exc)
                central_items = []

        local_items: list[dict[str, Any]] = []
        try:
            for source_rank, raw in enumerate(local_result.get("results", [])):
                if not isinstance(raw, Mapping):
                    raise ValueError("handbook_local_search_item_invalid")
                item = dict(raw)
                selector = validate_user_handbook_read_selector(
                    item.get("handbook_read_selector")
                )
                if (
                    selector["source"] != "local"
                    or selector["owner_user_id"] != identity.user_id
                    or selector["local_resource_id"]
                    != str(item.get("local_resource_id", ""))
                    or int(selector["local_revision"])
                    != int(item.get("local_revision", 0) or 0)
                    or selector["local_content_hash"]
                    != str(item.get("local_content_hash", ""))
                ):
                    raise ValueError("handbook_local_search_selector_invalid")
                item["handbook_read_selector"] = selector
                item["_source_rank"] = source_rank
                item["_source_kind"] = "local"
                local_items.append(item)
        except (TypeError, ValueError):
            local_result = {
                **dict(local_result),
                "status": "unknown",
                "reason": "local_handbook_search_index_unavailable",
                "results": [],
                "count": 0,
            }
            local_items = []

        merged: dict[str, dict[str, Any]] = {}
        for item in central_items:
            selector = item["handbook_read_selector"]
            key = (
                f"central:{selector['canonical_resource_id']}:"
                f"{selector['exact_revision']}:"
                f"{selector['expected_content_hash']}:"
                f"{selector['scope_ref']}:{selector['grant_id']}"
            )
            merged[key] = item

        central_health = handbook_search_source_health(central_result)
        local_health = handbook_search_source_health(local_result)
        central_available = central_health["healthy"]
        for local_item in local_items:
            selector = local_item["handbook_read_selector"]
            canonical_base = dict(local_item.get("canonical_base", {}))
            canonical_id = str(
                canonical_base.get("canonical_resource_id", "")
            )
            matching = [
                (key, item)
                for key, item in merged.items()
                if canonical_id
                and str(item.get("canonical_resource_id", ""))
                == canonical_id
            ]
            exact_matching = [
                (key, item)
                for key, item in matching
                if int(canonical_base.get("exact_revision", 0) or 0)
                == int(item.get("resolved_revision", 0) or 0)
                and str(
                    canonical_base.get("expected_content_hash", "")
                )
                == str(item.get("content_hash", ""))
            ]
            if (
                exact_matching
                and local_item.get("binding_status") == "bound"
                and local_item.get("maintenance_state") == "clean"
            ):
                key, central_item = exact_matching[0]
                merged[key] = {
                    **central_item,
                    **local_item,
                    "canonical_resource_id": canonical_id,
                    "resolved_revision": int(
                        canonical_base["exact_revision"]
                    ),
                    "content_hash": str(
                        canonical_base["expected_content_hash"]
                    ),
                    "handbook_read_selector": selector,
                    "central_snapshot_available": True,
                    "_source_rank": min(
                        int(central_item.get("_source_rank", 0) or 0),
                        int(local_item.get("_source_rank", 0) or 0),
                    ),
                }
                continue
            if matching and central_available:
                pending = {
                    key: local_item.get(key)
                    for key in (
                        "candidate_ref_id",
                        "local_resource_id",
                        "local_revision",
                        "local_content_hash",
                        "binding_status",
                        "maintenance_state",
                        "canonical_base",
                        "handbook_read_selector",
                    )
                }
                for key, central_item in matching:
                    merged[key] = {
                        **central_item,
                        "pending_local_branch": pending,
                    }
                continue
            key = (
                f"local:{selector['local_resource_id']}:"
                f"{selector['local_revision']}:"
                f"{selector['local_content_hash']}"
            )
            if not central_available:
                local_item["central_freshness_unverified"] = True
                local_item["central_freshness_reason"] = str(
                    central_health["reason"]
                )
                if canonical_id:
                    local_item["canonical_freshness_unverified"] = True
            merged[key] = local_item
        ranked_internal = sorted(
            merged.values(),
            key=lambda item: (
                int(item.get("_source_rank", 0) or 0),
                -int(item.get("rank_score", 0) or 0),
                0 if item.get("_source_kind") == "central" else 1,
                str(item.get("candidate_ref_id", "")),
            ),
        )[: max(1, min(int(limit), 20))]
        ranked = [
            {
                key: value
                for key, value in item.items()
                if not key.startswith("_source_")
            }
            for item in ranked_internal
        ]
        central_ranking_partial = (
            str(central_result.get("status", "")) == "partial"
            or (
                bool(central_result.get("reranker_invoked", False))
                and str(
                    central_result.get("ranking_resolution", "not_needed")
                )
                != "semantic_applied"
            )
        )
        source_partial = (
            not bool(local_health["healthy"])
            or not bool(central_health["healthy"])
            or central_ranking_partial
        )
        partial_reasons = [
            str(item["reason"])
            for item in (local_health, central_health)
            if not item["healthy"] and str(item["reason"])
        ]
        if central_ranking_partial:
            ranking_reason = str(
                central_result.get("ranking_reason")
                or central_result.get("reason")
                or "handbook_semantic_ranking_unavailable"
            )
            if ranking_reason not in partial_reasons:
                partial_reasons.append(ranking_reason)
        central_questions = central_result.get("clarification_questions", [])
        if not isinstance(central_questions, list):
            central_questions = []
        result = {
            "status": (
                "partial"
                if source_partial
                else "ok"
                if ranked
                else "unknown"
            ),
            "reason": (
                "handbook_search_sources_partial:"
                + ",".join(partial_reasons)
                if source_partial
                else ""
                if ranked
                else str(
                    central_result.get("reason")
                    or local_result.get("reason")
                    or "insufficient_owner_specific_evidence"
                )
            ),
            "retryable": bool(
                local_health["retryable"]
                or central_health["retryable"]
            ),
            "partial_reasons": partial_reasons,
            "clarification_questions": [
                str(item) for item in central_questions if str(item).strip()
            ],
            "owner_user_id": owner_user_id,
            "results": ranked,
            "count": len(ranked),
            "candidate_scan_budget": int(
                local_result.get("candidate_scan_budget", 0) or 0
            )
            + int(central_result.get("candidate_scan_budget", 0) or 0),
            "candidate_scanned": int(
                local_result.get("candidate_scanned", 0) or 0
            )
            + int(central_result.get("candidate_scanned", 0) or 0),
            "truncated": bool(local_result.get("truncated", False))
            or bool(central_result.get("truncated", False)),
            "catalog_version": (
                f"local:{local_result.get('catalog_version', '')}|"
                f"central:{central_result.get('catalog_version', '')}"
            ),
            "sources": {
                "local": handbook_search_source_payload(local_result),
                "central": handbook_search_source_payload(
                    central_result
                ),
            },
            "ranking_resolution": str(
                central_result.get("ranking_resolution", "not_needed")
            ),
            "ranking_reason": str(
                central_result.get("ranking_reason")
                or central_result.get("reason", "")
            ),
            "semantic_applied": bool(
                central_result.get("semantic_applied", False)
            ),
            "deterministic_fallback": bool(
                central_result.get("deterministic_fallback", False)
            ),
            "deadline_exhausted": bool(
                central_result.get("deadline_exhausted", False)
            ),
            "raw_evidence_read": False,
        }
        self.audit.record(
            "search_user_handbook",
            identity.user_id,
            "search_user_handbook",
            "allow"
            if result.get("status") in {"ok", "unknown", "partial"}
            else "deny",
            str(result.get("status", "")),
            payload={
                "owner_user_id": owner_user_id,
                "result_count": int(result.get("count", 0) or 0),
                "governed_scope_ref": governed_scope_ref,
                **query_contract.audit_fields(),
            },
        )
        return result

    def consume_user_handbook(
        self,
        owner_user_id: str,
        *,
        question_type: str,
        text: str,
        work_domains: list[str] | None = None,
        terms: list[str] | None = None,
        problem_types: list[str] | None = None,
        governed_scope_ref: str = "",
        include_inferred: bool = True,
        _central_shared_only: bool = False,
        _compatible_question_types: tuple[str, ...] = (),
        _exact_identity_value: str = "",
        _retrieval_query: str = "",
    ) -> dict[str, Any]:
        """Answer one person-specific question from an exact Handbook card."""

        requested_question_types = tuple(
            dict.fromkeys(
                _compatible_question_types or (question_type,)
            )
        )
        if not requested_question_types or any(
            item not in HANDBOOK_CONSUMPTION_INTENTS
            for item in requested_question_types
        ):
            raise ValueError("handbook_consumption_intent_invalid")
        if not str(owner_user_id).strip():
            raise ValueError("handbook_consumption_owner_required")
        if _central_shared_only:
            if not isinstance(text, str):
                raise ValueError(
                    "handbook_consumption_interpretation_text_string_required"
                )
            interpretation_text = text.strip()
            if not interpretation_text:
                raise ValueError(
                    "handbook_consumption_interpretation_text_required"
                )
            if len(interpretation_text) > 4000:
                raise ValueError(
                    "handbook_consumption_interpretation_text_too_long"
                )
        else:
            validate_search_query(
                text,
                allow_empty=False,
                reason_prefix="handbook_consumption_query",
            )
            interpretation_text = text
        term_values = handbook_string_list(terms, "terms")
        exact_identity_value = str(_exact_identity_value).strip()
        retrieval_query = str(_retrieval_query).strip()
        if _central_shared_only:
            if bool(exact_identity_value) == bool(retrieval_query):
                raise ValueError(
                    "handbook_assist_retrieval_source_required"
                )
            retrieval_text = exact_identity_value or retrieval_query
        else:
            retrieval_text = exact_identity_value or text
        retrieval_contract = validate_search_query(
            retrieval_text,
            allow_empty=False,
            reason_prefix="handbook_consumption_retrieval_query",
        )
        resource_types = [
            HANDBOOK_INTENT_CARD_TYPES[item]
            for item in requested_question_types
        ]
        search_question_type = (
            requested_question_types[0]
            if len(requested_question_types) == 1
            else ""
        )
        search_limit = min(8, max(3, len(requested_question_types) * 2))
        search = self.search_user_handbook(
            owner_user_id,
            question_type=search_question_type,
            # A typed Assist identity owns the bounded recall query. Keep the
            # full user goal only for exact-card interpretation.
            text=retrieval_text,
            resource_types=resource_types,
            work_domains=work_domains,
            terms=term_values,
            problem_types=problem_types,
            question_types=None,
            governed_scope_ref=governed_scope_ref,
            include_inferred=include_inferred,
            maintenance_states=["clean"],
            limit=search_limit,
            _central_shared_only=_central_shared_only,
        )
        raw_results = search.get("results", [])
        raw_result_count = len(raw_results) if isinstance(raw_results, list) else 0
        candidates = (
            [dict(item) for item in raw_results if isinstance(item, Mapping)]
            if isinstance(raw_results, list)
            else []
        )
        if _central_shared_only:
            candidates = [
                item
                for item in candidates
                if _is_current_shared_handbook_candidate(
                    item,
                    owner_user_id=owner_user_id,
                )
            ]
        if exact_identity_value:
            normalized_identity = normalize_professional_lens_focus_identity(
                exact_identity_value
            )
            candidates = [
                item
                for item in candidates
                if normalize_professional_lens_focus_identity(
                    str(item.get("title", ""))
                )
                == normalized_identity
            ]
            type_priority = {
                HANDBOOK_INTENT_CARD_TYPES[item]: index
                for index, item in enumerate(requested_question_types)
            }
            candidates.sort(
                key=lambda item: (
                    type_priority.get(
                        str(item.get("resource_type", "")),
                        len(type_priority),
                    ),
                    str(item.get("canonical_resource_id", "")),
                    str(item.get("candidate_ref_id", "")),
                )
            )
        ranking_resolution = str(search.get("ranking_resolution", "not_needed"))
        if (
            _central_shared_only
            and not exact_identity_value
            and candidates
            and (
                str(search.get("status", "")) == "partial"
                or ranking_resolution
                in {"deterministic_fallback", "deadline_exhausted"}
            )
        ):
            # A broad query without semantic ordering is ambiguous.  Do not
            # silently exact-read the lexical first card; let the Agent ask a
            # bounded clarification or let the user choose an alternative.
            return {
                "status": "partial",
                "reason": str(
                    search.get("reason")
                    or search.get("ranking_reason")
                    or "handbook_broad_ranking_incomplete"
                ),
                "retryable": bool(search.get("retryable", False)),
                "owner_user_id": owner_user_id,
                "question_type": requested_question_types[0],
                "answer": {},
                "clarification_questions": list(
                    search.get("clarification_questions", [])
                )
                or handbook_consumption_clarifications(
                    requested_question_types[0]
                ),
                "selected_card": {},
                "alternative_candidates": _handbook_consumption_candidates(
                    candidates
                ),
                "ranking_resolution": ranking_resolution,
                "ranking_reason": str(search.get("ranking_reason", "")),
                "semantic_applied": bool(search.get("semantic_applied", False)),
                "deterministic_fallback": bool(
                    search.get("deterministic_fallback", False)
                ),
                "deadline_exhausted": bool(
                    search.get("deadline_exhausted", False)
                ),
                "raw_card_body_returned": False,
                "raw_evidence_read": False,
            }
        if not candidates:
            named_identity_lookup_complete = (
                str(search.get("status", "")).casefold()
                in {"ok", "unknown"}
                and not bool(search.get("retryable", False))
                and not bool(search.get("truncated", False))
                and raw_result_count < search_limit
            )
            if exact_identity_value and _central_shared_only:
                raw_sources = search.get("sources", {})
                sources = (
                    dict(raw_sources)
                    if isinstance(raw_sources, Mapping)
                    else {}
                )
                raw_central_source = sources.get("central", search)
                central_source = (
                    dict(raw_central_source)
                    if isinstance(raw_central_source, Mapping)
                    else {}
                )
                central_health = handbook_search_source_health(
                    central_source
                )
                named_identity_lookup_complete = bool(
                    named_identity_lookup_complete
                    and central_health["healthy"]
                )
            return {
                "status": "unknown",
                "reason": str(
                    "handbook_named_identity_not_found"
                    if exact_identity_value
                    and named_identity_lookup_complete
                    else "handbook_named_identity_lookup_unavailable"
                    if exact_identity_value
                    else search.get("reason")
                    or "insufficient_owner_specific_evidence"
                ),
                "retryable": bool(search.get("retryable", False)),
                "owner_user_id": owner_user_id,
                "question_type": requested_question_types[0],
                "answer": {},
                "clarification_questions": (
                    list(search.get("clarification_questions", []))
                    or handbook_consumption_clarifications(
                        requested_question_types[0]
                    )
                ),
                "selected_card": {},
                "alternative_candidates": [],
                "ranking_resolution": str(
                    search.get("ranking_resolution", "not_needed")
                ),
                "ranking_reason": str(search.get("ranking_reason", "")),
                "semantic_applied": bool(search.get("semantic_applied", False)),
                "deterministic_fallback": bool(
                    search.get("deterministic_fallback", False)
                ),
                "deadline_exhausted": bool(
                    search.get("deadline_exhausted", False)
                ),
                "raw_card_body_returned": False,
                "raw_evidence_read": False,
            }

        selected: dict[str, Any] | None = None
        exact_read: dict[str, Any] | None = None
        unreadable: dict[str, Any] | None = None
        for candidate in candidates:
            selector = candidate.get("handbook_read_selector")
            if not isinstance(selector, Mapping):
                continue
            read = self.read_user_handbook_card(
                selector,
                operation="full_text",
                start_line=1,
                line_count=500,
            )
            if read.get("status") == "readable_now":
                selected = candidate
                exact_read = read
                break
            if unreadable is None:
                unreadable = read
        if selected is None or exact_read is None:
            blocked = unreadable or {}
            return {
                "status": str(blocked.get("status") or "unknown"),
                "reason": str(
                    blocked.get("reason")
                    or "handbook_exact_card_unreadable"
                ),
                "retryable": str(blocked.get("status", ""))
                in {"owner_offline", "central_unavailable"},
                "owner_user_id": owner_user_id,
                "question_type": requested_question_types[0],
                "answer": {},
                "clarification_questions": [],
                "selected_card": {},
                "alternative_candidates": _handbook_consumption_candidates(
                    candidates
                ),
                "raw_card_body_returned": False,
                "raw_evidence_read": False,
            }

        selected_resource_type = str(selected.get("resource_type", ""))
        selected_question_type = next(
            (
                item
                for item in requested_question_types
                if HANDBOOK_INTENT_CARD_TYPES[item]
                == selected_resource_type
            ),
            "",
        )
        if not selected_question_type:
            raise ValueError("handbook_consumption_card_type_mismatch")
        interpretation = build_handbook_interpretation(
            question_type=selected_question_type,
            question_text=interpretation_text,
            card=selected,
            content=str(exact_read.get("content", "")),
        )
        answer = dict(interpretation["answer"])
        result = {
            "status": (
                "partial" if search.get("status") == "partial" else "ok"
            ),
            "reason": (
                str(search.get("reason", ""))
                if search.get("status") == "partial"
                else ""
            ),
            "retryable": bool(search.get("retryable", False)),
            "owner_user_id": owner_user_id,
            "question_type": selected_question_type,
            "answer_schema": interpretation["answer_schema"],
            "answer": answer,
            "clarification_questions": list(
                search.get("clarification_questions", [])
                or answer.get("clarifying_questions", [])
            ),
            "ranking_resolution": str(
                search.get("ranking_resolution", "not_needed")
            ),
            "ranking_reason": str(search.get("ranking_reason", "")),
            "semantic_applied": bool(search.get("semantic_applied", False)),
            "deterministic_fallback": bool(
                search.get("deterministic_fallback", False)
            ),
            "deadline_exhausted": bool(search.get("deadline_exhausted", False)),
            "selected_card": _handbook_consumption_card(selected),
            "alternative_candidates": _handbook_consumption_candidates(
                [item for item in candidates if item is not selected]
            ),
            "evidence_contract": {
                "exact_revision_used": True,
                "grounded_only_in_exact_card": True,
                "person_specific_delta": str(
                    selected.get("person_specific_delta", "")
                ),
                "inferred": bool(selected.get("inferred", True)),
                "confirmation_state": str(
                    selected.get("confirmation_state", "inferred")
                ),
                "maintenance_state": str(
                    selected.get("maintenance_state", "clean")
                ),
                "must_not_speak_as_owner": True,
                "unknown_fields_must_not_be_invented": True,
            },
            "raw_card_body_returned": False,
            "raw_evidence_read": False,
        }
        identity = self.state.get_identity()
        if identity is not None:
            selector = dict(selected.get("handbook_read_selector", {}))
            self.audit.record(
                "consume_user_handbook",
                identity.user_id,
                selected_question_type,
                "allow",
                str(result["status"]),
                payload={
                    "owner_user_id": owner_user_id,
                    "source": str(selector.get("source", "")),
                    "resource_type": selected_resource_type,
                    **retrieval_contract.audit_fields(),
                },
            )
        return result

    def consume_shared_user_handbook(
        self,
        owner_user_id: str,
        *,
        question_types: list[str],
        text: str,
        retrieval_query: str,
        workspace_path: str,
        work_domains: list[str] | None = None,
        focus_mode: str,
        focus_identity: str,
        problem_types: list[str] | None = None,
        include_inferred: bool = True,
    ) -> dict[str, Any]:
        """Consume only the current Central shared Handbook grant for Assist.

        The general owner-facing Handbook entry may use a local formal card
        while Central is unavailable.  Professional Lens must never inherit
        that fallback: a Lens can represent only material that teammates are
        currently authorized to consume through ``latest_shared[grant_id]``.
        """

        if not question_types:
            raise ValueError("handbook_consumption_intent_required")
        if focus_mode not in {"broad", "named"}:
            raise ValueError("handbook_assist_focus_mode_invalid")
        if not isinstance(focus_identity, str):
            raise ValueError("handbook_assist_focus_identity_mismatch")
        if not isinstance(retrieval_query, str):
            raise ValueError("handbook_assist_retrieval_query_mismatch")
        normalized_focus_identity = focus_identity
        if (
            focus_mode == "named"
            and not professional_lens_focus_identity_is_valid(
                normalized_focus_identity
            )
        ) or (focus_mode == "broad" and normalized_focus_identity):
            raise ValueError("handbook_assist_focus_identity_mismatch")
        normalized_retrieval_query = retrieval_query.strip()
        if retrieval_query != normalized_retrieval_query or (
            focus_mode == "broad" and not normalized_retrieval_query
        ) or (focus_mode == "named" and normalized_retrieval_query):
            raise ValueError("handbook_assist_retrieval_query_mismatch")
        if normalized_retrieval_query:
            validate_search_query(
                normalized_retrieval_query,
                allow_empty=False,
                reason_prefix="handbook_assist_retrieval_query",
            )

        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(
                query=(
                    normalized_focus_identity
                    or normalized_retrieval_query
                ),
                workspace_path=workspace_path,
            )
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=False,
        )
        if workspace is None or not workspace.enabled:
            return {
                "status": "forbidden",
                "reason": "assist_workspace_not_enabled",
                "owner_user_id": owner_user_id,
                "question_type": question_types[0] if question_types else "",
                "answer": {},
                "clarification_questions": [],
                "selected_card": {},
                "alternative_candidates": [],
                "raw_card_body_returned": False,
                "raw_evidence_read": False,
            }
        shared_scope_ref = owner_team_handbook_scope_ref(
            identity.team_id,
            owner_user_id,
        )
        return self.consume_user_handbook(
            owner_user_id,
            question_type=question_types[0] if question_types else "",
            text=text,
            work_domains=work_domains,
            terms=(
                [normalized_focus_identity]
                if normalized_focus_identity
                else []
            ),
            problem_types=problem_types,
            governed_scope_ref=shared_scope_ref,
            include_inferred=include_inferred,
            _central_shared_only=True,
            _compatible_question_types=tuple(question_types),
            _exact_identity_value=normalized_focus_identity,
            _retrieval_query=normalized_retrieval_query,
        )

    def read_user_handbook_card(
        self,
        handbook_read_selector: Mapping[str, Any],
        *,
        operation: str = "full_text",
        start_line: int = 1,
        line_count: int = 80,
        query: str = "",
    ) -> dict[str, Any]:
        selected = validate_user_handbook_read_selector(
            handbook_read_selector
        )
        if operation not in {"summary", "search", "line_range", "full_text"}:
            raise ValueError("handbook_read_operation_invalid")
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="handbook_query",
            )
        for field, value in (("start_line", start_line), ("line_count", line_count)):
            if (
                isinstance(value, bool)
                or not isinstance(value, int)
                or value < 1
                or (field == "line_count" and value > 500)
            ):
                raise ValueError(f"handbook_{field}_positive_integer_required")
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(query=query)
        if selected["source"] == "local":
            return {
                "status": "not_found",
                "reason": "local_user_handbook_retired_use_read_playbook",
                "handbook_read_selector": selected,
            }
        elif not self.state.get_policies().team_broker_enabled:
            return {
                "status": "owner_offline",
                "reason": "team_broker_disabled",
                "handbook_read_selector": selected,
            }
        else:
            request = {
                "canonical_resource_id": selected["canonical_resource_id"],
                "exact_revision": int(selected["exact_revision"]),
                "expected_content_hash": selected[
                    "expected_content_hash"
                ],
                "operation": operation,
                "scope_ref": selected["scope_ref"],
                "grant_id": selected["grant_id"],
                "start_line": int(start_line),
                "line_count": int(line_count),
                "query": query,
            }
            try:
                raw_result = self.team.read_user_handbook_card(request)
                if not isinstance(raw_result, Mapping):
                    raise ValueError(
                        "handbook_central_read_response_invalid"
                    )
                result = _validate_central_handbook_read_response(
                    raw_result,
                    selected,
                    requester_user_id=identity.user_id,
                )
            except Exception as exc:
                result = handbook_read_exception_payload(exc, selected)
            if result.get("status") in {
                "broker_unavailable",
                "central_unavailable",
            }:
                result = {
                    "status": "owner_offline",
                    "reason": "central_unavailable",
                    "handbook_read_selector": selected,
                }
            if result.get("status") == "readable_now" and (
                str(result.get("canonical_resource_id", ""))
                != selected["canonical_resource_id"]
                or int(result.get("exact_revision", 0) or 0)
                != int(selected["exact_revision"])
                or int(result.get("resolved_revision", 0) or 0)
                != int(selected["exact_revision"])
                or str(result.get("content_hash", ""))
                != selected["expected_content_hash"]
                or str(result.get("scope_ref", ""))
                != selected["scope_ref"]
                or str(result.get("grant_id", ""))
                != selected["grant_id"]
                or str(result.get("operation", "")) != operation
                or str(result.get("owner_user_id", ""))
                != selected["owner_user_id"]
            ):
                result = {
                    "status": "needs_permission",
                    "reason": "handbook_exact_selector_mismatch",
                    "handbook_read_selector": selected,
                }
            else:
                result["handbook_read_selector"] = selected
            target_id = str(selected["canonical_resource_id"])
            exact_value = int(selected["exact_revision"])
        self.audit.record(
            "read_user_handbook_card",
            identity.user_id,
            operation,
            "allow" if result.get("status") == "readable_now" else "deny",
            str(result.get("status", "")),
            payload={
                "resource_id": target_id,
                "exact_revision": exact_value,
                "source": selected["source"],
            },
        )
        return result

    def resolve_user_handbook_step_components(
        self,
        handbook_read_selector: Mapping[str, Any],
        *,
        step_key: str,
        operation: str,
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> dict[str, Any]:
        selected = validate_user_handbook_read_selector(
            handbook_read_selector
        )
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
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="handbook_component_query",
            )
        if operation in {"line_range", "full_text"} and (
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
        if selected["source"] == "local":
            result = self._resolve_local_user_handbook_step_components(
                identity,
                selected,
                step_key=step_key,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
            )
            target_id = str(selected["local_resource_id"])
            exact_value = int(selected["local_revision"])
        elif not self.state.get_policies().team_broker_enabled:
            result = {
                "status": "owner_offline",
                "reason": "team_broker_disabled",
                "components": [],
                "handbook_read_selector": selected,
            }
            target_id = str(selected["canonical_resource_id"])
            exact_value = int(selected["exact_revision"])
        else:
            request = {
                "canonical_resource_id": selected["canonical_resource_id"],
                "exact_revision": int(selected["exact_revision"]),
                "expected_content_hash": selected[
                    "expected_content_hash"
                ],
                "step_key": step_key,
                "operation": operation,
                "scope_ref": selected["scope_ref"],
                "grant_id": selected["grant_id"],
                **(
                    {"query": query, "max_results": max_results}
                    if operation == "search"
                    else {}
                ),
                **(
                    {"start_line": start_line, "line_count": line_count}
                    if operation in {"line_range", "full_text"}
                    else {}
                ),
            }
            try:
                raw_result = (
                    self.team.resolve_user_handbook_step_components(
                        request
                    )
                )
                if not isinstance(raw_result, Mapping):
                    raise ValueError(
                        "handbook_component_response_invalid"
                    )
                result = _validate_central_handbook_component_response(
                    raw_result,
                    selected,
                    step_key=step_key,
                    operation=operation,
                )
            except Exception as exc:
                result = {
                    "status": "owner_offline",
                    "reason": f"central_unavailable:{type(exc).__name__}",
                    "components": [],
                }
            if result.get("status") in {
                "broker_unavailable",
                "central_unavailable",
            }:
                result = {
                    "status": "owner_offline",
                    "reason": "central_unavailable",
                    "components": [],
                }
            result["handbook_read_selector"] = selected
            target_id = str(selected["canonical_resource_id"])
            exact_value = int(selected["exact_revision"])
        self.audit.record(
            "resolve_user_handbook_step_components",
            identity.user_id,
            "resolve_user_handbook_step_components",
            "allow" if result.get("status") == "ok" else "deny",
            str(result.get("status", "")),
            payload={
                "resource_id": target_id,
                "exact_revision": exact_value,
                "source": selected["source"],
                "step_key": step_key,
                "component_count": int(result.get("component_count", 0) or 0),
                "operation": operation,
            },
        )
        return result

    def _resolve_local_user_handbook_step_components(
        self,
        identity: Identity,
        selector: Mapping[str, Any],
        *,
        step_key: str,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ) -> dict[str, Any]:
        return {
            "status": "not_found",
            "reason": "local_user_handbook_retired_use_playbooks",
            "components": [],
            "component_count": 0,
        }

    def _resolve_local_user_handbook_component(
        self,
        identity: Identity,
        component: Mapping[str, Any],
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
    ) -> dict[str, Any]:
        safe = {
            key: component.get(key, "")
            for key in (
                "component_ref_id",
                "step_key",
                "component_slot_key",
                "component_role",
                "component_kind",
                "requiredness",
                "purpose",
                "input_contract",
                "output_contract",
                "quality_contract",
                "substitution_contract",
                "content_strategy",
            )
        }
        requiredness = str(component.get("requiredness", "required"))
        artifact_ref = component.get("artifact_ref", {})
        availability = "missing"
        payload: dict[str, Any] = {}
        artifact_ref_kind = (
            str(artifact_ref.get("identity_kind", ""))
            if isinstance(artifact_ref, Mapping)
            else ""
        )
        if (
            isinstance(artifact_ref, Mapping)
            and artifact_ref_kind in {"local_artifact", "canonical_artifact"}
        ):
            local_id = str(artifact_ref.get("local_artifact_id", ""))
            expected_revision = int(
                component.get(
                    "expected_local_artifact_record_revision", 0
                )
                or 0
            )
            expected_hash = str(
                component.get("expected_full_content_digest", "")
            )
            record = self.local_artifact_registry.get_record(local_id)
            if record is None:
                availability = "missing"
            elif (
                record.get("principal_user_id") != identity.user_id
                or record.get("principal_endpoint_id")
                != identity.local_device_id
            ):
                availability = "permission_required"
            elif record.get("lifecycle_status") != "active":
                availability = "missing"
            elif (
                int(record.get("record_revision", 0) or 0)
                != expected_revision
                or str(
                    dict(record.get("source_version", {})).get(
                        "full_content_digest", ""
                    )
                )
                != expected_hash
            ):
                availability = "stale"
            else:
                owner_scope = (
                    self.scope_directory.resolve_owner_private_scope(
                        AuthenticatedPrincipal.from_identity(identity)
                    )
                )
                views = [
                    dict(item)
                    for item in dict(record.get("route_views", {})).values()
                    if item.get("route_scope") == "user_distillation"
                    and item.get("scope_ref") == owner_scope.scope_ref
                    and item.get("lifecycle_status") == "active"
                    and int(item.get("source_record_revision", 0) or 0)
                    == expected_revision
                    and item.get("full_content_digest") == expected_hash
                ]
                claim = dict(
                    dict(record.get("route_claims", {})).get(
                        "user_distillation", {}
                    )
                )
                expected_endpoint_ref = stable_id(
                    "endpoint-artifact-binding",
                    f"{identity.user_id}:{identity.local_device_id}:{local_id}",
                )
                supplied_endpoint_ref = str(
                    artifact_ref.get("endpoint_scoped_binding_ref", "")
                )
                active_bindings = [
                    dict(item)
                    for item in record.get("bindings", [])
                    if item.get("binding_status") == "active"
                    and item.get("binding_id")
                ]
                exact_binding = len(active_bindings) == 1
                if artifact_ref_kind == "local_artifact":
                    exact_binding = (
                        exact_binding
                        and supplied_endpoint_ref == expected_endpoint_ref
                    )
                else:
                    view = views[0] if len(views) == 1 else {}
                    canonical = dict(
                        dict(record.get("canonical_views", {})).get(
                            str(view.get("artifact_view_id", "")),
                            {},
                        )
                    )
                    exact_binding = exact_binding and bool(canonical) and (
                        canonical.get("status") == "bound"
                        and canonical.get("artifact_view_id")
                        == view.get("artifact_view_id")
                        and int(
                            canonical.get("artifact_view_revision", 0) or 0
                        )
                        == int(view.get("view_revision", 0) or 0)
                        and canonical.get("route_scope")
                        == artifact_ref.get("route_scope")
                        == "user_distillation"
                        and canonical.get("view_scope_ref")
                        == artifact_ref.get("governed_scope_ref")
                        == owner_scope.scope_ref
                        and canonical.get("canonical_resource_id")
                        == artifact_ref.get("canonical_resource_id")
                        and canonical.get("canonical_view_id")
                        == artifact_ref.get("canonical_view_id")
                        and int(
                            canonical.get("canonical_view_revision", 0) or 0
                        )
                        == int(
                            artifact_ref.get("canonical_view_revision", 0)
                            or 0
                        )
                        and int(
                            canonical.get("canonical_record_revision", 0)
                            or 0
                        )
                        == int(
                            component.get(
                                "expected_canonical_artifact_record_revision",
                                0,
                            )
                            or 0
                        )
                        and int(
                            canonical.get("accepted_local_record_revision", 0)
                            or 0
                        )
                        == expected_revision
                        and canonical.get("canonical_content_digest")
                        == expected_hash
                        and canonical.get("source_binding_id")
                        and int(
                            canonical.get("source_binding_revision", 0) or 0
                        )
                        > 0
                    )
                if (
                    len(views) != 1
                    or claim.get("claim_type")
                    != "method_component_ref"
                    or not exact_binding
                ):
                    availability = "stale"
                elif operation == "availability":
                    availability = "available"
                    payload = {
                        "available_read_operations": [
                            "summary",
                            "search",
                            "line_range",
                            "full_text",
                        ]
                    }
                else:
                    locator = self.local_artifact_registry.resolve_locator(
                        local_id
                    )
                    try:
                        version, encoded = stable_full_file_snapshot(
                            Path(locator),
                            excerpt_bytes=int(
                                dict(record.get("source_version", {})).get(
                                    "file_size", 0
                                )
                                or 0
                            ),
                        )
                        if version.full_content_digest != expected_hash:
                            raise ArtifactStableReadError(
                                "component_digest_changed"
                            )
                        content = encoded.decode("utf-8")
                    except (ArtifactStableReadError, OSError, UnicodeError):
                        availability = "stale"
                    else:
                        availability = "available"
                        projection = dict(views[0].get("projection", {}))
                        summary = str(
                            dict(projection.get("content_index", {})).get(
                                "summary", ""
                            )
                            or projection.get("description", "")
                        )
                        payload = _local_progressive_read_payload(
                            content,
                            summary=summary,
                            operation=operation,
                            query=query,
                            start_line=start_line,
                            line_count=line_count,
                            max_results=max_results,
                            max_bytes=int(
                                self.state.get_policies().max_read_bytes
                            ),
                        )
                if availability == "available":
                    payload.update(
                        {
                            "artifact_record_revision": expected_revision,
                            "full_content_digest": expected_hash,
                            "source_boundary": "local_artifact_owner_private",
                        }
                    )
        next_action = "continue"
        if availability != "available":
            next_action = {
                "replaceable": "use_substitution_contract",
                "optional": "skip_optional_component",
            }.get(requiredness, "request_minimum_access_or_stop")
            payload = {}
        return {
            **safe,
            "availability_state": availability,
            "next_action": next_action,
            "requested_operation": operation,
            "content_loaded": bool(
                availability == "available"
                and operation != "availability"
                and (
                    "content" in payload
                    or "matches" in payload
                    or "lines" in payload
                )
            ),
            **payload,
        }

    def resolve_design_artifact_member(
        self,
        parent_exact_selector: Mapping[str, Any],
        member_canonical_view_id: str,
        *,
        operation: str,
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> dict[str, Any]:
        validated_parent = validate_exact_resource_selector(
            parent_exact_selector,
            expected_resource_id=str(
                parent_exact_selector.get("resource_id", "")
            ),
        )
        if validated_parent["plane"] != "generated":
            raise ValueError(
                "design_member_parent_generated_selector_required"
            )
        if (
            not isinstance(member_canonical_view_id, str)
            or re.fullmatch(
                r"cview_[A-Za-z0-9_.-]{1,185}",
                member_canonical_view_id,
            )
            is None
        ):
            raise ValueError("design_member_canonical_view_id_required")
        if operation not in {
            "availability",
            "summary",
            "search",
            "line_range",
            "full_text",
        }:
            raise ValueError("design_member_operation_invalid")
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="design_member_query",
            )
        if operation in {"line_range", "full_text"} and (
            isinstance(start_line, bool)
            or not isinstance(start_line, int)
            or start_line < 1
            or isinstance(line_count, bool)
            or not isinstance(line_count, int)
            or not 1 <= line_count <= 500
        ):
            raise ValueError("design_member_line_range_invalid")
        if (
            isinstance(max_results, bool)
            or not isinstance(max_results, int)
            or not 1 <= max_results <= 50
        ):
            raise ValueError("design_member_max_results_invalid")
        identity = self.state.get_identity()
        if identity is None:
            return identity_required_for_central_usage(
                query=member_canonical_view_id
            )
        if not self.state.get_policies().team_broker_enabled:
            return {
                "status": "disabled",
                "reason": "team_broker_disabled",
                "parent_exact_selector": dict(validated_parent),
                "member_canonical_view_id": member_canonical_view_id,
                "operation": operation,
            }
        request = {
            "parent_exact_selector": dict(validated_parent),
            "member_canonical_view_id": member_canonical_view_id,
            "operation": operation,
            **(
                {"query": query, "max_results": max_results}
                if operation == "search"
                else {}
            ),
            **(
                {"start_line": start_line, "line_count": line_count}
                if operation in {"line_range", "full_text"}
                else {}
            ),
        }
        result = dict(self.team.resolve_design_artifact_member(request))
        if not self._design_member_response_echoes_request(
            result,
            parent=validated_parent,
            member_canonical_view_id=member_canonical_view_id,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        ):
            result = {
                "status": "stale",
                "reason": "design_member_exact_echo_mismatch",
                "parent_exact_selector": dict(validated_parent),
                "member_canonical_view_id": member_canonical_view_id,
                "operation": operation,
                "result": {
                    "status": "stale",
                    "availability_state": "stale",
                    "reason": "design_member_exact_echo_mismatch",
                    "resource_id": member_canonical_view_id,
                    "operation": operation,
                    "content_loaded": False,
                },
                "parent_body_read": False,
            }
        nested = result.get("result", {})
        nested_status = (
            str(nested.get("status", ""))
            if isinstance(nested, Mapping)
            else ""
        )
        self.audit.record(
            "resolve_design_artifact_member",
            identity.user_id,
            operation,
            "allow"
            if nested_status in {"available", "readable_now"}
            else "deny",
            str(result.get("reason", nested_status)),
            payload={
                "parent_resource_id": str(
                    validated_parent["resource_id"]
                ),
                "member_canonical_view_id": member_canonical_view_id,
                "operation": operation,
            },
        )
        return result

    @staticmethod
    def _design_member_response_echoes_request(
        response: Mapping[str, Any],
        *,
        parent: Mapping[str, Any],
        member_canonical_view_id: str,
        operation: str,
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> bool:
        return validate_design_member_response(
            response,
            parent=parent,
            member_canonical_view_id=member_canonical_view_id,
            operation=operation,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        )

    def inspect_context_resource(
        self,
        resource_id: str,
        workspace_path: str = ".",
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        current_workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resource, selection_error, selected = self._resolve_selected_resource(
            resource_id,
            identity=identity,
            workspace=current_workspace,
            exact_selector=exact_selector,
        )
        if selection_error is not None:
            return selection_error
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
        result = {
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
                current_workspace,
                self._local_file_reference_for(
                    resource,
                    identity,
                    current_workspace,
                ),
            ),
            "next_actions": ["check_context_access", "read_context_resource", "get_context_pack", "request_context_access"],
        }
        if selected is not None:
            result["exact_selector"] = selected
        return result

    def check_context_access(
        self,
        resource_id: str,
        workspace_path: str = ".",
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resource, selection_error, selected = self._resolve_selected_resource(
            resource_id,
            identity=identity,
            workspace=workspace,
            exact_selector=exact_selector,
        )
        if selection_error is not None:
            return selection_error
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
        if selected is not None:
            base["exact_selector"] = selected
        if requires_confirmation_for_risks(risks):
            base["requires_user_confirmation"] = True
        if (
            resource.content_strategy.mode == "reference_only"
            and not is_generated_asset_projection(resource)
        ):
            return {"status": "summary_only", "content_strategy": resource.content_strategy.mode, **base}
        return {"status": "readable_now", "content_strategy": resource.content_strategy.mode, **base}

    def read_context_resource(
        self,
        resource_id: str = "",
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
        workspace_path: str = ".",
        exact_selector: Mapping[str, Any] | None = None,
        issue_composer_handle: bool = True,
        assist_source: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if assist_source is not None:
            if resource_id or exact_selector is not None:
                return {"status": "invalid_request", "reason": "assist_source_excludes_resource_selector"}
            parent_source = dict(assist_source)
            member_id = parent_source.pop("member_canonical_view_id", None)
            if member_id is not None and (
                not isinstance(member_id, str)
                or re.fullmatch(r"cview_[A-Za-z0-9_.-]{1,185}", member_id) is None
            ):
                return {"status": "invalid_request", "reason": "assist_source_member_invalid"}
            resolved = self.assist_orchestrator.resolve_source_read(
                parent_source,
                workspace_path=workspace_path,
            )
            if resolved["status"] != "ok":
                return resolved
            if member_id is not None:
                if resolved["exact_selector"].get("plane") != "generated":
                    return {"status": "invalid_request", "reason": "assist_source_member_requires_design_note"}
                membership = self.resolve_design_artifact_member(
                    resolved["exact_selector"], member_id, operation="availability"
                )
                member_result = membership.get("result", {})
                if (
                    member_result.get("status") not in {"available", "owner_offline"}
                    or not isinstance(membership.get("artifact_exact_selector"), Mapping)
                ):
                    return {
                        "status": member_result.get("status", membership.get("status", "stale")),
                        "reason": member_result.get("reason", membership.get("reason", "design_member_unavailable")),
                        "assist_source": dict(assist_source),
                    }
                resolved = {
                    **resolved,
                    "resource_id": member_id,
                    "exact_selector": dict(membership["artifact_exact_selector"]),
                }
            result = self.read_context_resource(
                resource_id=resolved["resource_id"],
                exact_selector=resolved["exact_selector"],
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
                workspace_path=workspace_path,
                issue_composer_handle=False,
            )
            result.pop("exact_selector", None)
            result.pop("resource_id", None)
            result["assist_source"] = dict(assist_source)
            result["source_freshness"] = resolved["source_freshness"]
            result["must_not_claim"] = list(dict.fromkeys([
                *result.get("must_not_claim", []), *resolved["must_not_claim"],
            ]))
            for document in result.get("linked_documents", {}).get("items", []):
                member = document["source_read"]["arguments"]["member_canonical_view_id"]
                document["source_read"] = {
                    "tool": "read_context",
                    "arguments": {
                        "assist_source": {**parent_source, "member_canonical_view_id": member},
                        "workspace_path": workspace_path,
                        "operation": "full_text",
                    },
                }
            return result
        if not resource_id:
            return {"status": "invalid_request", "reason": "resource_or_assist_source_required"}
        if operation == "search":
            validate_search_query(
                query,
                allow_empty=False,
                reason_prefix="resource_read_query",
            )
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_id": resource_id}
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resource, selection_error, selected = self._resolve_selected_resource(
            resource_id,
            identity=identity,
            workspace=workspace,
            exact_selector=exact_selector,
        )
        if selection_error is not None:
            return selection_error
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
                exact_selector=selected,
            )
        result.update(progressive_read_claim_guard(result, operation))
        result["title"] = resource.title
        cache_update = self._upsert_resource_read_fingerprint(resource, identity, result, operation)
        result["usage_guidance"] = resource_usage_guidance(resource, identity, workspace, local_reference)
        result["source_fingerprint_cache"] = cache_update
        result["allowed_next_actions"] = ["inspect_context_resource", "get_context_pack", "request_context_access"]
        if selected is not None:
            result["exact_selector"] = selected
            identity_projection = (
                design_identity_projection_for_exact_read(resource, selected)
                if str(result.get("status", ""))
                in {"ok", "readable_now", "summary_only"}
                else None
            )
            if identity_projection is not None:
                result["design_identity_projection"] = identity_projection
            if (
                resource.resource_type == "design_evolution"
                and selected.get("plane") == "generated"
                and result.get("status") in {"readable_now", "summary_only"}
            ):
                result["linked_documents"] = self._design_linked_documents(
                    resource, selected
                )
        if issue_composer_handle and selected is not None:
            result = self._attach_assist_central_source_handle(
                result,
                selector=selected,
                workspace=workspace,
                operation=operation,
                start_line=start_line,
                line_count=line_count,
            )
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

    @staticmethod
    def _design_linked_documents(
        resource: ResourceManifest, selector: Mapping[str, Any]
    ) -> dict[str, Any]:
        metadata = resource.source.metadata
        members = metadata.get("artifact_members", [])
        items = [
            {
                "title": str(member.get("title", "")),
                "relative_path": safe_design_member_binding_display(member.get("binding_display", "")),
                "document_role": str(member.get("document_role", "unknown")),
                "source_read": {
                    "tool": "resolve_design_artifact_member_tool",
                    "arguments": {
                        "parent_exact_selector": dict(selector),
                        "member_canonical_view_id": str(member["canonical_view_id"]),
                        "operation": "full_text",
                    },
                },
            }
            for member in members[:20]
            if isinstance(member, Mapping)
            and str(member.get("canonical_view_id", "")).startswith("cview_")
        ]
        total = int(metadata.get("artifact_member_count", len(members)) or 0)
        truncated = bool(metadata.get("artifact_members_truncated")) or total > len(items)
        return {
            "status": "partial" if truncated else "linked" if items else "none_recorded",
            "items": items,
            "total": total,
            "truncated": truncated,
            "relation": "documents_attached_to_this_note_revision",
            "message": (
                "关联清单尚未完整披露，不能据此断言没有关联文档；设计演进正文仍可读取。"
                if truncated else
                "关联文档按本记录的版本固定，读取时会重新检查文档权限和版本。"
                if items else
                "该设计记录未登记独立文档；仍可读取设计演进记录正文。"
            ),
        }

    def _attach_assist_central_source_handle(
        self,
        result: Mapping[str, Any],
        *,
        selector: Mapping[str, Any],
        workspace: Any,
        operation: str,
        start_line: int,
        line_count: int,
    ) -> dict[str, Any]:
        response = dict(result)
        if str(response.get("status", "")) != "readable_now":
            return response
        if operation == "full_text":
            ranges = [
                {
                    "range_kind": "full",
                    "range_ref": "full",
                    "start": 0,
                    "end": 0,
                }
            ]
        elif operation == "line_range":
            if response.get("range_complete") is False:
                return response
            actual_start = response.get("start_line", start_line)
            actual_end = response.get("end_line")
            if (
                isinstance(actual_start, bool)
                or not isinstance(actual_start, int)
                or actual_start < 1
                or isinstance(actual_end, bool)
                or not isinstance(actual_end, int)
                or actual_end < actual_start
            ):
                actual_end = start_line + line_count - 1
            ranges = [
                {
                    "range_kind": "line_range",
                    "range_ref": f"lines:{actual_start}-{actual_end}",
                    "start": actual_start,
                    "end": actual_end + 1,
                }
            ]
        else:
            return response
        if workspace is None or not bool(getattr(workspace, "enabled", False)):
            return response
        project_context = self.get_public_project_work_context(
            workspace_path=str(workspace.root_path),
            query="",
            limit=1,
            include_authorized_source_handles=False,
        )
        project = project_context.get("project")
        if not isinstance(project, Mapping):
            return response
        try:
            handle = self.assist_catalog_source_issuer.issue_central_exact_resource(
                workspace_id=str(workspace.workspace_id),
                project_id=str(project.get("project_id", "")),
                exact_selector=selector,
                allowed_ranges=ranges,
                authorized_project_context=project_context,
            )
            response["authorized_source_handle"] = handle.to_dict()
            response["authorized_source_handle_status"] = "ready"
        except Exception as exc:
            response["authorized_source_handle_status"] = "unavailable"
            response["authorized_source_handle_reason"] = (
                _assist_catalog_composer_failure(
                    "request_rejected", exc
                )["reason"]
            )
        return response

    def get_context_pack(
        self,
        resource_ids: list[str],
        task: str = "当前任务",
        load_mode: str = "full_text",
        scope: str = "workspace",
        workspace_path: str = ".",
        activation: str = "confirmed_by_user",
        max_tokens: int = 6000,
        exact_selectors: list[Mapping[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if (
            isinstance(max_tokens, bool)
            or not isinstance(max_tokens, int)
            or max_tokens <= 0
        ):
            return {
                "status": "invalid_request",
                "reason": (
                    "context_pack_max_tokens_positive_integer_required"
                ),
                "resource_ids": list(resource_ids),
            }
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "resource_ids": resource_ids}
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        loaded: list[tuple[ResourceManifest, ReadResult]] = []
        skipped: list[dict[str, Any]] = []
        local_file_references: list[dict[str, Any]] = []
        selector_index, selector_error = index_exact_selectors(
            resource_ids,
            exact_selectors,
        )
        if selector_error is not None:
            return selector_error
        duplicate_canonical_paths = exact_local_canonical_pack_suppressions(
            resource_ids,
            selector_index,
            self.local_artifact_registry,
        )
        for resource_id in resource_ids:
            if resource_id in duplicate_canonical_paths:
                skipped.append(
                    {
                        "resource_id": resource_id,
                        "status": "deduplicated",
                        "reason": "exact_local_artifact_primary",
                        "selected_resource_id": duplicate_canonical_paths[
                            resource_id
                        ],
                        "does_not_load_duplicate": True,
                    }
                )
                continue
            resource, selection_error, selected = self._resolve_selected_resource(
                resource_id,
                identity=identity,
                workspace=workspace,
                exact_selector=selector_index.get(resource_id),
            )
            if selection_error is not None:
                skipped.append(
                    {
                        "resource_id": resource_id,
                        "status": selection_error.get("status", "invalid_request"),
                        "reason": selection_error.get(
                            "reason", selection_error.get("status", "invalid_request")
                        ),
                    }
                )
                continue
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
            result = self._read_resource(
                resource,
                identity,
                workspace,
                load_mode=load_mode,
                exact_selector=selected,
            )
            if result.status == "readable_now":
                loaded.append((resource, result))
            elif result.status == "summary_only" and result.content:
                loaded.append((resource, result))
            else:
                skipped.append(
                    {
                        "resource_id": resource_id,
                        "status": result.status,
                        "reason": result.reason or result.status,
                        "fallback": (
                            "summary"
                            if resource.content_index.summary
                            else ""
                        ),
                    }
                )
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

    def create_work_intent(
        self,
        *,
        command_id: str,
        intent: dict[str, Any],
        intent_id: str = "",
        expected_revision: int = 0,
        workspace_path: str = ".",
        demo_paths: list[str] | None = None,
        evidence_paths: list[dict[str, str]] | None = None,
        include_local_changes: str = "none",
        change_paths: list[str] | None = None,
        include_related_repos: bool = False,
        include_binary_blobs: bool = True,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        policies = self.state.get_policies()
        if not policies.route_enabled:
            return {"status": "forbidden", "reason": "route_disabled"}
        workspace = self.state.find_workspace(
            workspace_path=Path(workspace_path),
            exact=True,
        )
        if workspace is None or not workspace.enabled:
            return {"status": "workspace_required", "reason": "work_intent_enabled_workspace_required"}
        cleaned_change_paths = [str(p).strip() for p in (change_paths or []) if str(p).strip()]
        bundle_mode = normalize_change_bundle_mode(
            include_local_changes,
            default=("paths" if cleaned_change_paths else "none"),
        )
        if cleaned_change_paths and bundle_mode == "none":
            bundle_mode = "paths"

        intent_payload = {**intent, "workspace_id": workspace.workspace_id}
        extra_media: list[dict[str, Any]] = []
        unresolved_change_paths: list[dict[str, str]] = []
        if bundle_mode != "none":
            from .change_bundle import build_local_change_bundle

            related_roots = [
                Path(ws.root_path)
                for ws in self.state.list_workspaces()
                if ws.enabled and ws.root_path and Path(ws.root_path).is_dir()
            ]
            bundle = build_local_change_bundle(
                workspace_root=Path(workspace.root_path),
                workspace_id=workspace.workspace_id,
                media_root=self.work_intents.media_root(identity.user_id),
                policies=policies,
                mode=bundle_mode,
                change_paths=cleaned_change_paths,
                related_roots=related_roots,
                include_related_repos=include_related_repos,
                include_binary_blobs=include_binary_blobs,
            )
            if bundle.get("status") != "ok":
                return {
                    "status": (
                        "no_local_changes_found"
                        if bundle.get("status") == "empty"
                        else str(bundle.get("status") or "error")
                    ),
                    "reason": str(bundle.get("reason") or "change_bundle_failed"),
                    "unresolved_change_paths": bundle.get("unresolved_paths", []),
                    "hint": "当前未检测到可打包的本地改动；可显式指定 change_paths，或将 include_local_changes 设为 'none' 仅发送文字意图。",
                }
            extra_media.append(bundle["media_entry"])
            intent_payload["change_bundle"] = bundle["summary"]
            unresolved_change_paths = list(bundle.get("unresolved_paths") or [])

        result = self.work_intents.create_or_update(
            command_id=command_id,
            owner_user_id=identity.user_id,
            payload=intent_payload,
            intent_id=intent_id,
            expected_revision=expected_revision,
            demo_paths=demo_paths,
            evidence_paths=evidence_paths,
            extra_media=extra_media or None,
            resolve_attachments=lambda paths: self._resolve_work_intent_attachments(identity, workspace, paths),
        )
        if unresolved_change_paths:
            result["unresolved_change_paths"] = unresolved_change_paths
        self.audit.record(
            "work_intent_create",
            identity.user_id,
            "work_intent",
            "allow",
            "work_intent_saved",
            resource_id=str(result.get("intent_id", "")),
            payload={
                "intent_type": result.get("intent_type", ""),
                "revision": result.get("revision", 0),
                **({"has_change_bundle": True} if extra_media else {}),
            },
        )
        return result

    def _resolve_work_intent_attachments(
        self, identity: Identity, workspace: WorkspaceRecord, paths: list[dict[str, str]]
    ) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[int]]:
        root = Path(workspace.root_path).resolve()
        registered_artifacts = []
        for resource in self.state.list_artifact_views():
            if (
                resource.workspace_id == workspace.workspace_id
                and resource.owner_user_id == identity.user_id
                and resource.source.locator
                and resource.source.metadata.get("governed_view_scope_ref")
            ):
                registered_artifacts.append(resource)
        selected = []
        media = {}
        media_bytes = 0
        unresolved = []
        for index, item in enumerate(paths):
            try:
                candidate = root / item["path"]
                if not candidate.is_relative_to(root) or ".." in candidate.parts:
                    raise ValueError("work_intent_attachment_outside_workspace")
                target = candidate.resolve()
                if not target.is_relative_to(root):
                    raise ValueError("work_intent_attachment_outside_workspace")
                media_type = MEDIA_TYPES.get(target.suffix.casefold(), "")
                role = item["role"]
                if media_type and (
                    role == "demo"
                    or role in {"image", "screenshot"} and media_type.startswith("image/")
                    or role == "video" and media_type.startswith("video/")
                ):
                    attachment = self._stage_work_intent_media(
                        identity, root, target, MEDIA_TOTAL_BYTES - media_bytes,
                    )
                    if attachment["media_id"] not in media:
                        media[attachment["media_id"]] = attachment
                        media_bytes += attachment["size_bytes"]
                    continue
                if role in {"image", "video"}:
                    raise ValueError("work_intent_media_type_unsupported")
                matches = [
                    resource for resource in registered_artifacts
                    if Path(resource.source.locator) == target
                ]
                if len(matches) != 1 or target.stat().st_size > MAX_PROGRESSIVE_SOURCE_BYTES:
                    raise ValueError("work_intent_attachment_unresolved")
                resource = matches[0]
                metadata = resource.source.metadata
                binding = self.local_artifact_registry.get_canonical_view_binding(
                    metadata["artifact_view_id"]
                )
                if (
                    not binding or binding["status"] != "bound"
                    or binding["artifact_view_revision"] != metadata["artifact_view_revision"]
                    or binding["accepted_local_record_revision"] != metadata["artifact_record_revision"]
                ):
                    raise ValueError("work_intent_attachment_unresolved")
                version, _ = stable_full_file_snapshot(target, excerpt_bytes=0, attempts=1)
                if version.full_content_digest != binding["canonical_content_digest"]:
                    raise ValueError("work_intent_attachment_stale")
                selector = validate_exact_resource_selector({
                    "selector_version": "exact_resource_selector.v1",
                    "plane": "artifact",
                    "resource_id": binding["canonical_view_id"],
                    "canonical_view_id": binding["canonical_view_id"],
                    "canonical_resource_id": binding["canonical_resource_id"],
                    "canonical_record_revision": binding["canonical_record_revision"],
                    "canonical_view_revision": binding["canonical_view_revision"],
                    "content_digest": binding["canonical_content_digest"],
                    "scope_ref": binding["view_scope_ref"],
                })
            except (ArtifactStableReadError, OSError, RuntimeError, ValueError):
                unresolved.append(index)
                continue
            attachment = {"exact_selector": selector, "role": item["role"]}
            if item["role"] != "demo":
                attachment["requirement_status"] = "illustrative"
            if attachment not in selected:
                selected.append(attachment)
        return selected, list(media.values()), unresolved

    def _stage_work_intent_media(
        self, identity: Identity, workspace_root: Path, path: Path, remaining: int,
    ) -> dict[str, Any]:
        policies = self.state.get_policies()
        if not path.is_file() or is_blocked(path, policies.blocked_patterns, [workspace_root]):
            raise ValueError("work_intent_media_source_unavailable")
        with path.open("rb") as source:
            version = os.fstat(source.fileno())
            if not 0 < version.st_size <= min(MEDIA_MAX_BYTES, remaining) or len(path.name) > 240:
                raise ValueError("work_intent_media_size_limit")

            def verify() -> None:
                current = path.stat()
                if (version.st_ino, version.st_size, version.st_mtime_ns) != (
                    current.st_ino, current.st_size, current.st_mtime_ns,
                ):
                    raise ValueError("work_intent_media_source_changed")

            media_id, _ = receive_media(
                source, self.work_intents.media_root(identity.user_id), version.st_size, verify=verify,
            )
        return {"media_id": media_id, "file_name": path.name, "size_bytes": version.st_size}

    def list_work_handoff_recipients(
        self,
        workspace_path: str = ".",
        *,
        workspace_id: str = "",
        include_self: bool = False,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        policies = self.state.get_policies()
        if not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "forbidden", "reason": "work_handoff_broker_disabled"}
        ws = (
            self.state.find_workspace(workspace_id=workspace_id)
            if str(workspace_id or "").strip()
            else self.state.find_workspace(workspace_path=Path(workspace_path or "."), exact=False)
        )
        if ws is None and not str(workspace_id or "").strip():
            enabled = [item for item in self.state.list_workspaces() if item.enabled]
            if len(enabled) == 1:
                ws = enabled[0]
        if ws is None or not ws.enabled:
            return {"status": "workspace_required", "reason": "work_intent_enabled_workspace_required"}
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_not_configured"}
        try:
            return self.team.list_work_handoff_members(
                ws.workspace_id, include_self=bool(include_self)
            )
        except HTTPError as exc:
            reason = http_error_reason(exc)
            code_status = "forbidden" if exc.code in {401, 403} else "central_unavailable"
            return {"status": code_status, "reason": reason}
        except (OSError, RequestBudgetExceeded):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_unavailable"}

    def handoff_work_intent(
        self,
        *,
        command_id: str,
        intent_id: str,
        recipients: list[dict[str, Any]],
        expected_revision: int,
        next_action: str = "",
        confirmed_by_user: bool = False,
        broadcast: bool = False,
        exclude_recipients: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        raw_recipients = list(recipients or [])
        is_broadcast = bool(broadcast) or any(
            isinstance(item, dict) and str(item.get("kind") or "").strip() == "broadcast"
            for item in raw_recipients
        )
        if is_broadcast and not any(
            isinstance(item, dict) and str(item.get("kind") or "").strip() == "broadcast"
            for item in raw_recipients
        ):
            raw_recipients.append({"kind": "broadcast", "ref": "all"})
        recipient_list = normalize_recipients(raw_recipients)
        exclude_list = [
            item
            for item in normalize_recipients(exclude_recipients or [])
            if item.get("kind") in {"user", "display_name"}
        ]
        if confirmed_by_user is not True:
            preview_payload: dict[str, Any] = {
                "status": "confirmation_required",
                "reason": "work_handoff_user_instruction_required",
                "guidance": (
                    "Confirm with the user before sending. If what the recipient should do is not already clear "
                    "from context, clarify explicitly (e.g. review/commit edits, take over dev/fix, query/run on "
                    "their machine/AI, or FYI-only 'notify') and reflect it in collaboration_mode, goal, and next_action."
                ),
            }
            if is_broadcast:
                preview_payload["broadcast"] = True
                try:
                    draft_preview = self.work_intents.get(owner_user_id=identity.user_id, intent_id=intent_id)
                    ws_preview = self.state.find_workspace(workspace_id=draft_preview["workspace_id"])
                    if ws_preview is not None and ws_preview.enabled:
                        resolved_preview = self._resolve_work_handoff_recipients(
                            ws_preview.workspace_id,
                            recipient_list,
                            exclude_recipients=exclude_list,
                            sender_user_id=identity.user_id,
                        )
                        if resolved_preview.get("status") == "ok":
                            members = resolved_preview.get("resolved_members") or []
                            preview_payload["target_recipients"] = members
                            preview_payload["recipient_count"] = len(members)
                except Exception:
                    pass
            return preview_payload
        if not self._work_handoff_upload_allowed():
            return {"status": "forbidden", "reason": "work_handoff_sharing_disabled"}
        if not recipient_list:
            return {"status": "needs_recipient", "reason": "work_handoff_recipient_required"}
        draft = self.work_intents.get(owner_user_id=identity.user_id, intent_id=intent_id)
        workspace = self.state.find_workspace(workspace_id=draft["workspace_id"])
        if workspace is None or not workspace.enabled:
            return {"status": "workspace_required", "reason": "work_intent_enabled_workspace_required"}
        resolution: dict[str, Any] = {}

        def resolve(target_recipients: list[dict[str, str]]) -> list[dict[str, str]]:
            resolved = self._resolve_work_handoff_recipients(
                workspace.workspace_id,
                target_recipients,
                exclude_recipients=exclude_list,
                sender_user_id=identity.user_id,
            )
            resolution.update(resolved)
            return resolved.get("recipients", []) if resolved.get("status") == "ok" else []

        try:
            result = self.work_intents.handoff(
                command_id=command_id,
                owner_user_id=identity.user_id,
                intent_id=intent_id,
                recipients=recipient_list,
                expected_revision=expected_revision,
                next_action=next_action,
                resolve_recipients=resolve,
            )
        except ValueError:
            if resolution and resolution.get("status") != "ok":
                return resolution
            raise
        resolved_recipients = resolution.get("recipients") or []
        if not resolved_recipients and result.get("handoff_id"):
            try:
                stored_rec = self.work_intents.handoff_record(identity.user_id, str(result["handoff_id"]))
                snap_recipients = (stored_rec.get("snapshot") or {}).get("recipients") or []
                resolved_recipients = [
                    item for item in snap_recipients if isinstance(item, dict) and item.get("kind") == "user"
                ]
            except Exception:
                resolved_recipients = []
        if not resolved_recipients:
            resolved_recipients = [
                item for item in recipient_list if item.get("kind") == "user"
            ]
        resolved_members = resolution.get("resolved_members") or [
            {"user_id": item["ref"]} for item in resolved_recipients
        ]
        self.audit.record(
            "work_intent_handoff",
            identity.user_id,
            "work_intent",
            "allow",
            "work_intent_handoff_queued",
            resource_id=intent_id,
            payload={
                "handoff_id": result.get("handoff_id", ""),
                "recipient_count": len(resolved_recipients),
                "broadcast": is_broadcast,
            },
        )
        delivery = self._deliver_work_handoff(identity, result["handoff_id"])
        try:
            intent_payload = draft.get("intent") if isinstance(draft.get("intent"), dict) else {}
            thread_id = str(intent_payload.get("thread_id") or result.get("handoff_id") or "")
            explicit_origin = (
                intent_payload.get("origin_session")
                if isinstance(intent_payload.get("origin_session"), dict)
                else None
            )
            self.collaboration.record_outbound_anchor(
                handoff_id=str(result.get("handoff_id") or ""),
                thread_id=thread_id,
                workspace_id=workspace.workspace_id,
                workspace_path=workspace.root_path,
                summary=str(intent_payload.get("title") or intent_payload.get("goal") or "")[:400],
                explicit_origin=explicit_origin,
            )
        except Exception:
            pass
        return {
            **result,
            **delivery,
            **({"broadcast": True} if is_broadcast else {}),
            "recipient_count": len(resolved_members),
            "recipients": resolved_members,
        }

    def _resolve_work_handoff_recipients(
        self,
        workspace_id: str,
        recipients: list[dict[str, str]],
        *,
        exclude_recipients: list[dict[str, str]] | None = None,
        sender_user_id: str = "",
    ) -> dict[str, Any]:
        names = [item["ref"] for item in recipients if item["kind"] == "display_name"]
        direct = [item for item in recipients if item["kind"] == "user"]
        has_broadcast = any(item["kind"] == "broadcast" for item in recipients)
        excludes = list(exclude_recipients or [])
        if not names and not has_broadcast and not excludes:
            return {
                "status": "ok",
                "recipients": direct,
                "resolved_members": [{"user_id": item["ref"]} for item in direct],
            }
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "unavailable", "reason": "work_handoff_recipient_lookup_unavailable"}

        resolved_users: list[dict[str, str]] = list(direct)
        member_profiles: dict[str, dict[str, Any]] = {}

        if has_broadcast:
            try:
                member_res = self.team.list_work_handoff_members(
                    workspace_id, include_self=False
                )
            except HTTPError as exc:
                return {"status": "unavailable", "reason": http_error_reason(exc)}
            except (OSError, RequestBudgetExceeded):
                return {"status": "unavailable", "reason": "work_handoff_broker_unavailable"}
            if member_res.get("status") != "ok":
                return member_res
            for member in member_res.get("members", []):
                if not isinstance(member, dict):
                    continue
                uid = str(member.get("user_id") or "").strip()
                if not uid:
                    continue
                member_profiles[uid] = member
                resolved_users.append({"kind": "user", "ref": uid})

        if names:
            try:
                result = self.team.resolve_work_handoff_recipients(workspace_id, names)
            except HTTPError as exc:
                return {"status": "unavailable", "reason": http_error_reason(exc)}
            except (OSError, RequestBudgetExceeded):
                return {"status": "unavailable", "reason": "work_handoff_broker_unavailable"}
            if result.get("status") == "ok":
                resolved_users.extend(result["recipients"])
            elif result.get("status") == "needs_recipient":
                return result
            else:
                return {"status": "unavailable", "reason": str(result.get("reason") or "work_handoff_recipient_lookup_unavailable")}

        excluded_uids: set[str] = {
            item["ref"] for item in excludes if item.get("kind") == "user"
        }
        if has_broadcast and sender_user_id:
            excluded_uids.add(sender_user_id)
        exclude_names = [
            item["ref"] for item in excludes if item.get("kind") == "display_name"
        ]
        if exclude_names:
            unmatched_exclude_names: list[str] = []
            for raw_name in exclude_names:
                norm = work_handoff_display_name(raw_name)
                matched_local = [
                    uid
                    for uid, prof in member_profiles.items()
                    if norm and work_handoff_display_name(prof.get("display_name") or "") == norm
                ]
                if matched_local:
                    excluded_uids.update(matched_local)
                else:
                    unmatched_exclude_names.append(raw_name)
            if unmatched_exclude_names:
                try:
                    ex_res = self.team.resolve_work_handoff_recipients(
                        workspace_id, unmatched_exclude_names
                    )
                    if ex_res.get("status") == "ok":
                        for item in ex_res.get("recipients", []):
                            if isinstance(item, dict) and item.get("ref"):
                                excluded_uids.add(str(item["ref"]))
                except Exception:
                    pass

        deduped: list[dict[str, str]] = []
        seen_uids: set[str] = set()
        for item in resolved_users:
            uid = str(item.get("ref") or "").strip()
            if not uid or uid in excluded_uids or uid in seen_uids:
                continue
            seen_uids.add(uid)
            deduped.append({"kind": "user", "ref": uid})

        if not deduped:
            return {
                "status": "no_eligible_recipients",
                "reason": (
                    "work_handoff_broadcast_no_other_members"
                    if has_broadcast
                    else "work_handoff_recipient_required"
                ),
                "workspace_id": workspace_id,
            }

        resolved_members: list[dict[str, Any]] = []
        for item in deduped:
            uid = item["ref"]
            prof = member_profiles.get(uid)
            if prof:
                resolved_members.append(
                    {
                        "user_id": uid,
                        "display_name": str(prof.get("display_name") or ""),
                        "job_title": str(prof.get("job_title") or ""),
                        "online": bool(prof.get("online", False)),
                    }
                )
            else:
                resolved_members.append({"user_id": uid})
        return {
            "status": "ok",
            "recipients": deduped,
            "resolved_members": resolved_members,
        }

    def _work_handoff_upload_allowed(self) -> bool:
        policies = self.state.get_policies()
        return all((
            policies.route_enabled, policies.team_broker_enabled,
            policies.share_enabled, policies.upload_enabled,
        ))

    def _sync_work_handoffs(self, identity: Identity) -> dict[str, Any]:
        if not self._work_handoff_upload_allowed():
            return {"status": "skipped", "reason": "work_handoff_sharing_disabled"}
        deliveries = [
            self._deliver_work_handoff(identity, handoff_id)
            for handoff_id in self.work_intents.pending_handoffs(identity.user_id)
        ]
        return {
            "status": "ok",
            "delivered": sum(item["handoff_status"] == "delivered" for item in deliveries),
            "pending": sum(item["handoff_status"] == "pending" for item in deliveries),
            "rejected": sum(item["handoff_status"] == "rejected" for item in deliveries),
        }

    def _deliver_work_handoff(self, identity: Identity, handoff_id: str) -> dict[str, Any]:
        record = self.work_intents.handoff_record(identity.user_id, handoff_id)
        state, reason = record["handoff_status"], record["reason"]
        if state == "pending":
            snapshot = record["snapshot"]
            workspace = self.state.find_workspace(workspace_id=snapshot["workspace_id"])
            if not self._work_handoff_upload_allowed() or workspace is None or not workspace.enabled:
                reason = "work_handoff_sharing_or_workspace_disabled"
            elif isinstance(self.team, HttpTeamBrokerClient):
                try:
                    media = snapshot["intent"].get("media")
                    if media:
                        receipt = self.team.submit_work_handoff_media(
                            snapshot, self.work_intents.media_root(identity.user_id),
                        )
                    else:
                        receipt = self.team.submit_work_handoff(snapshot)
                except HTTPError as exc:
                    reason = http_error_reason(exc)
                    if exc.code in {400, 403, 409, 413} or reason in {
                        "governed_scope_access_required", "governed_scope_revoked",
                        "work_handoff_artifact_unavailable", "work_handoff_id_unavailable",
                        "work_handoff_recipient_access_required",
                    }:
                        state = "rejected"
                except (OSError, RequestBudgetExceeded):
                    reason = "work_handoff_broker_unavailable"
                else:
                    if (
                        receipt.get("status") == "ok"
                        and receipt.get("handoff_id") == handoff_id
                        and receipt.get("handoff_status") == "delivered"
                    ):
                        state, reason = "delivered", ""
                    elif receipt.get("status") == "conflict":
                        state, reason = "rejected", "work_handoff_id_conflict"
                    elif receipt.get("status") == "rejected":
                        state, reason = "rejected", str(receipt.get("reason", "work_handoff_media_rejected"))
                    else:
                        reason = "work_handoff_receipt_invalid"
            else:
                reason = "work_handoff_broker_not_configured"
            self.work_intents.record_delivery(identity.user_id, handoff_id, state, reason)
            current = self.work_intents.handoff_record(identity.user_id, handoff_id)
            state, reason = current["handoff_status"], current["reason"]
        return {
            "status": {"pending": "queued", "delivered": "ok", "rejected": "rejected"}[state],
            "handoff_status": state,
            "reason": reason,
        }

    def read_work_intent(
        self,
        intent_id: str = "",
        handoff_id: str = "",
        media_id: str = "",
        *,
        auto_extract_bundle: bool = True,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        if bool(intent_id) == bool(handoff_id):
            raise ValueError("work_intent_exactly_one_read_id_required")
        if media_id and not handoff_id:
            raise ValueError("work_intent_media_requires_handoff_id")
        if intent_id:
            return self.work_intents.get(owner_user_id=identity.user_id, intent_id=intent_id)
        work_intent_id(handoff_id)
        result = self._read_central_work_handoff(handoff_id=handoff_id)
        if result.get("status") != "ok":
            return result
        root = self.paths.runtime / "work-intents" / "media-incoming" / stable_id("receiver", identity.user_id)
        if not media_id:
            bundle_meta = result.get("intent", {}).get("change_bundle") if isinstance(result.get("intent"), dict) else None
            if auto_extract_bundle and isinstance(bundle_meta, dict) and bundle_meta.get("media_id"):
                bundle_mid = str(bundle_meta["media_id"])
                bundle_item = next(
                    (
                        item
                        for item in result["intent"].get("media", [])
                        if isinstance(item, dict) and item.get("media_id") == bundle_mid
                    ),
                    None,
                )
                if bundle_item is not None:
                    try:
                        dl = self.team.download_work_handoff_media(handoff_id, bundle_item, root)
                        if dl.get("status") == "ok" and dl.get("local_path"):
                            from .change_bundle import extract_change_bundle

                            extracted = extract_change_bundle(
                                Path(dl["local_path"]),
                                root / f"{bundle_mid[:16]}_bundle",
                            )
                            if extracted.get("status") == "ok":
                                result["change_bundle_extracted"] = extracted
                    except (ValueError, OSError):
                        result["change_bundle_extract_error"] = "work_handoff_change_bundle_download_failed"
            return result
        validate_media_id(media_id)
        selected = next((item for item in result["intent"].get("media", []) if item["media_id"] == media_id), None)
        if selected is None:
            return {"status": "not_found", "reason": "work_handoff_media_not_found"}
        try:
            downloaded = self.team.download_work_handoff_media(handoff_id, selected, root)
        except (ValueError, OSError):
            return {"status": "unavailable", "reason": "work_handoff_media_download_failed"}
        if downloaded.get("status") == "ok" and downloaded.get("local_path") and is_change_bundle_media(selected):
            try:
                from .change_bundle import extract_change_bundle

                extracted = extract_change_bundle(
                    Path(downloaded["local_path"]),
                    root / f"{selected['media_id'][:16]}_bundle",
                )
                if extracted.get("status") == "ok":
                    downloaded["change_bundle_extracted"] = extracted
                    downloaded["extracted_dir"] = extracted["extracted_dir"]
                    downloaded["manifest_path"] = extracted["manifest_path"]
                    downloaded["summary_path"] = extracted["summary_path"]
                    downloaded["patch_files"] = extracted["patch_files"]
                    downloaded["diff_files"] = extracted["diff_files"]
                    downloaded["blob_files"] = extracted["blob_files"]
            except (ValueError, OSError):
                downloaded["change_bundle_extract_error"] = "change_bundle_extract_failed"
        return downloaded

    def list_work_intents(
        self,
        statuses: list[str] | None = None,
        limit: int = 20,
        direction: str = "drafts",
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        if direction == "incoming" and not statuses:
            return self._read_central_work_handoff(limit=limit)
        if direction != "drafts":
            raise ValueError("work_intent_list_filter_invalid")
        return self.work_intents.list(
            owner_user_id=identity.user_id,
            statuses=statuses,
            limit=limit,
        )

    def _read_central_work_handoff(self, handoff_id: str = "", limit: int = 20) -> dict[str, Any]:
        policies = self.state.get_policies()
        if not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "forbidden", "reason": "work_handoff_broker_disabled"}
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_not_configured"}
        try:
            if handoff_id:
                return self.team.read_work_handoff(handoff_id)
            return self.team.list_work_handoffs(limit)
        except HTTPError as exc:
            reason = http_error_reason(exc)
            status = "forbidden" if exc.code in {401, 403} else "central_unavailable"
            return {"status": status, "reason": reason}
        except (OSError, RequestBudgetExceeded):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_unavailable"}

    def update_work_handoff_status(
        self,
        handoff_id: str,
        status: str,
        note: str = "",
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        work_intent_id(handoff_id)
        policies = self.state.get_policies()
        if not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "forbidden", "reason": "work_handoff_broker_disabled"}
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_not_configured"}
        try:
            result = self.team.update_work_handoff_status(handoff_id, status, note)
        except HTTPError as exc:
            reason = http_error_reason(exc)
            code_status = "forbidden" if exc.code in {401, 403} else "central_unavailable"
            return {"status": code_status, "reason": reason}
        except (OSError, RequestBudgetExceeded):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_unavailable"}
        clean_status = str(status or "").strip().lower()
        if result.get("status") == "ok" and clean_status in {"acknowledged", "resolved"}:
            try:
                self.collaboration.store.mark_handoff_notifications_handled(
                    handoff_id,
                    status=clean_status,
                    include_previews=False,
                )
            except Exception:
                pass
        return result

    @property
    def collaboration(self) -> Any:
        coord = getattr(self, "_collaboration_coordinator", None)
        if coord is None:
            from .collaboration_runtime import CollaborationCoordinator

            coord = CollaborationCoordinator(self)
            self._collaboration_coordinator = coord
        return coord

    def _ensure_central_team_client(self) -> None:
        if not isinstance(self.team, HttpTeamBrokerClient):
            self.runtime_config = load_runtime_config(self.paths)
            central_url = broker_url(self.runtime_config)
            central_token = broker_token(self.runtime_config)
            if central_url:
                self.team = HttpTeamBrokerClient(central_url, central_token)
                self.owner_endpoint_url = owner_endpoint_url(self.runtime_config, central_url)
                self.owner_endpoint_token = owner_endpoint_token(self.runtime_config)
                if not self.owner_endpoint_token:
                    from ..service_manager import configure_service_token

                    self.owner_endpoint_token = configure_service_token(self.paths, "sidecar")
        self.refresh_identity_binding()

    def reply_work_handoff(
        self,
        *,
        handoff_id: str,
        summary: str = "",
        details: str = "",
        status_hint: str = "replied",
        execution_agent: str = "",
        execution_mode: str = "",
        remote_session_id: str = "",
        audit_prompt_sha256: str = "",
        reply_id: str = "",
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        work_intent_id(handoff_id)
        policies = self.state.get_policies()
        if not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "forbidden", "reason": "work_handoff_broker_disabled"}
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_not_configured"}
        rid = str(reply_id or "").strip() or make_id("work-reply")
        payload: dict[str, Any] = {
            "reply_id": rid,
            "handoff_id": handoff_id,
            "summary": summary or (details[:400] if details else ""),
            "details": details,
            "status_hint": status_hint or "replied",
        }
        if execution_agent:
            payload["execution_agent"] = execution_agent
        if execution_mode:
            payload["execution_mode"] = execution_mode
        if remote_session_id:
            payload["remote_session_id"] = remote_session_id
        if audit_prompt_sha256:
            payload["audit_prompt_sha256"] = audit_prompt_sha256
        try:
            result = self.team.submit_work_handoff_reply(payload)
        except HTTPError as exc:
            reason = http_error_reason(exc)
            code_status = "forbidden" if exc.code in {401, 403} else "central_unavailable"
            return {"status": code_status, "reason": reason}
        except (OSError, RequestBudgetExceeded):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_unavailable"}
        self.audit.record(
            "work_intent_reply",
            identity.user_id,
            "work_intent",
            "allow" if result.get("status") == "ok" else "deny",
            str(result.get("reason") or result.get("status") or ""),
            resource_id=handoff_id,
            payload={
                "reply_id": rid,
                "status_hint": payload["status_hint"],
                "execution_agent": execution_agent,
                "execution_mode": execution_mode,
                "remote_session_id": remote_session_id,
                "audit_prompt_sha256": audit_prompt_sha256,
            },
        )
        if result.get("status") == "ok":
            try:
                self.collaboration.store.mark_handoff_notifications_handled(
                    handoff_id,
                    status="replied",
                    include_previews=True,
                )
            except Exception:
                pass
        return result

    def list_work_handoff_replies(self, limit: int = 20) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        policies = self.state.get_policies()
        if not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "forbidden", "reason": "work_handoff_broker_disabled"}
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_not_configured"}
        try:
            return self.team.list_work_handoff_replies(limit)
        except HTTPError as exc:
            reason = http_error_reason(exc)
            code_status = "forbidden" if exc.code in {401, 403} else "central_unavailable"
            return {"status": code_status, "reason": reason}
        except (OSError, RequestBudgetExceeded):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_unavailable"}

    def read_work_handoff_thread(self, thread_id: str) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required"}
        work_intent_id(thread_id)
        policies = self.state.get_policies()
        if not policies.route_enabled or not policies.team_broker_enabled:
            return {"status": "forbidden", "reason": "work_handoff_broker_disabled"}
        self._ensure_central_team_client()
        if not isinstance(self.team, HttpTeamBrokerClient):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_not_configured"}
        try:
            return self.team.read_work_handoff_thread(thread_id)
        except HTTPError as exc:
            reason = http_error_reason(exc)
            code_status = "forbidden" if exc.code in {401, 403} else "central_unavailable"
            return {"status": code_status, "reason": reason}
        except (OSError, RequestBudgetExceeded):
            return {"status": "central_unavailable", "reason": "work_handoff_broker_unavailable"}

    def receive_owner_notification(
        self,
        notification: dict[str, Any],
        *,
        spawn_ui: bool = True,
    ) -> dict[str, Any]:
        return self.collaboration.on_incoming_notification(notification, spawn_ui=spawn_ui)

    def poll_collaboration_notifications(self, *, spawn_ui: bool = True) -> dict[str, Any]:
        return self.collaboration.poll_central_notifications(spawn_ui=spawn_ui)

    def pending_collaboration_notifications(self) -> dict[str, Any]:
        return self.collaboration.pending_popup_payload()

    def handle_collaboration_popup_action(
        self,
        payload: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.collaboration.handle_popup_action(payload, dry_run=dry_run)

    def handle_owner_cli_launch(
        self,
        payload: dict[str, Any],
        *,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.collaboration.handle_owner_cli_launch(payload, dry_run=dry_run)

    def handle_collaboration_launch_finished(
        self,
        payload: dict[str, Any],
        *,
        spawn_ui: bool = True,
    ) -> dict[str, Any]:
        return self.collaboration.handle_launch_finished(payload, spawn_ui=spawn_ui)

    @property
    def conflicts(self) -> Any:
        coord = getattr(self, "_conflict_coordinator", None)
        if coord is None:
            from .conflict_coordinator import ConflictReviewCoordinator

            coord = ConflictReviewCoordinator(self)
            self._conflict_coordinator = coord
        return coord

    def sync_conflict_presence(
        self,
        workspace_path: str | Path | None = None,
        *,
        force: bool = False,
        all_workspaces: bool = True,
    ) -> dict[str, Any]:
        return self.conflicts.sync_workspace_presence(
            workspace_path=workspace_path,
            force=force,
            all_workspaces=all_workspaces,
        )

    def clear_conflict_presence(self, *, repo_key: str = "") -> dict[str, Any]:
        return self.conflicts.clear_all_presence(repo_key=repo_key)

    def list_conflict_repos(
        self,
        workspace_path: str | Path | None = None,
        *,
        include_related: bool = True,
    ) -> dict[str, Any]:
        return self.conflicts.list_discovered_repos(
            workspace_path=workspace_path,
            include_related=include_related,
        )

    def add_conflict_scan_root(self, root_path: str | Path) -> dict[str, Any]:
        return self.conflicts.add_custom_scan_root(root_path)

    def remove_conflict_scan_root(self, root_path: str | Path) -> dict[str, Any]:
        return self.conflicts.remove_custom_scan_root(root_path)

    def record_agent_touched_files(
        self,
        workspace_path: str | Path,
        files: list[str],
    ) -> int:
        return self.conflicts.record_agent_touched_files(workspace_path, files)

    def check_conflicts(
        self,
        workspace_path: str = ".",
        *,
        target_files: list[str] | None = None,
        include_related_repos: bool = True,
        include_stale: bool = False,
        sync_first: bool = True,
    ) -> dict[str, Any]:
        return self.conflicts.check_conflicts(
            workspace_path,
            target_files=target_files,
            include_related_repos=include_related_repos,
            include_stale=include_stale,
            sync_first=sync_first,
        )

    def review_conflicts(
        self,
        workspace_path: str = ".",
        *,
        target_files: list[str] | None = None,
        peers: list[str] | None = None,
        exchange_mode: str = "auto",
        goal: str = "",
        wait_seconds: float = 30.0,
        include_related_repos: bool = True,
        include_stale: bool = False,
        force_fanout: bool = False,
        trigger_source: str = "ai",
    ) -> dict[str, Any]:
        return self.conflicts.review_conflicts(
            workspace_path,
            target_files=target_files,
            peers=peers,
            exchange_mode=exchange_mode,
            goal=goal,
            wait_seconds=wait_seconds,
            include_related_repos=include_related_repos,
            include_stale=include_stale,
            force_fanout=force_fanout,
            trigger_source=trigger_source,
        )

    def get_conflict_review_status(
        self,
        review_id: str,
        *,
        consume_payloads: bool = True,
    ) -> dict[str, Any]:
        return self.conflicts.get_review_status(
            review_id,
            consume_payloads=consume_payloads,
        )

    def respond_conflict_review(
        self,
        *,
        review_id: str,
        response_mode: str,
        repo_key: str = "",
        workspace_id: str = "",
        files: list[str] | None = None,
        requester_user_id: str = "",
        requester_display_name: str = "",
        goal: str = "",
        note: str = "",
        summary_text: str = "",
        remember_grant: bool = False,
        agent: str = "codex",
        permission_mode: str = "default",
        allow_ai_fallback: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.conflicts.respond_to_review_request(
            review_id=review_id,
            response_mode=response_mode,
            repo_key=repo_key,
            workspace_id=workspace_id,
            files=list(files or []),
            requester_user_id=requester_user_id,
            requester_display_name=requester_display_name,
            goal=goal,
            note=note,
            summary_text=summary_text,
            remember_grant=remember_grant,
            agent=agent,
            permission_mode=permission_mode,
            allow_ai_fallback=allow_ai_fallback,
            dry_run=dry_run,
        )

    def get_module_brief(
        self,
        workspace_path: str = ".",
        module_or_topic: str = "",
        include_methods: bool = True,
        max_tokens: int = 3000,
    ) -> dict[str, Any]:
        from .sidecar_brief import build_module_onboarding_brief

        return build_module_onboarding_brief(
            self,
            workspace_path=workspace_path,
            module_or_topic=module_or_topic,
            include_methods=include_methods,
            max_tokens=max_tokens,
        )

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
                "anti_confusion": "「共享当前项目」将当前 Agent 打开的目录接入 shared-context，按现有权限处理项目上下文。业务服务启动和公共项目设置各有独立入口。",
            }
        target_user_id = user_context_query_target(query)
        if target_user_id:
            return self.inspect_user_context(target_user_id, workspace_path=workspace_path, limit=limit)
        if wants_public_project_view(query):
            ready = self.ensure_workspace_ready(workspace_path, user_id_hint=user_id_hint)
            if ready.get("status") != "ready":
                return ready
            return self.create_public_project_view(workspace_path=workspace_path, confirmed_by_user=True)
        command_intent = shared_context_context_intent(query)
        if command_intent in {
            "refresh_project_context",
            "load_project_context",
        }:
            route1_workflow = self.run_explicit_route1_workflow(
                workspace_path,
                source="shared_context_command",
                payload={"command_intent": command_intent},
                user_id_hint=user_id_hint,
            )
            if route1_workflow.get("status") not in {"ok", "partial"}:
                return route1_workflow
            indexed = dict(route1_workflow["index"])
            governance_sync = dict(route1_workflow["governance_sync"])
            if command_intent == "refresh_project_context":
                return {
                    **route1_workflow,
                    "trigger_intent": command_intent,
                    "allowed_next_actions": [
                        "recommend_context_resources",
                        "get_context_pack",
                    ],
                }
            recommended = self.recommend_context_resources(
                query="当前项目规则 项目规范 工作约束",
                scope="workspace",
                workspace_path=workspace_path,
                limit=limit,
            )
            resource_ids = [
                str(item.get("resource_id", ""))
                for item in recommended.get("resources", [])
                if item.get("resource_id")
            ]
            selectors = [
                dict(item["exact_selector"])
                for item in recommended.get("resources", [])
                if isinstance(item.get("exact_selector"), Mapping)
            ]
            context_pack = self.get_context_pack(
                resource_ids,
                task=query or "加载当前项目规则",
                load_mode="full_text",
                scope="workspace",
                workspace_path=workspace_path,
                activation="confirmed_by_user",
                exact_selectors=selectors,
            )
            load_state = context_pack_load_state(context_pack)
            component_statuses = {
                str(route1_workflow.get("status", "")),
                str(recommended.get("status", "")),
                str(context_pack.get("status", "ok")),
            }
            command_status = (
                "ok"
                if component_statuses.issubset({"", "ok"})
                else "partial"
            )
            return {
                **recommended,
                "status": command_status,
                "reason": (
                    str(route1_workflow.get("reason", ""))
                    if route1_workflow.get("status") == "partial"
                    else str(recommended.get("reason", ""))
                ),
                "trigger_intent": command_intent,
                "event_name": "index_workspace",
                "index": indexed,
                "governance_sync": governance_sync,
                "central_registration": route1_workflow[
                    "central_registration"
                ],
                "project_scope": route1_workflow[
                    "project_scope"
                ],
                "scope_sync": route1_workflow["scope_sync"],
                "artifact_convergence": route1_workflow[
                    "artifact_convergence"
                ],
                "central_convergence_status": route1_workflow[
                    "central_convergence_status"
                ],
                "capability_mode": route1_workflow["capability_mode"],
                "retry_required": route1_workflow["retry_required"],
                "context_pack": context_pack,
                **load_state,
                "loaded_resources": list(
                    context_pack.get("loaded_resources", [])
                ),
                "local_file_references": list(
                    context_pack.get("local_file_references", [])
                ),
                "skipped_resources": list(
                    context_pack.get("skipped_resources", [])
                ),
            }
        if command_intent in {"summarize_design", "record_design_change"}:
            ready = self.ensure_workspace_ready(
                workspace_path,
                user_id_hint=user_id_hint,
            )
            if ready.get("status") != "ready":
                return ready
            refreshed = self.run_context_triggers(
                workspace_path=workspace_path,
                trigger_name="explicit_refresh",
                force=True,
                target_route_scopes=frozenset({"design_thinking"}),
            )
            governance_sync = dict(refreshed.get("governance_sync", {}))
            if command_intent == "record_design_change":
                return {
                    **refreshed,
                    "trigger_intent": command_intent,
                    "governance_sync": governance_sync,
                }
            recommended = self.recommend_context_resources(
                query=query or "当前方案为什么这样设计",
                scope="workspace",
                workspace_path=workspace_path,
                limit=limit,
            )
            resource_ids = [
                str(item.get("resource_id", ""))
                for item in recommended.get("resources", [])
                if item.get("resource_id")
            ]
            selectors = [
                dict(item["exact_selector"])
                for item in recommended.get("resources", [])
                if isinstance(item.get("exact_selector"), Mapping)
            ]
            context_pack = self.get_context_pack(
                resource_ids,
                task=query or "总结当前方案",
                load_mode="full_text",
                scope="workspace",
                workspace_path=workspace_path,
                activation="confirmed_by_user",
                exact_selectors=selectors,
            )
            load_state = context_pack_load_state(context_pack)
            return {
                **recommended,
                "status": "ok",
                "trigger_intent": command_intent,
                "refresh": refreshed,
                "governance_sync": governance_sync,
                "context_pack": context_pack,
                **load_state,
                "loaded_resources": list(
                    context_pack.get("loaded_resources", [])
                ),
                "local_file_references": list(
                    context_pack.get("local_file_references", [])
                ),
                "skipped_resources": list(
                    context_pack.get("skipped_resources", [])
                ),
            }
        return {
            "status": "agent_semantic_admission",
            "reason": "shared_context_control_intent_not_detected",
            "trigger_intent": "content_request",
            "resources": [],
            "central_query_skipped": True,
            "requires_user_confirmation": False,
            "allowed_next_actions": [
                "answer_without_shared_context",
                "assist_checkpoint_tool",
            ],
            "agent_instruction": (
                "这不是 shared-context 控制命令。请根据完整聊天窗口判断治理上下文"
                "是否会改变当前答案或动作；不会则直接回答且不要调用其它 shared-context "
                "工具，会则通过 assist_checkpoint_tool 做语义准入。"
            ),
        }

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
            governance_state="public",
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

    def set_project_access(
        self,
        project_id: str,
        access_mode: str = "team",
        allowed_user_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        identity = self.state.get_identity()
        if identity is None:
            return {"status": "identity_required", "project_id": project_id}
        result = self.team.set_project_access(
            project_id,
            access_mode=access_mode,
            allowed_user_ids=list(allowed_user_ids or []),
            actor=identity,
        )
        if result.get("status") == "ok":
            result["scope_sync"] = self.governance_sync.sync_scopes(identity)
        return result

    def doctor_context(self, workspace_path: str = ".", check_llm: bool = False) -> dict[str, Any]:
        identity = self.state.get_identity()
        workspace = self.state.find_workspace(workspace_path=Path(workspace_path), exact=True)
        resources = self.state.list_resources()
        meta = self.team.search_meta(identity, workspace) if identity else {}
        artifact_meta = self._central_artifact_doctor_status(identity)
        client_llm = client_side_llm_status(check_connection=check_llm)
        server_llm = server_side_llm_status(
            self.team,
            check_connection=check_llm,
        )
        client_llm_ready = client_llm.get("doctor", {}).get("status") in {"ready", "disabled", "missing_api_key"}
        server_llm_ready = server_llm.get("status") == "ready"
        checks = [
            {"name": "service", "status": "ok", "detail": "shared-context"},
            {"name": "version", "status": "ok", "detail": __version__},
            {"name": "identity", "status": "ok" if identity else "warning", "detail": identity.user_id if identity else "missing"},
            {"name": "workspace", "status": "ok" if workspace else "warning", "detail": workspace.workspace_id if workspace else "not_enabled"},
            {"name": "local_registry", "status": "ok", "detail": f"{len(resources)} manifests"},
            {"name": "central_search_registry", "status": "ok" if meta.get("status") == "ok" else "warning", "detail": f"{meta.get('resource_count', 0)} visible generic search resources"},
            {
                "name": "central_artifact_registry",
                "status": artifact_meta["status"],
                "detail": artifact_meta["detail"],
            },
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

    def _central_artifact_doctor_status(
        self,
        identity: Identity | None,
    ) -> dict[str, str]:
        if identity is None:
            return {"status": "warning", "detail": "identity required"}
        try:
            page = self.team.artifact_catalog({"cursor": "", "limit": 500})
        except Exception as exc:
            return {
                "status": "warning",
                "detail": f"{type(exc).__name__}:{exc}",
            }
        items = page.get("items")
        if not isinstance(items, list):
            return {
                "status": "warning",
                "detail": str(
                    page.get("reason")
                    or page.get("status")
                    or "artifact_catalog_invalid"
                ),
            }
        suffix = "+" if page.get("has_more") else ""
        view_count = sum(
            len(item.get("views", []))
            for item in items
            if isinstance(item, dict) and isinstance(item.get("views"), list)
        )
        return {
            "status": "ok",
            "detail": (
                f"{len(items)}{suffix} visible canonical artifacts / "
                f"{view_count}{suffix} views"
            ),
        }

    def _central_search_resources(
        self,
        identity: Identity,
        workspace,
        query: str,
        scope: str = "all",
        limit: int = 10,
        rerank: str = "auto",
    ) -> tuple[dict[str, Any], dict[str, Any]]:
        policies = self.state.get_policies()
        if not policies.team_broker_enabled:
            return {"status": "disabled", "resources": []}, {"status": "disabled", "reason": "team_broker_disabled"}
        cache = CentralSearchResultCache(self.state.store)
        key = cache.key(identity, workspace, query, scope, limit, rerank)
        if not hasattr(self.team, "search_meta"):
            return {"status": "central_search_unavailable", "resources": []}, {"status": "miss", "reason": "central_search_meta_unavailable"}
        meta = self.team.search_meta(identity, workspace)
        meta_status = str(meta.get("status", ""))
        if meta_status not in {"ok", "partial"}:
            return {"status": meta.get("status", "central_unavailable"), "resources": []}, {
                "status": "miss",
                "reason": meta.get("reason", meta.get("status", "central_search_meta_failed")),
                "meta": meta,
                "served_stale_cache": False,
            }
        expected_catalog = str(meta.get("catalog_version", ""))
        expected_permission = str(meta.get("permission_version", ""))
        if meta_status == "ok":
            cached, cache_status = cache.read(
                key,
                expected_catalog,
                expected_permission,
            )
            if cached:
                return cached, {
                    **cache_status,
                    "meta": meta,
                    "served_stale_cache": False,
                }
        if not hasattr(self.team, "search_resources"):
            return {"status": "central_search_unavailable", "resources": []}, {"status": "miss", "reason": "central_search_unavailable", "meta": meta}
        result = self.team.search_resources(
            identity,
            workspace,
            query=query,
            scope=scope,
            limit=limit,
            rerank=rerank,
        )
        if result.get("status") == "ok" and meta_status == "ok":
            write_status = cache.write(key, result)
            return result, {"status": "refreshed", "cache_key": key, "write": write_status, "meta": meta}
        return result, {
            "status": "partial" if result.get("status") == "partial" else "miss",
            "reason": result.get(
                "reason",
                result.get("status", "central_search_failed"),
            ),
            "meta": meta,
            "served_stale_cache": False,
            "cache_write_skipped": True,
        }

    def _find_visible_or_local(self, resource_id: str, identity: Identity | None = None, workspace=None) -> ResourceManifest | None:
        local = self.state.find_resource(resource_id)
        if local:
            return local
        if identity is not None:
            if hasattr(self.team, "get_resource"):
                return self.team.get_resource(resource_id, identity, workspace)
        return None

    def _resolve_selected_resource(
        self,
        resource_id: str,
        *,
        identity: Identity,
        workspace: Any,
        exact_selector: Mapping[str, Any] | None,
    ) -> tuple[
        ResourceManifest | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        """Resolve exactly the discovery result selected by the caller.

        Central resources are never hydrated from a possibly older local
        projection.  The selector is rechecked by the authoritative central
        plane first.  Only current-workspace resources and Local Generated
        revisions are resolved locally.
        """

        selected: dict[str, Any] | None = None
        if exact_selector is not None:
            try:
                selected = validate_exact_resource_selector(
                    exact_selector,
                    expected_resource_id=resource_id,
                )
            except (TypeError, ValueError) as exc:
                return None, {
                    "status": "invalid_request",
                    "resource_id": resource_id,
                    "reason": str(exc),
                }, None
            if selected["plane"] == "local_generated":
                local = self.state.find_resource(resource_id)
                if local is None:
                    return None, {
                        "status": "not_found",
                        "resource_id": resource_id,
                        "reason": "local_generated_resource_not_found",
                    }, selected
                if not exact_selector_matches_manifest(selected, local):
                    return None, {
                        "status": "stale",
                        "resource_id": resource_id,
                        "reason": "exact_resource_selector_stale",
                    }, selected
                return local, None, selected
            return self._resolve_central_selected_resource(
                resource_id,
                identity=identity,
                workspace=workspace,
                exact_selector=selected,
            )

        local = self.state.find_resource(resource_id)
        if local is not None:
            identity_kind = str(
                local.source.metadata.get("identity_kind", "")
            )
            if local.source.metadata.get(
                "artifact_view_authority"
            ) == LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY and (
                workspace is None
                or str(
                    local.source.metadata.get(
                        "local_workspace_id", ""
                    )
                )
                != workspace.workspace_id
                or local.workspace_id != workspace.workspace_id
                or local.owner_user_id != identity.user_id
                or local.source.owner_endpoint_id
                != identity.local_device_id
            ):
                return None, {
                    "status": "not_found",
                    "resource_id": resource_id,
                    "reason": "local_workspace_view_workspace_mismatch",
                }, None
            if (
                identity_kind == "local_artifact"
                and local.source.metadata.get(
                    "requires_explicit_artifact_view"
                )
                is True
            ):
                return None, {
                    "status": "invalid_request",
                    "resource_id": resource_id,
                    "reason": "artifact_route_view_required",
                }, None
            if identity_kind in {
                "canonical_artifact",
                "canonical_generated_asset",
                "local_generated_asset",
            }:
                return None, {
                    "status": "invalid_request",
                    "resource_id": resource_id,
                    "reason": "exact_resource_selector_required",
                }, None
            central_get = getattr(self.team, "get_resource_result", None)
            if (
                not isinstance(self.team, DisabledTeamClient)
                and callable(central_get)
            ):
                # A bare id does not say whether the caller selected the
                # local candidate or the same-named Generic candidate from
                # central search.  Ask the authoritative plane before
                # accepting the local projection.  A visible central match
                # responds with its selector requirement; returning the
                # local shadow here would silently change the selected
                # resource and bypass the immutable discovery boundary.
                central_probe = central_get(
                    resource_id,
                    identity,
                    workspace,
                    exact_selector=None,
                )
                if (
                    central_probe.get("status") == "ok"
                    or central_probe.get("reason")
                    == "generic_exact_resource_selector_required"
                ):
                    return None, {
                        "status": "invalid_request",
                        "resource_id": resource_id,
                        "reason": "exact_resource_selector_required",
                    }, None
            return local, None, None

        if isinstance(self.team, DisabledTeamClient):
            return None, None, None
        return self._resolve_central_selected_resource(
            resource_id,
            identity=identity,
            workspace=workspace,
            exact_selector=None,
        )

    def _resolve_central_selected_resource(
        self,
        resource_id: str,
        *,
        identity: Identity,
        workspace: Any,
        exact_selector: Mapping[str, Any] | None,
    ) -> tuple[
        ResourceManifest | None,
        dict[str, Any] | None,
        dict[str, Any] | None,
    ]:
        result = self.team.get_resource_result(
            resource_id,
            identity,
            workspace,
            exact_selector=exact_selector,
        )
        if result.get("status") != "ok":
            return None, {
                **dict(result),
                "resource_id": resource_id,
            }, dict(exact_selector) if exact_selector is not None else None
        try:
            resource = manifest_from_dict(result.get("resource", {}))
        except (TypeError, ValueError) as exc:
            return None, {
                "status": "central_invalid_response",
                "resource_id": resource_id,
                "reason": f"invalid_central_resource_manifest:{exc}",
            }, dict(exact_selector) if exact_selector is not None else None
        if exact_selector is None:
            # Every central plane is exact-selected.  Reaching this branch
            # would mean the server accepted a selector-less read, which is a
            # contract violation and must fail closed on the client as well.
            return None, {
                "status": "invalid_request",
                "resource_id": resource_id,
                "reason": "exact_resource_selector_required",
            }, None
        selected = dict(exact_selector)
        if not exact_selector_matches_manifest(selected, resource):
            return None, {
                "status": "stale",
                "resource_id": resource_id,
                "reason": "exact_resource_selector_stale",
            }, selected
        return resource, None, selected

    def _read_resource(
        self,
        resource: ResourceManifest,
        identity: Identity,
        workspace: Any,
        load_mode: str,
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> ReadResult:
        if is_generated_asset_projection(resource):
            result = self._read_generated_resource_slice(
                resource,
                operation=load_mode,
                query="",
                start_line=1,
                line_count=80,
                max_results=20,
                exact_selector=exact_selector,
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
                "stale",
                "invalid_request",
            }:
                result_status = "owner_offline"
            content = str(result.get("content", ""))
            full_generated_revision = (
                result_status == "readable_now"
                and load_mode == "full_text"
            )
            total_lines = len(content.splitlines())
            return ReadResult(
                result_status,  # type: ignore[arg-type]
                resource.resource_id,
                content=content,
                content_hash=str(result.get("content_hash", "")),
                loaded_mode=str(result.get("loaded_mode", load_mode)),
                reason=str(result.get("reason", "")),
                source_boundary=str(
                    result.get(
                        "source_boundary",
                        "canonical_generated_revision",
                    )
                ),
                truncated=False,
                source_complete=full_generated_revision,
                content_complete=full_generated_revision,
                at_source_end=full_generated_revision,
                start_line=1 if full_generated_revision else 0,
                end_line=total_lines if full_generated_revision else 0,
                total_lines=total_lines if full_generated_revision else 0,
                next_start_line=0,
                returned_bytes=(
                    len(content.encode("utf-8"))
                    if full_generated_revision
                    else 0
                ),
                source_total_bytes=(
                    len(content.encode("utf-8"))
                    if full_generated_revision
                    else 0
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
        if resource.content_strategy.mode == "owner_read_through" and (
            is_artifact_registry_projection(resource)
            or resource.owner_user_id != identity.user_id
        ):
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
                exact_selector=exact_selector,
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
        max_results: int = 20,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        if is_generated_asset_projection(resource):
            return self._read_generated_resource_slice(
                resource,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
                exact_selector=exact_selector,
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
        if resource.content_strategy.mode == "owner_read_through" and (
            is_artifact_registry_projection(resource)
            or resource.owner_user_id != identity.user_id
        ):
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
                exact_selector=exact_selector,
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
        max_results: int,
        exact_selector: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if exact_selector is None:
            return {
                "status": "invalid_request",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "exact_resource_selector_required",
            }
        if not exact_selector_matches_manifest(exact_selector, resource):
            return {
                "status": "stale",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "exact_resource_selector_stale",
            }
        identity_kind = str(
            resource.source.metadata.get("identity_kind", "")
        )
        if identity_kind == "local_generated_asset":
            return self._read_local_generated_resource_slice(
                resource,
                operation=operation,
                query=query,
                start_line=start_line,
                line_count=line_count,
                max_results=max_results,
                exact_selector=exact_selector,
            )
        if identity_kind != "canonical_generated_asset":
            return {
                "status": "needs_permission",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "generated_asset_identity_kind_invalid",
            }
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
        except Exception:
            return {
                "status": "owner_offline",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "central_generated_read_failed",
            }
        if not validate_canonical_generated_exact_read_response(
            result,
            canonical_resource_id=str(request["canonical_resource_id"]),
            exact_revision=int(request["exact_revision"]),
            expected_content_hash=str(resource.source.last_known_hash),
            scope_ref=str(request.get("scope_ref", "")),
            grant_id=str(request.get("grant_id", "")),
            operation=str(request["operation"]),
        ):
            return {
                "status": "stale",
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

    def _read_local_generated_resource_slice(
        self,
        resource: ResourceManifest,
        *,
        operation: str,
        query: str,
        start_line: int,
        line_count: int,
        max_results: int,
        exact_selector: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        if exact_selector is None:
            return {
                "status": "invalid_request",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "exact_resource_selector_required",
            }
        if not exact_selector_matches_manifest(exact_selector, resource):
            return {
                "status": "stale",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "exact_resource_selector_stale",
            }
        try:
            selector = local_generated_exact_read_version(resource)
        except ValueError as exc:
            return {
                "status": "needs_permission",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": str(exc),
            }
        asset = self.local_generated_assets.get_asset(
            str(selector["route_scope"]),
            resource.resource_id,
        )
        if (
            asset is None
            or asset.owner_user_id != resource.owner_user_id
            or dict(asset.manifest.get("revision_ref", {}))
            != {
                "local_revision": int(selector["exact_local_revision"]),
                "local_content_hash": str(
                    selector["expected_local_content_hash"]
                ),
            }
        ):
            return {
                "status": "stale",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "local_generated_exact_manifest_mismatch",
            }
        revision = self.local_generated_assets.read_local_revision(
            str(selector["route_scope"]),
            resource.resource_id,
            int(selector["exact_local_revision"]),
            str(selector["expected_local_content_hash"]),
        )
        if revision is None:
            return {
                "status": "missing",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "local_generated_exact_revision_not_found",
            }
        if revision.content_hash != selector["expected_local_content_hash"]:
            return {
                "status": "stale",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "local_generated_exact_selector_mismatch",
            }
        selected = progressive_generated_text_slice(
            revision.content,
            operation=operation,
            summary=resource.content_index.summary,
            query=query,
            start_line=start_line,
            line_count=line_count,
            max_results=max_results,
        )
        return {
            "status": "readable_now",
            "resource_id": resource.resource_id,
            "operation": operation,
            "resolved_revision": revision.revision,
            "content_hash": revision.content_hash,
            "content": selected,
            "loaded_mode": operation,
            "source_boundary": "local_generated_exact_revision",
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
        if resource.source.metadata.get("identity_kind") == "canonical_artifact":
            return self._same_endpoint_canonical_artifact_reference(
                resource, identity, workspace
            )
        same_device = bool(
            resource.owner_user_id == identity.user_id
            and resource.source.owner_endpoint_id
            and resource.source.owner_endpoint_id
            == identity.local_device_id
        )
        source_workspace = (
            self.state.find_workspace(workspace_id=resource.workspace_id)
            if resource.workspace_id
            else None
        )
        if same_device:
            local_path = authorized_same_device_artifact_path(
                resource,
                source_workspace,
                self.state.get_policies(),
            )
            if local_path is not None:
                same_workspace = bool(
                    workspace is not None
                    and source_workspace is not None
                    and workspace.workspace_id
                    == source_workspace.workspace_id
                )
                return local_file_reference(
                    resource,
                    local_path,
                    workspace,
                    (
                        "same_device_current_workspace"
                        if same_workspace
                        else "same_device_registered_workspace"
                    ),
                    source_workspace_id=(
                        source_workspace.workspace_id
                        if source_workspace is not None
                        else ""
                    ),
                )
        if workspace is None:
            return None
        same_workspace = (
            resource.owner_user_id == identity.user_id
            and resource.workspace_id
            and resource.workspace_id == workspace.workspace_id
            and resource.content_strategy.mode == "source_read"
        )
        local_path = local_candidate_path(
            resource,
            workspace,
            allow_locator=same_workspace,
        )
        if local_path and same_workspace:
            return local_file_reference(
                resource,
                local_path,
                workspace,
                "current_workspace",
                source_workspace_id=workspace.workspace_id,
            )
        public_match = self._public_project_local_reference(resource, workspace)
        if public_match is not None:
            return public_match
        return None

    def _same_endpoint_canonical_artifact_reference(
        self,
        resource: ResourceManifest,
        identity: Identity,
        workspace: Any,
    ) -> dict[str, Any] | None:
        binding = (
            self.local_artifact_registry
            .get_exact_local_bindings_by_canonical_view_ids([resource.resource_id])
            .get(resource.resource_id)
        )
        if (
            binding is None
            or not exact_local_binding_is_current(binding)
            or not exact_canonical_candidate_matches_binding(
                {
                    "resource_id": resource.resource_id,
                    "exact_selector": exact_resource_selector(resource),
                },
                binding,
            )
        ):
            return None
        local = self.state.find_resource(str(binding["artifact_view_id"]))
        if (
            local is None
            or local.owner_user_id != identity.user_id
            or local.source.owner_endpoint_id != identity.local_device_id
        ):
            return None
        source_workspace = self.state.find_workspace(workspace_id=local.workspace_id)
        local_path = authorized_same_device_artifact_path(
            local, source_workspace, self.state.get_policies()
        )
        if local_path is None:
            return None
        reference = local_file_reference(
            resource,
            local_path,
            workspace,
            "same_device_exact_canonical_binding",
            source_workspace_id=local.workspace_id,
        )
        if reference["hash_status"] != "match":
            return None
        return reference

    def _public_project_local_reference(self, resource: ResourceManifest, workspace) -> dict[str, Any] | None:
        if not resource.source.relative_path:
            return None
        local_path = Path(workspace.root_path) / resource.source.relative_path
        if not local_path.exists() or not local_path.is_file():
            return None
        workspace_repo = repo_fingerprint_for_path(Path(workspace.root_path))
        for project in self._team_projects():
            if project.governance_state != "public":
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
        "remote_agent_interaction_enabled": False,
        "collaboration_cli_permission_mode": "default",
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
        "remote_agent_interaction_enabled": {
            "value": policies.remote_agent_interaction_enabled,
            "controls": "是否允许同事通过跨端协作触发本机可见 Agent/CLI 执行与回传；触发时仍需本机桌面弹窗确认，且所有提示词与执行历史强制写入本机聊天记录与审计日志。默认关闭，需用户显式开启。",
            "when_false": "远端触发的本地 CLI 交互与回传会被 PolicyGate 拒绝，原因是 remote_agent_interaction_disabled（仍允许手动复制指令）。",
        },
        "collaboration_cli_permission_mode": {
            "value": policies.collaboration_cli_permission_mode,
            "controls": "从跨端协作弹窗启动可见 CLI 时的权限模式：'full_access' 为全权限免确认无沙箱（Codex 传 --dangerously-bypass-approvals-and-sandbox，Claude Code 传 --dangerously-skip-permissions）；'default' 沿用 CLI 默认审批与沙箱策略。",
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
        "job_title": identity.job_title,
        "team_id": identity.team_id,
        "local_device_id": identity.local_device_id,
    }


def _is_current_shared_handbook_candidate(
    value: Mapping[str, Any],
    *,
    owner_user_id: str,
) -> bool:
    """Accept only a closed Central shared-card selector.

    Central search and the following exact read revalidate that the selector
    still names the active ``latest_shared[grant_id]`` revision.  This local
    check prevents owner-private/local selectors from entering Assist even if
    a future merged search projection accidentally exposes one first.
    """

    selector_value = value.get("handbook_read_selector")
    if not isinstance(selector_value, Mapping):
        return False
    selector = dict(selector_value)
    exact_revision = selector.get("exact_revision")
    return bool(
        selector.get("source") == "central"
        and str(selector.get("owner_user_id", "")) == str(owner_user_id)
        and str(selector.get("canonical_resource_id", ""))
        and isinstance(exact_revision, int)
        and not isinstance(exact_revision, bool)
        and exact_revision > 0
        and str(selector.get("expected_content_hash", "")).startswith(
            "sha256:"
        )
        and str(selector.get("scope_ref", ""))
        and str(selector.get("grant_id", ""))
    )


def _handbook_consumption_card(value: Mapping[str, Any]) -> dict[str, Any]:
    return {
        key: deepcopy(value[key])
        for key in (
            "candidate_ref_id",
            "canonical_resource_id",
            "local_resource_id",
            "owner_user_id",
            "resource_type",
            "title",
            "summary",
            "person_specific_delta",
            "work_domain",
            "transferable_application_contexts",
            "origin_examples",
            "problem_types",
            "question_types",
            "future_use_questions",
            "confirmation_state",
            "maintenance_state",
            "inferred",
            "central_freshness_unverified",
            "handbook_read_selector",
        )
        if key in value
    }


def _handbook_consumption_candidates(
    values: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    return [_handbook_consumption_card(item) for item in values[:2]]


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


def _unavailable_handbook_search(exc: Exception) -> dict[str, Any]:
    return {
        "status": "central_unavailable",
        "reason": f"{type(exc).__name__}:{exc}",
        "retryable": True,
        "results": [],
        "count": 0,
        # The transport failed before the central search service could report
        # whether semantic ranking was needed or attempted.  Keep transport
        # availability separate from a real deterministic ranking fallback.
        "rerank_status": "not_invoked",
        "reranker_invoked": False,
        "semantic_judgment_completed": False,
        "ranking_resolution": "not_needed",
        "ranking_reason": "",
        "semantic_applied": False,
        "deterministic_fallback": False,
        "deadline_exhausted": False,
        "clarification_questions": [],
        "candidate_scan_budget": 0,
        "candidate_scanned": 0,
        "truncated": False,
        "index_kind": "",
        "catalog_version": "",
    }


def handbook_search_source_health(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    status = str(value.get("status", "unknown"))
    reason = str(value.get("reason", ""))
    unavailable = (
        status
        in {
            "disabled",
            "broker_unavailable",
            "central_unavailable",
            "index_unavailable",
            "error",
        }
        or "search_index_unavailable" in reason
        or "central_unavailable" in reason
    )
    return {
        "healthy": not unavailable,
        "reason": reason or (status if unavailable else ""),
        "retryable": bool(value.get("retryable", unavailable)),
    }


def handbook_search_source_payload(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    health = handbook_search_source_health(value)
    ranking_resolution = str(value.get("ranking_resolution", "not_needed"))
    return {
        "status": str(value.get("status", "unknown")),
        "reason": str(value.get("reason", "")),
        "retryable": bool(value.get("retryable", health["retryable"])),
        "count": int(value.get("count", 0) or 0),
        "candidate_scan_budget": int(
            value.get("candidate_scan_budget", 0) or 0
        ),
        "candidate_scanned": int(
            value.get("candidate_scanned", 0) or 0
        ),
        "truncated": bool(value.get("truncated", False)),
        "catalog_version": str(value.get("catalog_version", "")),
        "index_kind": str(value.get("index_kind", "")),
        "ranking_resolution": ranking_resolution,
        "ranking_reason": str(value.get("ranking_reason", "")),
        "semantic_applied": bool(value.get("semantic_applied", False)),
        "deterministic_fallback": bool(
            value.get(
                "deterministic_fallback",
                ranking_resolution == "deterministic_fallback",
            )
        ),
        "deadline_exhausted": bool(value.get("deadline_exhausted", False)),
    }


_CENTRAL_HANDBOOK_SEARCH_FIELDS = frozenset(
    {
        "status",
        "reason",
        "owner_user_id",
        "search_scope",
        "results",
        "count",
        "rerank_status",
        "reranker_invoked",
        "semantic_judgment_completed",
        "ranking_resolution",
        "ranking_reason",
        "semantic_applied",
        "deterministic_fallback",
        "deadline_exhausted",
        "acl_filtered_before_ranking",
        "exact_revision_results",
        "evidence_content_read",
        "raw_evidence_read",
        "clarification_questions",
        "candidate_scan_budget",
        "candidate_scanned",
        "candidate_total_hint",
        "truncated",
        "index_kind",
        "catalog_version",
        "retryable",
        "url",
    }
)
_CENTRAL_HANDBOOK_CARD_FIELDS = frozenset(
    {
        "candidate_ref_id",
        "canonical_resource_id",
        "owner_user_id",
        "resource_type",
        "title",
        "summary",
        "work_domain",
        "domain_tags",
        "transferable_application_contexts",
        "origin_examples",
        "person_specific_delta",
        "problem_types",
        "question_types",
        "future_use_questions",
        "confirmation_state",
        "maintenance_state",
        "lifecycle_status",
        "resolved_revision",
        "content_hash",
        "scope_ref",
        "grant_id",
        "grant_state",
        "handbook_read_selector",
        "inferred",
        "inferred_notice",
        "method_components",
        "updated_at",
        "raw_evidence_read",
        "rank_score",
    }
)


def _validate_central_handbook_search_response(
    value: Mapping[str, Any],
) -> dict[str, Any]:
    result = dict(value)
    unknown = sorted(set(result).difference(_CENTRAL_HANDBOOK_SEARCH_FIELDS))
    if unknown:
        raise ValueError(
            "handbook_central_search_unknown_fields:" + ",".join(unknown)
        )
    status = str(result.get("status", ""))
    if status not in {
        "ok",
        "partial",
        "unknown",
        "broker_unavailable",
        "central_unavailable",
    }:
        raise ValueError("handbook_central_search_status_invalid")
    items = result.get("results", [])
    if not isinstance(items, list):
        raise ValueError("handbook_central_search_results_invalid")
    if status not in {"ok", "partial"} and items:
        raise ValueError("handbook_central_search_denied_results_forbidden")
    if "raw_evidence_read" in result and result["raw_evidence_read"] is not False:
        raise ValueError("handbook_central_search_raw_evidence_forbidden")
    for raw in items:
        if not isinstance(raw, Mapping):
            raise ValueError("handbook_central_search_item_invalid")
        if set(raw).difference(_CENTRAL_HANDBOOK_CARD_FIELDS):
            raise ValueError("handbook_central_search_item_unknown_fields")
        if any(key in raw for key in ("content", "body", "raw_evidence")):
            raise ValueError("handbook_central_search_content_forbidden")
    ranking_resolution = str(
        result.get("ranking_resolution", "not_needed")
    )
    if ranking_resolution not in {
        "not_needed",
        "semantic_applied",
        "deterministic_fallback",
        "deadline_exhausted",
    }:
        raise ValueError("handbook_central_search_ranking_resolution_invalid")
    result["ranking_resolution"] = ranking_resolution
    result["ranking_reason"] = str(result.get("ranking_reason", ""))
    result["semantic_applied"] = bool(result.get("semantic_applied", False))
    result["deterministic_fallback"] = bool(
        result.get("deterministic_fallback", ranking_resolution == "deterministic_fallback")
    )
    result["deadline_exhausted"] = bool(
        result.get("deadline_exhausted", ranking_resolution == "deadline_exhausted")
    )
    expected_flags = (
        (False, False, False)
        if ranking_resolution == "not_needed"
        else (
            ranking_resolution == "semantic_applied",
            ranking_resolution == "deterministic_fallback",
            ranking_resolution == "deadline_exhausted",
        )
    )
    if (
        result["semantic_applied"],
        result["deterministic_fallback"],
        result["deadline_exhausted"],
    ) != expected_flags:
        raise ValueError("handbook_central_search_ranking_flags_conflict")
    clarification_questions = result.get("clarification_questions", [])
    if not isinstance(clarification_questions, list) or any(
        not isinstance(item, str) for item in clarification_questions
    ):
        raise ValueError("handbook_central_search_clarification_questions_invalid")
    result["results"] = [dict(item) for item in items]
    result["count"] = len(items)
    return result


_CENTRAL_HANDBOOK_READ_FIELDS = frozenset(
    {
        "status",
        "canonical_resource_id",
        "resolved_head",
        "resolved_revision",
        "content_hash",
        "scope_ref",
        "grant_id",
        "operation",
        "content",
        "stale_warning",
        "exact_revision",
        "owner_user_id",
        "resource_type",
        "confirmation_state",
        "maintenance_state",
        "grant_state",
        "inferred",
        "inferred_notice",
        "raw_evidence_read",
    }
)


def _validate_central_handbook_read_response(
    value: Mapping[str, Any],
    selector: Mapping[str, Any],
    *,
    requester_user_id: str,
) -> dict[str, Any]:
    result = dict(value)
    status = str(result.get("status", ""))
    if status != "readable_now":
        if status not in {
            "needs_permission",
            "stale",
            "not_found",
            "broker_unavailable",
            "central_unavailable",
        }:
            raise ValueError("handbook_central_denied_read_status_invalid")
        if set(result).difference({"status", "reason", "url"}):
            raise ValueError("handbook_central_denied_read_payload_forbidden")
        return {
            "status": status or "needs_permission",
            "reason": str(result.get("reason", status or "read_denied")),
        }
    if set(result).difference(_CENTRAL_HANDBOOK_READ_FIELDS):
        raise ValueError("handbook_central_read_unknown_fields")
    required = {
        "canonical_resource_id",
        "resolved_revision",
        "exact_revision",
        "content_hash",
        "owner_user_id",
        "scope_ref",
        "grant_id",
        "operation",
        "content",
    }
    if not required.issubset(result):
        raise ValueError("handbook_central_read_fields_missing")
    if not isinstance(result.get("content"), str):
        raise ValueError("handbook_central_read_content_invalid")
    return result


def handbook_read_exception_payload(
    error: Exception,
    selector: Mapping[str, Any],
) -> dict[str, Any]:
    if isinstance(error, HTTPError):
        status = {
            401: "needs_permission",
            403: "needs_permission",
            404: "not_found",
            409: "stale",
        }.get(int(error.code))
        if status is None:
            status = "owner_offline" if int(error.code) >= 500 else "stale"
        reason = http_error_reason(error)
    elif isinstance(error, PermissionError):
        status = "needs_permission"
        reason = str(error) or "handbook_read_permission_denied"
    elif isinstance(error, FileNotFoundError):
        status = "not_found"
        reason = str(error) or "handbook_read_not_found"
    elif isinstance(error, ValueError):
        status = "stale"
        reason = "handbook_central_read_response_invalid"
    elif isinstance(
        error,
        (URLError, TimeoutError, ConnectionError, OSError),
    ):
        status = "owner_offline"
        reason = "central_unavailable"
    else:
        # Unknown application failures are not evidence that the owner is
        # offline.  Treat the exact response as unusable/stale and fail closed.
        status = "stale"
        reason = f"handbook_central_read_failed:{type(error).__name__}"
    return {
        "status": status,
        "reason": reason,
        "handbook_read_selector": dict(selector),
    }


_CENTRAL_HANDBOOK_COMPONENT_RESPONSE_FIELDS = frozenset(
    {
        "status",
        "canonical_resource_id",
        "exact_revision",
        "expected_content_hash",
        "owner_user_id",
        "scope_ref",
        "grant_id",
        "step_key",
        "operation",
        "components",
        "component_count",
        "lazy_step_only",
        "raw_evidence_read",
    }
)
_CENTRAL_HANDBOOK_COMPONENT_FIELDS = frozenset(
    {
        "component_ref_id",
        "step_key",
        "component_slot_key",
        "component_role",
        "component_kind",
        "requiredness",
        "purpose",
        "input_contract",
        "output_contract",
        "quality_contract",
        "substitution_contract",
        "content_strategy",
        "availability_state",
        "next_action",
        "requested_operation",
        "content_loaded",
        "content",
        "artifact_record_revision",
        "full_content_digest",
        "source_boundary",
        "available_read_operations",
        "loaded_mode",
        "operation",
        "start_line",
        "end_line",
        "line_count",
        "lines",
        "query",
        "matches",
        "match_count",
        "truncated",
        "source_complete",
        "content_complete",
        "at_source_end",
        "total_lines",
        "next_start_line",
        "returned_bytes",
        "source_total_bytes",
        "range_complete",
        "continuation_required",
        "must_not_infer_source_end",
        "total_match_count",
        "search_complete",
        "must_not_infer_no_more_matches",
    }
)
_HANDBOOK_COMPONENT_READ_FIELDS = frozenset(
    {
        "content",
        "loaded_mode",
        "operation",
        "start_line",
        "end_line",
        "line_count",
        "lines",
        "query",
        "matches",
        "match_count",
        "truncated",
        "source_complete",
        "content_complete",
        "at_source_end",
        "total_lines",
        "next_start_line",
        "returned_bytes",
        "source_total_bytes",
        "range_complete",
        "continuation_required",
        "must_not_infer_source_end",
        "total_match_count",
        "search_complete",
        "must_not_infer_no_more_matches",
    }
)


def _validate_central_handbook_component_response(
    value: Mapping[str, Any],
    selector: Mapping[str, Any],
    *,
    step_key: str,
    operation: str,
) -> dict[str, Any]:
    result = dict(value)
    if result.get("status") != "ok":
        if set(result).difference({"status", "reason", "url"}):
            raise ValueError("handbook_component_denied_payload_forbidden")
        return {
            "status": str(result.get("status", "needs_permission")),
            "reason": str(result.get("reason", "component_resolution_denied")),
            "components": [],
        }
    if set(result).difference(_CENTRAL_HANDBOOK_COMPONENT_RESPONSE_FIELDS):
        raise ValueError("handbook_component_response_unknown_fields")
    if (
        result.get("canonical_resource_id")
        != selector["canonical_resource_id"]
        or int(result.get("exact_revision", 0) or 0)
        != int(selector["exact_revision"])
        or result.get("expected_content_hash")
        != selector["expected_content_hash"]
        or result.get("owner_user_id") != selector["owner_user_id"]
        or result.get("scope_ref") != selector["scope_ref"]
        or result.get("grant_id") != selector["grant_id"]
        or result.get("step_key") != step_key
        or result.get("operation") != operation
    ):
        raise ValueError("handbook_component_selector_echo_mismatch")
    components = result.get("components")
    if not isinstance(components, list) or int(
        result.get("component_count", -1) or 0
    ) != len(components):
        raise ValueError("handbook_component_count_invalid")
    normalized: list[dict[str, Any]] = []
    for raw in components:
        if not isinstance(raw, Mapping) or set(raw).difference(
            _CENTRAL_HANDBOOK_COMPONENT_FIELDS
        ):
            raise ValueError("handbook_component_item_invalid")
        item = dict(raw)
        if (
            item.get("step_key") != step_key
            or item.get("requested_operation") != operation
        ):
            raise ValueError("handbook_component_item_echo_mismatch")
        if (
            operation == "availability"
            or item.get("availability_state") != "available"
        ) and set(item).intersection(_HANDBOOK_COMPONENT_READ_FIELDS):
            raise ValueError("handbook_component_denied_content_forbidden")
        normalized.append(item)
    result["components"] = normalized
    return result


def _local_progressive_read_payload(
    content: str,
    *,
    summary: str,
    operation: str,
    query: str,
    start_line: int,
    line_count: int,
    max_results: int,
    max_bytes: int,
) -> dict[str, Any]:
    if operation == "summary":
        return {"loaded_mode": "summary", "content": summary}
    lines = tuple(content.splitlines())
    source_bytes = len(content.encode("utf-8"))
    snapshot = SourceTextSnapshot(
        text=content,
        lines=lines,
        total_bytes=source_bytes,
    )
    if operation in {"full_text", "line_range"}:
        page = progressive_line_page(
            snapshot,
            start_line=start_line,
            line_count=line_count,
            max_bytes=max(1, int(max_bytes)),
        )
        if operation == "full_text":
            return {
                "loaded_mode": "full_text",
                **page,
                "source_complete": True,
                "source_total_bytes": source_bytes,
                "must_not_infer_source_end": not bool(
                    page["at_source_end"]
                ),
            }
        start = int(page["start_line"])
        end = int(page["end_line"])
        selected = [
            {"line_number": line_number, "text": lines[line_number - 1]}
            for line_number in range(start, end + 1)
        ]
        rendered = "\n".join(
            f"{item['line_number']}: {item['text']}"
            for item in selected
        )
        return {
            "loaded_mode": "line_range",
            "start_line": start,
            "end_line": end,
            "line_count": len(selected),
            "lines": selected,
            "content": rendered,
            "truncated": page["truncated"],
            "source_complete": True,
            "content_complete": page["content_complete"],
            "at_source_end": page["at_source_end"],
            "total_lines": page["total_lines"],
            "next_start_line": page["next_start_line"],
            "returned_bytes": len(rendered.encode("utf-8")),
            "source_total_bytes": source_bytes,
            "range_complete": page["range_complete"],
            "must_not_infer_source_end": not bool(
                page["at_source_end"]
            ),
        }
    contract = validate_search_query(
        query,
        allow_empty=False,
        reason_prefix="resource_read_query",
    )
    matches = []
    for index, line in enumerate(lines, start=1):
        folded = line.casefold()
        score = sum(1 for term in contract.terms if term in folded)
        if score:
            matches.append(
                {"line_number": index, "text": line, "score": score}
            )
    matches.sort(key=lambda item: (-int(item["score"]), int(item["line_number"])))
    all_matches = list(matches)
    matches = matches[: max(1, min(int(max_results), 50))]
    matches.sort(key=lambda item: int(item["line_number"]))
    for item in matches:
        item.pop("score", None)
    rendered = "\n".join(
        f"{item['line_number']}: {item['text']}" for item in matches
    )
    while matches and len(rendered.encode("utf-8")) > max_bytes:
        matches.pop()
        rendered = "\n".join(
            f"{item['line_number']}: {item['text']}" for item in matches
        )
    truncated = len(matches) < len(all_matches)
    return {
        "loaded_mode": "search",
        "query": contract.normalized,
        "matches": matches,
        "match_count": len(matches),
        "total_match_count": len(all_matches),
        "content": rendered,
        "truncated": truncated,
        "source_complete": True,
        "content_complete": not truncated,
        "at_source_end": True,
        "total_lines": len(lines),
        "next_start_line": 0,
        "returned_bytes": len(rendered.encode("utf-8")),
        "source_total_bytes": source_bytes,
        "search_complete": True,
        "must_not_infer_no_more_matches": truncated,
    }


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
        "ai_message": f"请询问成员编号（{USER_ID_FORMAT}）、姓名和岗位后调用 setup_identity_tool。姓名和岗位可以稍后补充。",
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
                "validation": USER_ID_PATTERN.pattern,
                "example": "gz10001",
                "ask": f"请回复成员编号（{USER_ID_FORMAT}）、姓名和岗位，例如 gz10001 张三 程序。",
            }
        )
    prompt_parts = []
    if not suggested_user_id:
        prompt_parts.append(f"请回复成员编号（{USER_ID_FORMAT}）、姓名和岗位。姓名和岗位可以稍后补充。")
    else:
        prompt_parts.append(f"我将使用 user_id `{suggested_user_id}` 初始化 shared-context。")
    prompt_parts.append(f"将按现有权限共享此目录的项目上下文 `{workspace_root}`。")
    if containing_workspace:
        prompt_parts.append(f"上层工作区 `{containing_workspace.root_path}` 已接入，本次将单独接入当前目录。")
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
        "purpose": "在 Agent 对话中填写成员编号，完成「共享当前项目」。",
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


def central_route_convergence_status(
    *,
    team: Any,
    registration: Mapping[str, Any],
    project_scopes: list[Mapping[str, Any]],
    scope_sync: Mapping[str, Any] | None,
    governance_sync: Mapping[str, Any],
    artifact_convergence: Mapping[str, Any] | None = None,
    route_work_ran: bool = True,
    require_generated_convergence: bool = True,
) -> str:
    if isinstance(team, DisabledTeamClient):
        return "not_configured"
    if str(registration.get("status", "")) != "ok":
        return "registration_failed"
    if any(
        str(dict(item.get("result", {})).get("status", "")) != "ok"
        for item in project_scopes
    ):
        return "project_scope_failed"
    if not scope_sync_completed(scope_sync):
        return "scope_sync_failed"
    if (
        route_work_ran
        and artifact_convergence is not None
        and not bool(artifact_convergence.get("closed", False))
    ):
        return str(
            artifact_convergence.get("reason")
            or artifact_convergence.get("status")
            or "artifact_convergence_pending"
        )
    if route_work_ran and str(governance_sync.get("status", "")) != "ok":
        return "governance_sync_failed"
    if route_work_ran and require_generated_convergence:
        generated = governance_sync.get("generated")
        if not isinstance(generated, Mapping):
            return "generated_convergence_unknown"
        generated_results = [
            dict(item)
            for item in generated.values()
            if isinstance(item, Mapping)
        ]
        if len(generated_results) != len(generated):
            return "generated_convergence_unknown"
        if any(
            int(item.get("terminal_failure_count", 0) or 0) > 0
            for item in generated_results
        ):
            return "generated_proposals_failed"
        if any(not bool(item.get("converged", False)) for item in generated_results):
            return "generated_proposals_pending"
    return "converged"


def central_identity_convergence_status(
    *,
    team: Any,
    registration: Mapping[str, Any],
    scope_sync: Mapping[str, Any] | None,
) -> str:
    if isinstance(team, DisabledTeamClient):
        return "not_configured"
    if str(registration.get("status", "")) != "ok":
        return "registration_failed"
    if not scope_sync_completed(scope_sync):
        return "scope_sync_failed"
    return "converged"


def scope_sync_completed(
    result: Mapping[str, Any] | None,
) -> bool:
    return bool(
        result is not None
        and str(result.get("status", ""))
        in {"ok", "updated", "unchanged"}
    )


def context_pack_load_state(
    context_pack: Mapping[str, Any],
) -> dict[str, Any]:
    remote_count = len(context_pack.get("loaded_resources", []) or [])
    local_count = len(context_pack.get("local_file_references", []) or [])
    skipped_count = len(context_pack.get("skipped_resources", []) or [])
    if remote_count and not local_count and not skipped_count:
        status = "loaded_remote"
    elif local_count and not remote_count and not skipped_count:
        status = "local_read_required"
    elif remote_count or local_count or skipped_count:
        status = "partial"
    else:
        status = "empty"
    return {
        "load_status": status,
        "remote_content_loaded_count": remote_count,
        "local_file_read_required_count": local_count,
        "skipped_resource_count": skipped_count,
        "remote_content_loaded": remote_count > 0,
        "local_read_required": local_count > 0,
    }


def merge_candidate_payloads(
    local: list[dict[str, Any]],
    central: list[dict[str, Any]],
    limit: int,
    *,
    local_artifact_registry: LocalArtifactRegistry | None = None,
    local_generated_repository: LocalGeneratedAssetRepository | None = None,
    prefer_canonical_artifacts: bool = False,
) -> list[dict[str, Any]]:
    """Fuse ranked lists without interpreting plane-specific score fields.

    Central results may have already passed Design engineering/LLM ordering,
    while local candidates expose a differently calibrated ``confidence``.
    Reciprocal-rank fusion preserves each list's relative order and gives a
    duplicate evidence from both sources without treating a missing score as
    zero relevance.
    """

    # The Central Artifact and Generated planes expose governed Design
    # identity under ``source.metadata``.  Local candidates and the Generic
    # plane already expose the same fields at the top level.  Normalize this
    # transport difference before fusion so real Central responses follow the
    # same object-folding path as local/search-index candidates.
    central = [normalize_design_candidate_fields(item) for item in central]
    local = [normalize_design_candidate_fields(item) for item in local]
    central_to_local: dict[str, str] = {}
    local_to_canonical: dict[str, str] = {}
    fused_payloads: dict[str, dict[str, Any]] = {}
    if local_artifact_registry is not None:
        member_cview_ids = [
            str(member.get("canonical_view_id", ""))
            for candidate in central
            for member in candidate.get("design_artifact_members", [])
            if isinstance(member, Mapping)
            and str(member.get("canonical_view_id", "")).startswith(
                "cview_"
            )
        ]
        if member_cview_ids:
            local_member_bindings = (
                local_artifact_registry
                .get_exact_local_bindings_by_canonical_view_ids(
                    member_cview_ids
                )
            )
            central = [
                attach_local_design_member_refs(
                    candidate,
                    local_member_bindings,
                )
                for candidate in central
            ]
        local_by_view_id = {
            str(
                candidate.get("artifact_view_id")
                or candidate.get("resource_id", "")
            ): candidate
            for candidate in local
            if str(
                candidate.get("artifact_view_id")
                or candidate.get("resource_id", "")
            ).startswith("aview_")
        }
        bindings = local_artifact_registry.get_exact_canonical_view_bindings(
            list(local_by_view_id)
        )
        local_by_canonical_view: dict[
            str, tuple[Mapping[str, Any], dict[str, Any]]
        ] = {}
        for artifact_view_id, local_candidate in local_by_view_id.items():
            binding = bindings.get(artifact_view_id)
            if binding is None or not exact_local_binding_is_current(binding):
                continue
            local_by_canonical_view.setdefault(
                str(binding["canonical_view_id"]),
                (local_candidate, binding),
            )
        for central_candidate in central:
            central_resource_id = str(
                central_candidate.get("resource_id", "")
            )
            matched = local_by_canonical_view.get(central_resource_id)
            if matched is None:
                continue
            local_candidate, binding = matched
            if not exact_canonical_candidate_matches_binding(
                central_candidate,
                binding,
            ):
                continue
            local_resource_id = str(local_candidate["resource_id"])
            if prefer_canonical_artifacts:
                local_to_canonical[local_resource_id] = central_resource_id
                fused_payloads[central_resource_id] = dict(central_candidate)
            else:
                central_to_local[central_resource_id] = local_resource_id
                fused_payloads[local_resource_id] = fuse_exact_artifact_candidate(
                    local_candidate,
                    central_candidate,
                    binding,
                )
    if local_generated_repository is not None:
        central_generated = {
            str(candidate.get("resource_id", "")): candidate
            for candidate in central
            if candidate.get("resource_type") == "design_evolution"
            and str(candidate.get("resource_id", "")).startswith(
                "canonical_"
            )
        }
        for local_candidate in local:
            local_resource_id = str(
                local_candidate.get("resource_id", "")
            )
            if (
                local_candidate.get("resource_type")
                != "design_evolution"
                or not local_resource_id.startswith("local_")
            ):
                continue
            try:
                binding = (
                    local_generated_repository.get_canonical_binding(
                        "design_thinking",
                        local_resource_id,
                    )
                )
            except (ValueError, FileNotFoundError):
                continue
            canonical_id = str(binding.canonical_resource_id)
            central_candidate = central_generated.get(canonical_id)
            if (
                binding.binding_status != "bound"
                or central_candidate is None
                or not exact_generated_candidate_matches_binding(
                    central_candidate,
                    binding,
                )
            ):
                continue
            local_to_canonical[local_resource_id] = canonical_id
            fused = dict(central_candidate)
            local_metadata = local_candidate.get("source", {})
            local_metadata = (
                dict(local_metadata.get("metadata", {}))
                if isinstance(local_metadata, Mapping)
                and isinstance(
                    local_metadata.get("metadata", {}), Mapping
                )
                else {}
            )
            fused["local_generated_projection"] = {
                "resource_id": local_resource_id,
                "local_revision": int(
                    dict(local_metadata.get("revision_ref", {})).get(
                        "local_revision", 0
                    )
                    or 0
                ),
                "binding_status": "bound",
                "canonical_resource_id": canonical_id,
            }
            fused_payloads[canonical_id] = fused

    merged: dict[str, dict[str, Any]] = {}
    rank_state: dict[str, dict[str, Any]] = {}
    canonical_mirrors = set(local_to_canonical.values())
    for source_name, candidates in (("central", central), ("local", local)):
        for index, candidate in enumerate(candidates, start=1):
            resource_id = str(candidate.get("resource_id", ""))
            if not resource_id:
                continue
            merge_key = (
                central_to_local.get(resource_id, resource_id)
                if source_name == "central"
                else local_to_canonical.get(resource_id, resource_id)
            )
            contribution = 1.0 / (60.0 + index)
            state = rank_state.setdefault(
                merge_key,
                {
                    "rank_score": 0.0,
                    "rank_sources": [],
                    "central_rank": 0,
                    "local_rank": 0,
                },
            )
            state["rank_score"] = (
                max(float(state["rank_score"]), contribution)
                if merge_key in canonical_mirrors
                else float(state["rank_score"]) + contribution
            )
            state["rank_sources"].append(
                {"source": source_name, "rank": index}
            )
            state[f"{source_name}_rank"] = index
            if merge_key in fused_payloads:
                merged[merge_key] = dict(fused_payloads[merge_key])
            # Non-Artifact duplicates still retain the central adjudicated
            # payload.  Exact local/canonical Artifact pairs are handled above:
            # the local aview is the single primary candidate and the cview is
            # retained only as an explicit fallback selector.
            elif merge_key not in merged or source_name == "central":
                merged[merge_key] = dict(candidate)
    for resource_id, candidate in merged.items():
        state = rank_state[resource_id]
        candidate["rank_score"] = round(float(state["rank_score"]), 12)
        candidate["rank_sources"] = list(state["rank_sources"])
    ranked = sorted(
        merged.values(),
        key=lambda item: (
            -float(item.get("rank_score", 0.0)),
            next(
                (
                    int(source["rank"])
                    for source in item.get("rank_sources", [])
                    if source.get("source") == "central"
                ),
                1_000_000,
            ),
            next(
                (
                    int(source["rank"])
                    for source in item.get("rank_sources", [])
                    if source.get("source") == "local"
                ),
                1_000_000,
            ),
            str(item.get("resource_id", "")),
        ),
    )
    return fold_design_candidate_groups(ranked, limit=max(0, limit))


def fold_design_candidate_groups(
    candidates: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Return one ranked entry per Design object with exact related resources.

    Artifact current specs and local/central Evolution views are different
    resources, but presenting them as unrelated top-level hits makes one
    design object look like several competing answers.  The already-ranked
    first hit stays primary (so current-solution and rationale queries keep
    their intent-sensitive ordering); the remaining exact selectors are
    disclosed as related resources for progressive loading.
    """

    grouped: dict[tuple[str, str], list[dict[str, Any]]] = {}
    order: list[tuple[str, str]] = []
    passthrough: list[tuple[int, dict[str, Any]]] = []
    for index, candidate in enumerate(candidates):
        resource_type = str(candidate.get("resource_type", ""))
        object_key = str(candidate.get("design_object_key", "")).strip()
        if resource_type not in {"design_artifact", "design_evolution"} or not object_key:
            passthrough.append((index, candidate))
            continue
        selector = candidate.get("exact_selector")
        selector_scope = (
            str(selector.get("scope_ref", ""))
            if isinstance(selector, Mapping)
            else ""
        )
        scope_key = (
            selector_scope
            or str(candidate.get("governed_scope_ref", ""))
            or str(candidate.get("artifact_scope_ref", ""))
            or str(candidate.get("local_workspace_view_ref", ""))
            or f"owner:{candidate.get('owner_user_id', '')}"
        )
        key = (scope_key, object_key)
        if key not in grouped:
            grouped[key] = []
            order.append(key)
        grouped[key].append(candidate)

    positioned: list[tuple[int, dict[str, Any]]] = list(passthrough)
    candidate_positions = {
        str(item.get("resource_id", "")): index
        for index, item in enumerate(candidates)
    }
    for key in order:
        values = grouped[key]
        primary = dict(values[0])
        if len(values) > 1:
            primary["design_resource_group"] = {
                "design_object_key": key[1],
                "resource_count": len(values),
                "primary_selection": "query_rank_primary",
                "primary_resource_type": str(
                    primary.get("resource_type", "")
                ),
                "includes_current_spec": any(
                    str(item.get("resource_type", ""))
                    == "design_artifact"
                    for item in values
                ),
                "includes_evolution": any(
                    str(item.get("resource_type", ""))
                    == "design_evolution"
                    for item in values
                ),
            }
            primary["related_design_resources"] = [
                compact_related_design_resource(item)
                for item in values[1:]
            ]
        positioned.append(
            (
                candidate_positions.get(
                    str(values[0].get("resource_id", "")),
                    len(candidates),
                ),
                primary,
            )
        )
    positioned.sort(key=lambda item: item[0])
    return [item[1] for item in positioned[:limit]]


def compact_related_design_resource(
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    allowed_fields = (
        "resource_id",
        "resource_type",
        "route_scope",
        "title",
        "summary",
        "access_status",
        "exact_selector",
        "artifact_view_id",
        "artifact_view_authority",
        "artifact_scope_ref",
        "governed_scope_ref",
        "local_workspace_view_ref",
        "design_object_key",
        "object_level",
        "parent_object_key",
        "document_role",
        "lifecycle_state",
        "canonical_name",
        "object_aliases",
        "recommend_reason",
        "covered_context_types",
        "context_types",
        "applicable_modules",
        "applicable_files",
        "file_patterns",
        "applicable_features",
        "applicable_phases",
        "task_phases",
        "applicable_tools",
        "applicability",
        "central_applicability",
        "anti_applicability",
        "central_anti_applicability",
    )
    return {
        field: candidate[field]
        for field in allowed_fields
        if field in candidate
    }


def design_identity_projection_for_exact_read(
    resource: ResourceManifest,
    exact_selector: Mapping[str, Any],
) -> dict[str, Any] | None:
    if (
        str(exact_selector.get("plane", "")) not in {"artifact", "generated"}
        or not exact_selector_matches_manifest(exact_selector, resource)
    ):
        return None
    if resource.resource_type not in {"design_artifact", "design_evolution"}:
        return None
    metadata = resource.source.metadata
    object_key = str(metadata.get("design_object_key", "")).strip()
    canonical_name = str(metadata.get("canonical_name", "")).strip()
    if (
        not object_key
        or len(object_key) > 512
        or not canonical_name
        or len(canonical_name) > 512
    ):
        return None
    raw_aliases = metadata.get("object_aliases", [])
    if (
        not isinstance(raw_aliases, (list, tuple))
        or len(raw_aliases) > 64
        or any(
            not isinstance(item, str)
            or not str(item).strip()
            or len(str(item).strip()) > 512
            for item in raw_aliases
        )
    ):
        return None
    governed_scope_ref = str(metadata.get("governed_scope_ref", "")).strip()
    selector_scope_ref = str(exact_selector.get("scope_ref", ""))
    if (
        not governed_scope_ref
        or len(governed_scope_ref) > 512
        or selector_scope_ref != governed_scope_ref
    ):
        return None
    aliases = list(normalize_design_governed_aliases(raw_aliases))
    identity_material = {
        "canonical_object_key": object_key,
        "canonical_name": canonical_name,
        "governed_aliases": aliases,
        "governed_scope_ref": governed_scope_ref,
    }
    return {
        "schema": "design_identity_projection.v1",
        "authority_basis": "exact_selected_governed_manifest",
        "resource_id": resource.resource_id,
        "resource_kind": resource.resource_type,
        **identity_material,
        "identity_digest": sha256_text(
            json.dumps(
                identity_material,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
        "exact_selector_digest": sha256_text(
            json.dumps(
                dict(exact_selector),
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
    }


def normalize_design_candidate_fields(
    candidate: Mapping[str, Any],
) -> dict[str, Any]:
    """Project authoritative Design identity out of plane-specific metadata."""

    result = dict(candidate)
    if str(result.get("resource_type", "")) not in {
        "design_artifact",
        "design_evolution",
    }:
        return result
    source = result.get("source")
    metadata = (
        dict(source.get("metadata", {}))
        if isinstance(source, Mapping)
        and isinstance(source.get("metadata"), Mapping)
        else {}
    )
    bundle = result.get("design_object_bundle")
    bundle_fields = dict(bundle) if isinstance(bundle, Mapping) else {}
    for field in (
        "route_scope",
        "design_domain",
        "object_kind",
        "object_level",
        "standalone_value",
        "parent_object_key",
        "design_object_key",
        "canonical_name",
        "object_aliases",
        "module_terms",
        "document_role",
        "lifecycle_state",
        "governed_scope_ref",
        "covered_context_types",
        "context_types",
        "applicable_modules",
        "applicable_files",
        "file_patterns",
        "applicable_features",
        "applicable_phases",
        "task_phases",
        "applicable_tools",
        "applicability",
        "central_applicability",
        "anti_applicability",
        "central_anti_applicability",
    ):
        if result.get(field) not in (None, "", []):
            continue
        value = metadata.get(field)
        if value in (None, "", []):
            value = bundle_fields.get(field)
        if value not in (None, "", []):
            result[field] = value
    return result


def attach_local_design_member_refs(
    candidate: Mapping[str, Any],
    local_bindings: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    """Prefer an exact local aview without weakening the central selector.

    The central cview remains the remote fallback.  Only a current local
    binding that matches every selector field receives a local read hint; no
    path or raw source metadata is copied into the search result.
    """

    result = dict(candidate)
    raw_members = candidate.get("design_artifact_members", [])
    if not isinstance(raw_members, list):
        return result
    members: list[Any] = []
    for raw_member in raw_members:
        if not isinstance(raw_member, Mapping):
            members.append(raw_member)
            continue
        member = dict(raw_member)
        canonical_view_id = str(
            member.get("canonical_view_id", "")
        )
        binding = local_bindings.get(canonical_view_id)
        if (
            binding is not None
            and exact_local_binding_is_current(binding)
            and exact_canonical_candidate_matches_binding(
                {
                    "resource_id": canonical_view_id,
                    "exact_selector": member.get("exact_selector"),
                },
                binding,
            )
        ):
            artifact_view_id = str(binding["artifact_view_id"])
            member["local_artifact_view_id"] = artifact_view_id
            member["preferred_read"] = {
                "resource_id": artifact_view_id,
                "read_path": "local_agent_file_tools_preferred",
                "requires_exact_local_binding": True,
            }
        members.append(member)
    result["design_artifact_members"] = members
    return result


def exact_local_binding_is_current(binding: Mapping[str, Any]) -> bool:
    return bool(
        str(binding.get("status", "")) == "bound"
        and str(binding.get("local_view_lifecycle_status", "")) == "active"
        and int(binding.get("artifact_view_revision", 0) or 0)
        == int(binding.get("local_view_revision", 0) or 0)
        and int(binding.get("accepted_local_record_revision", 0) or 0)
        == int(binding.get("local_source_record_revision", 0) or 0)
        and str(binding.get("canonical_content_digest", ""))
        == str(binding.get("local_content_digest", ""))
    )


def exact_canonical_candidate_matches_binding(
    central_candidate: Mapping[str, Any],
    binding: Mapping[str, Any],
) -> bool:
    selector = central_candidate.get("exact_selector")
    if not isinstance(selector, Mapping):
        return False
    if str(selector.get("plane", "")) != "artifact":
        return False
    exact_pairs = (
        ("canonical_resource_id", "canonical_resource_id"),
        ("canonical_view_id", "canonical_view_id"),
        ("canonical_record_revision", "canonical_record_revision"),
        ("canonical_view_revision", "canonical_view_revision"),
        ("canonical_content_digest", "content_digest"),
        ("view_scope_ref", "scope_ref"),
    )
    for binding_field, selector_field in exact_pairs:
        if str(binding.get(binding_field, "")) != str(
            selector.get(selector_field, "")
        ):
            return False
    if str(central_candidate.get("resource_id", "")) != str(
        binding.get("canonical_view_id", "")
    ):
        return False
    return True


def exact_generated_candidate_matches_binding(
    central_candidate: Mapping[str, Any],
    binding: Any,
) -> bool:
    """Verify that a visible canonical Generated hit is the bound head."""

    selector = central_candidate.get("exact_selector")
    if not isinstance(selector, Mapping):
        return False
    canonical_id = str(binding.canonical_resource_id)
    return bool(
        str(selector.get("plane", "")) == "generated"
        and str(central_candidate.get("resource_id", ""))
        == canonical_id
        and str(selector.get("resource_id", "")) == canonical_id
        and str(selector.get("canonical_resource_id", ""))
        == canonical_id
        and int(selector.get("canonical_revision", 0) or 0)
        == int(binding.accepted_canonical_revision)
        and str(selector.get("content_digest", ""))
        == str(binding.accepted_canonical_content_hash)
    )


def fuse_exact_artifact_candidate(
    local_candidate: Mapping[str, Any],
    central_candidate: Mapping[str, Any],
    binding: Mapping[str, Any],
) -> dict[str, Any]:
    fused = dict(local_candidate)
    source = central_candidate.get("source", {})
    source_metadata = (
        dict(source.get("metadata", {}))
        if isinstance(source, Mapping)
        and isinstance(source.get("metadata", {}), Mapping)
        else {}
    )
    content_index = central_candidate.get("content_index", {})
    central_index = (
        dict(content_index) if isinstance(content_index, Mapping) else {}
    )
    central_summary = str(
        central_index.get("summary")
        or central_candidate.get("summary", "")
    )
    if central_summary:
        fused["summary"] = central_summary
    for field in ("tags", "intents"):
        values = central_index.get(field, [])
        if isinstance(values, list) and values:
            fused[field] = [str(item) for item in values]
    recommend_reason = str(
        central_candidate.get("recommend_reason", "")
        or source_metadata.get("central_recommend_reason", "")
    )
    if recommend_reason:
        fused["recommend_reason"] = recommend_reason
    for field in (
        "design_artifact_members",
        "design_artifact_member_count",
        "design_artifact_members_truncated",
        "design_object_bundle",
        "source_observed_at",
        "central_indexed_at",
    ):
        if field in central_candidate:
            fused[field] = central_candidate[field]
    risk_flags = [
        str(item)
        for item in source_metadata.get("central_risk_flags", [])
        if str(item)
    ]
    fused["risk_flags"] = risk_flags
    fused["applicability"] = [
        str(item)
        for item in source_metadata.get("central_applicability", [])
        if str(item)
    ]
    fused["anti_applicability"] = [
        str(item)
        for item in source_metadata.get("central_anti_applicability", [])
        if str(item)
    ]
    fused["requires_user_confirmation"] = requires_confirmation_for_risks(
        risk_flags
    )
    fused["candidate_identity"] = (
        "exact_local_artifact_with_canonical_governance"
    )
    fused["canonical_governance"] = {
        "source": "central_artifact_registry",
        "canonical_resource_id": str(binding["canonical_resource_id"]),
        "canonical_view_id": str(binding["canonical_view_id"]),
        "canonical_record_revision": int(
            binding["canonical_record_revision"]
        ),
        "canonical_view_revision": int(binding["canonical_view_revision"]),
        "content_digest": str(binding["canonical_content_digest"]),
        "scope_ref": str(binding["view_scope_ref"]),
        "directory_class": str(
            source_metadata.get("central_directory_class", "")
        ),
        "recommend_reason": recommend_reason,
        "risk_flags": risk_flags,
        "applicability": list(fused["applicability"]),
        "anti_applicability": list(fused["anti_applicability"]),
    }
    # A fused local aview is always read with native Agent file tools. Keep
    # central governance metadata for explanation and ranking, but expose no
    # second read path that could bypass the richer local file capabilities.
    fused.pop("exact_selector", None)
    return fused


def exact_local_canonical_pack_suppressions(
    resource_ids: list[str],
    selector_index: Mapping[str, Mapping[str, Any]],
    registry: LocalArtifactRegistry,
) -> dict[str, str]:
    """Prefer an exact local aview when the same cview was also requested.

    The decision is made before Pack reads begin, so input order cannot cause
    the same physical Artifact to be loaded once through the central owner
    endpoint and once as a local file reference.
    """

    local_ids = [
        str(resource_id)
        for resource_id in resource_ids
        if str(resource_id).startswith("aview_")
    ]
    central_ids = [
        str(resource_id)
        for resource_id in resource_ids
        if str(resource_id).startswith("cview_")
        and str(resource_id) in selector_index
    ]
    bindings = registry.get_exact_canonical_view_bindings(local_ids)
    local_by_canonical_view = {
        str(binding["canonical_view_id"]): local_id
        for local_id, binding in bindings.items()
        if exact_local_binding_is_current(binding)
    }
    suppressed: dict[str, str] = {}
    for central_id in central_ids:
        selector = selector_index[central_id]
        local_id = local_by_canonical_view.get(central_id)
        binding = bindings.get(local_id or "")
        if binding is None or not exact_canonical_candidate_matches_binding(
            {
                "resource_id": central_id,
                "exact_selector": selector,
            },
            binding,
        ):
            continue
        suppressed[central_id] = str(local_id)
    return suppressed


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
    generated_identity_kind = str(
        resource.source.metadata.get("identity_kind", "")
    )
    if generated_identity_kind in {
        "local_generated_asset",
        "canonical_generated_asset",
    }:
        operations = ["summary", "search", "line_range", "full_text"]
    risks = central_risk_flags(resource)
    if blocks_full_read_for_risks(risks):
        operations = ["summary"]
    if local_reference:
        requires_workspace_access = bool(
            local_reference.get("requires_agent_workspace_access", False)
        )
        return {
            "read_path": "local_agent_file_tools_preferred",
            "reason": (
                "该资源位于同一电脑的另一个已授权工作区；"
                "shared-context 返回经本地授权验证的绝对路径，Agent 仍应使用"
                "原生文件工具读取、搜索和编辑。如 Agent 沙箱拒绝该路径，"
                "应请求加入工作区或目录权限，不得默认改走 owner-side read-through。"
                if requires_workspace_access
                else "该资源已映射到本机文件；shared-context 只负责发现和指路，Agent 应使用普通本地文件工具读取、搜索和编辑。"
            ),
            "local_relative_path": local_reference.get("local_relative_path", ""),
            "local_absolute_path": local_reference.get("local_absolute_path", ""),
            "local_resolution_reason": local_reference.get("reason", ""),
            "hash_status": local_reference.get("hash_status", ""),
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": False,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "requires_agent_workspace_access": requires_workspace_access,
            "recommended_flow": [
                "use_normal_agent_file_search_or_read_for_same_device_file",
                "request_agent_workspace_access_if_native_tools_reject_absolute_path",
                "use_shared_context_read_through_only_for_other_devices",
            ],
        }
    if generated_identity_kind == "local_generated_asset":
        return {
            "read_path": "shared_context_local_generated_exact_revision",
            "reason": "这是 Sidecar 生成资产，不是工作区文件；按 Manifest 固定的 local revision/hash 从本机 Generated Repository 渐进读取。",
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": True,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "recommended_flow": [
                "read_context_resource:summary",
                "read_context_resource:search_or_line_range",
                "get_context_pack_when_full_revision_is_needed",
            ],
        }
    if generated_identity_kind == "canonical_generated_asset":
        return {
            "read_path": "shared_context_canonical_generated_exact_revision",
            "reason": "这是中央 Generated 资产；只能按搜索结果固定的 canonical revision/hash/scope grant 渐进读取。",
            "allowed_shared_context_operations": operations,
            "must_not_use_path_for_remote": True,
            "must_not_modify_remote": True,
            "supports_progressive_disclosure": True,
            "recommended_flow": [
                "read_context_resource:summary",
                "read_context_resource:search_or_line_range",
                "get_context_pack_when_full_revision_is_needed",
            ],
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


def progressive_read_claim_guard(
    result: Mapping[str, Any],
    operation: str,
) -> dict[str, Any]:
    """Turn paging metadata into an explicit Agent-facing fact contract."""

    status = str(result.get("status", ""))
    loaded_mode = str(result.get("loaded_mode", operation))
    if status not in {"readable_now", "summary_only"}:
        return {}
    if operation == "summary" or loaded_mode in {
        "summary",
        "summary_snapshot",
    }:
        return {
            "completion_contract": {
                "response_kind": "summary_not_source_body",
                "source_file_fully_read_in_this_response": False,
                "continuation_required": False,
            },
            "must_not_claim": [
                "本次只读取了摘要，不得声称已读取、完整展开或核对源文件正文。"
            ],
        }
    if "source_complete" not in result:
        return {}

    source_complete = result.get("source_complete") is True
    content_complete = result.get("content_complete") is True
    at_source_end = result.get("at_source_end") is True
    next_start_line = int(result.get("next_start_line", 0) or 0)
    base = {
        "source_file_fully_read_in_this_response": content_complete,
        "source_snapshot_addressable": source_complete,
        "at_source_end": at_source_end,
        "next_start_line": next_start_line,
    }
    if operation == "full_text":
        must_not_claim: list[str] = []
        if not content_complete:
            must_not_claim.append(
                "本次 full_text 只返回源文件的一页，不得据此声称已完整读取、完整复刻或证明原文件在此结束。"
            )
        if at_source_end and not content_complete:
            must_not_claim.append(
                "本页虽然到达源文件末尾，但只有在同一 exact selector/content hash 下已从第 1 行连续读取到本页，才能对合并后的内容声称完整。"
            )
        return {
            "completion_contract": {
                **base,
                "response_kind": (
                    "complete_source"
                    if content_complete
                    else "bounded_source_page"
                ),
                "continuation_required": not at_source_end,
                "completion_proof": (
                    "content_complete_true"
                    if content_complete
                    else "read_contiguous_pages_from_line_1_until_at_source_end_true"
                ),
            },
            "must_not_claim": must_not_claim,
        }
    if operation == "line_range":
        return {
            "completion_contract": {
                **base,
                "response_kind": "selected_line_range",
                "requested_range_complete": result.get("range_complete")
                is True,
                "continuation_required": bool(
                    result.get("must_not_infer_source_end", False)
                ),
            },
            "must_not_claim": (
                []
                if content_complete
                else [
                    "本次只读取了指定行范围；不得把该范围的结尾当作源文件结尾，也不得声称已完整读取原文。"
                ]
            ),
        }
    if operation == "search":
        matches_complete = result.get("content_complete") is True
        return {
            "completion_contract": {
                **base,
                "response_kind": "whole_source_search_results",
                "source_search_complete": result.get("search_complete")
                is True,
                "returned_matches_complete": matches_complete,
                "continuation_required": False,
            },
            "must_not_claim": (
                []
                if matches_complete
                else [
                    "搜索已扫描整份源文件，但返回命中受响应预算限制；不得声称当前列表包含全部命中。请缩小查询词后再搜。"
                ]
            ),
        }
    return {}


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
    share_command = normalized.rstrip("。.!！").strip().removeprefix("请").strip()
    if share_command in {"共享当前项目", "共享这个项目"}:
        return True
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
    has_user_marker = any(marker in normalized for marker in ["用户", "同事", "成员", "账号", "user"])
    has_context_marker = any(marker in normalized for marker in ["项目", "资源", "能力", "工作区", "上下文", "有什么", "有哪些", "看一下", "查一下"])
    if not (has_user_marker and has_context_marker):
        return ""
    # Prefer legacy gz#### anywhere in the sentence for backwards compatibility.
    legacy = re.search(r"\bgz[0-9]{4,5}\b", normalized)
    if legacy:
        return legacy.group(0)
    # Otherwise look for a concrete 4+ alphanumeric account ID right after a member marker.
    after_marker = re.search(
        rf"(?:用户|同事|成员|账号|user)\s*[:：]?\s*({USER_ID_BODY})\b",
        normalized,
    )
    if after_marker:
        cand = after_marker.group(1)
        if cand not in RESERVED_USER_IDS and cand not in {
            "project",
            "projects",
            "context",
            "resource",
            "resources",
            "workspace",
            "info",
            "list",
            "show",
            "check",
            "help",
            "status",
        }:
            return cand
    return ""


def enable_workspace_message(ready: dict[str, Any]) -> str:
    status = ready.get("status")
    if status == "ready":
        workspace = ready.get("workspace", {})
        root = workspace.get("root_path") or workspace.get("workspace_root") or workspace.get("workspace_path") or ""
        return f"当前项目 `{root}` 已接入 shared-context，可按现有权限共享项目上下文。"
    if status == "identity_required":
        return "共享当前项目前，请先在对话中收集成员编号，再按 agent_setup_flow 继续。"
    if status == "setup_required":
        return "当前目录可以接入 shared-context。请按 agent_setup_flow 继续完成「共享当前项目」。"
    return str(ready.get("ai_message") or "请按返回状态继续处理「共享当前项目」。")


def wants_public_project_view(query: str) -> bool:
    normalized = query.strip().lower()
    if not normalized:
        return False
    if "公共项目" not in normalized and "public project" not in normalized:
        return False
    return any(token in normalized for token in ["提成", "提升", "建立", "创建", "设为", "promote", "create"])


def shared_context_context_intent(query: str) -> str:
    normalized = query.strip().lower()
    if not normalized:
        return ""
    if any(
        phrase in normalized
        for phrase in [
            "加载当前项目规则",
            "重新加载当前项目规则",
            "加载当前项目上下文",
            "load current project rules",
            "reload project rules",
        ]
    ):
        return "load_project_context"
    if any(
        phrase in normalized
        for phrase in [
            "记录这次方案调整",
            "记录刚才的方案调整",
            "更新设计演进",
            "刷新设计演进",
            "record this design change",
            "refresh design evolution",
        ]
    ):
        return "record_design_change"
    if any(
        phrase in normalized
        for phrase in [
            "总结一下当前方案",
            "总结刚才的方案",
            "当前方案为什么",
            "summarize current design",
        ]
    ):
        return "summarize_design"
    refresh_phrases = [
        "刷新当前项目",
        "刷新这个项目",
        "刷新项目上下文",
        "刷新当前项目上下文",
        "刷新当前项目规则",
        "刷新项目规则",
        "重新索引当前项目",
        "重新索引项目",
        "更新当前项目上下文",
        "refresh current project",
        "refresh workspace",
        "refresh project context",
        "reindex workspace",
    ]
    if any(phrase in normalized for phrase in refresh_phrases):
        return "refresh_project_context"
    if any(
        phrase in normalized
        for phrase in [
            "当前项目规则",
            "当前项目上下文",
            "查看项目规则",
            "项目规则是什么",
            "current project rules",
        ]
    ):
        return "load_project_context"
    return ""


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
    request = {
        "canonical_resource_id": canonical_id,
        "exact_revision": exact_revision,
        "operation": operation,
        "scope_ref": scope_ref,
        "grant_id": grant_id,
    }
    if operation == "search":
        contract = validate_search_query(
            query,
            allow_empty=False,
            reason_prefix="canonical_generated_search_query",
        )
        request["query"] = contract.normalized
    elif operation == "line_range":
        request["start_line"] = max(1, int(start_line))
        request["line_count"] = max(1, min(500, int(line_count)))
    return request


def local_generated_exact_read_version(
    resource: ResourceManifest,
) -> dict[str, Any]:
    """Extract the immutable local Generated revision selected by a manifest."""

    metadata = dict(resource.source.metadata)
    revision_ref = metadata.get("revision_ref")
    if not isinstance(revision_ref, dict):
        raise ValueError("local_generated_exact_read_version_required")
    route_scope = str(metadata.get("route_scope", ""))
    exact_revision = int(revision_ref.get("local_revision", 0) or 0)
    exact_hash = str(revision_ref.get("local_content_hash", ""))
    if (
        metadata.get("identity_kind") != "local_generated_asset"
        or metadata.get("manifest_kind") != "generated_route_asset"
        or str(metadata.get("resource_ref", "")) != resource.resource_id
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,191}", route_scope)
        or exact_revision < 1
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", exact_hash)
        or resource.source.last_known_hash != exact_hash
    ):
        raise ValueError("local_generated_exact_read_version_required")
    return {
        "route_scope": route_scope,
        "exact_local_revision": exact_revision,
        "expected_local_content_hash": exact_hash,
    }


def progressive_generated_text_slice(
    content: str,
    *,
    operation: str,
    summary: str,
    query: str,
    start_line: int,
    line_count: int,
    max_results: int,
) -> str:
    if operation not in {"summary", "search", "line_range", "full_text"}:
        raise ValueError("generated_read_operation_invalid")
    if operation == "summary":
        return str(summary)
    if operation == "full_text":
        return content
    lines = content.splitlines()
    if operation == "line_range":
        start = max(1, int(start_line)) - 1
        count = max(1, min(500, int(line_count)))
        return "\n".join(lines[start : start + count])
    terms = bounded_search_query_terms(
        query,
        allow_empty=False,
        reason_prefix="generated_search_query",
    )
    limit = max(1, min(100, int(max_results)))
    if not terms:
        return "\n".join(lines[:limit])
    scored: list[tuple[int, int, str]] = []
    for index, line in enumerate(lines):
        folded = line.casefold()
        score = sum(1 for term in terms if term in folded)
        if score:
            scored.append((score, index, line))
    selected = sorted(scored, key=lambda item: (-item[0], item[1]))[:limit]
    selected.sort(key=lambda item: item[1])
    return "\n".join(item[2] for item in selected)


def index_exact_selectors(
    resource_ids: list[str],
    exact_selectors: list[Mapping[str, Any]] | None,
) -> tuple[dict[str, dict[str, Any]], dict[str, Any] | None]:
    """Validate the closed selector set supplied to a Context Pack."""

    if exact_selectors is None:
        return {}, None
    if not isinstance(exact_selectors, list):
        return {}, {
            "status": "invalid_request",
            "reason": "exact_selectors_array_required",
            "resource_ids": list(resource_ids),
        }
    requested = {str(item) for item in resource_ids}
    indexed: dict[str, dict[str, Any]] = {}
    for raw_selector in exact_selectors:
        try:
            selector = validate_exact_resource_selector(raw_selector)
        except (TypeError, ValueError) as exc:
            return {}, {
                "status": "invalid_request",
                "reason": str(exc),
                "resource_ids": list(resource_ids),
            }
        resource_id = str(selector["resource_id"])
        if resource_id not in requested:
            return {}, {
                "status": "invalid_request",
                "reason": "exact_selector_resource_not_requested",
                "resource_id": resource_id,
                "resource_ids": list(resource_ids),
            }
        if resource_id in indexed:
            return {}, {
                "status": "invalid_request",
                "reason": "duplicate_exact_selector_resource_id",
                "resource_id": resource_id,
                "resource_ids": list(resource_ids),
            }
        indexed[resource_id] = selector
    return indexed, None


def background_discovery_reserve_seconds(total_seconds: float) -> float:
    """Reserve a bounded, explicit tail for Route-neutral event discovery."""

    total = max(0.1, float(total_seconds))
    return min(
        BACKGROUND_DISCOVERY_RESERVE_MAX_SECONDS,
        max(1.0, total * 0.2),
        total * 0.5,
    )


def earliest_route_due_epoch(
    route_results: list[dict[str, Any]],
) -> int:
    """Return the earliest durable Route retry without scheduling discovery.

    Route engines expose scheduling facts under ``remaining_due`` after they
    finish a drain, and under ``due`` when the drain is idle.  Only their
    explicit epoch is considered; arbitrary retry strings and event timing do
    not gain authority over the generic background worker.
    """

    candidates: list[int] = []
    for result in route_results:
        for group_name in ("remaining_due", "due"):
            group = result.get(group_name)
            if not isinstance(group, dict):
                continue
            for value in group.values():
                if not isinstance(value, dict):
                    continue
                due_epoch = int(value.get("next_due_at_epoch", 0) or 0)
                if due_epoch > 0:
                    candidates.append(due_epoch)
    return min(candidates, default=0)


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


def server_side_llm_status(
    team: Any,
    check_connection: bool = False,
) -> dict[str, Any]:
    role = "central_server_owned"
    try:
        health_method = getattr(team, "health", None)
        if not callable(health_method):
            raise AttributeError("broker_health_method_missing")
        health = health_method()
    except Exception as exc:
        reason = f"{type(exc).__name__}:{exc}"
        return {
            "role": role,
            "status": "broker_unavailable",
            "reason": reason,
            "note": "无法确认中央进程契约，未在本机伪执行 Central Steward LLM 检查。",
            "doctor": {"status": "broker_unavailable", "reason": reason},
        }
    if not isinstance(health, Mapping):
        return {
            "role": role,
            "status": "broker_contract_invalid",
            "reason": "broker_health_object_required",
            "note": "中央健康响应无效，未在本机伪执行 Central Steward LLM 检查。",
            "doctor": {
                "status": "broker_contract_invalid",
                "reason": "broker_health_object_required",
            },
        }
    health_status = str(health.get("status", ""))
    if health_status in {"central_not_configured", "broker_unavailable"}:
        reason = str(health.get("reason", health_status))
        return {
            "role": role,
            "status": health_status,
            "reason": reason,
            "broker_health": dict(health),
            "note": "中央服未配置或不可达，server_side_llm 未执行。",
            "doctor": {"status": health_status, "reason": reason},
        }
    mismatches = broker_contract_mismatches(health)
    if mismatches:
        return {
            "role": role,
            "status": "broker_contract_mismatch",
            "reason": "broker_restart_or_upgrade_required",
            "mismatches": mismatches,
            "broker_health": dict(health),
            "note": "当前端口由旧版或不匹配的 Broker 进程提供，未调用其 LLM doctor。",
            "doctor": {
                "status": "broker_contract_mismatch",
                "reason": "broker_restart_or_upgrade_required",
            },
        }
    doctor_method = getattr(team, "llm_doctor", None)
    if not callable(doctor_method):
        return {
            "role": role,
            "status": "broker_contract_invalid",
            "reason": "broker_llm_doctor_method_missing",
            "broker_health": dict(health),
            "doctor": {
                "status": "broker_contract_invalid",
                "reason": "broker_llm_doctor_method_missing",
            },
        }
    try:
        response = doctor_method(check_connection=check_connection)
    except Exception as exc:
        reason = f"{type(exc).__name__}:{exc}"
        return {
            "role": role,
            "status": "broker_unavailable",
            "reason": reason,
            "broker_health": dict(health),
            "doctor": {"status": "broker_unavailable", "reason": reason},
        }
    if not isinstance(response, Mapping):
        response = {
            "status": "broker_contract_invalid",
            "reason": "broker_llm_doctor_response_object_required",
        }
    if response.get("status") in {
        "broker_unavailable",
        "broker_request_failed",
    }:
        reason = str(response.get("reason", response.get("status")))
        return {
            "role": role,
            "status": str(response["status"]),
            "reason": reason,
            "broker_health": dict(health),
            "doctor": {
                "status": str(response["status"]),
                "reason": reason,
            },
        }
    expected_fields = {
        "status",
        "service_contract",
        "build_contract",
        "doctor_contract",
        "execution",
        "check_connection",
        "doctor",
    }
    response_fields = set(response)
    doctor = response.get("doctor")
    response_valid = (
        response_fields == expected_fields
        and response.get("service_contract") == BROKER_SERVICE_CONTRACT
        and response.get("build_contract") == BROKER_BUILD_CONTRACT
        and response.get("doctor_contract") == BROKER_LLM_DOCTOR_CONTRACT
        and response.get("execution") == "broker_process"
        and response.get("check_connection") is bool(check_connection)
        and isinstance(doctor, Mapping)
    )
    if not response_valid:
        reason = str(
            response.get("reason")
            or response.get("status")
            or "broker_llm_doctor_contract_invalid"
        )
        return {
            "role": role,
            "status": "broker_contract_invalid",
            "reason": reason,
            "broker_health": dict(health),
            "broker_response": dict(response),
            "doctor": {
                "status": "broker_contract_invalid",
                "reason": reason,
            },
        }
    doctor_payload = dict(doctor)
    ready = (
        response.get("status") == "ok"
        and doctor_payload.get("status") == "ready"
    )
    return {
        "role": role,
        "status": "ready" if ready else "warning",
        "execution": "broker_process",
        "check_connection": bool(check_connection),
        "broker_health_status": health_status,
        "note": "Central Steward LLM 检查由当前 Broker 进程执行。",
        "doctor": doctor_payload,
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
    workspace_root = Path(workspace.root_path).resolve()
    if resource.source.relative_path:
        candidate = (
            workspace_root / resource.source.relative_path
        ).resolve()
        try:
            candidate.relative_to(workspace_root)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.exists() and candidate.is_file():
            return candidate
    if allow_locator and resource.source.locator:
        candidate = Path(resource.source.locator).expanduser().resolve()
        try:
            candidate.relative_to(workspace_root)
        except ValueError:
            candidate = None
        if candidate is not None and candidate.exists() and candidate.is_file():
            return candidate
    return None


def local_file_reference(
    resource: ResourceManifest,
    local_path: Path,
    workspace: Any | None,
    reason: str,
    project_id: str = "",
    source_workspace_id: str = "",
) -> dict[str, Any]:
    local_path = local_path.resolve()
    local_relative_path = ""
    if workspace is not None:
        workspace_root = Path(workspace.root_path).resolve()
        try:
            local_relative_path = local_path.relative_to(
                workspace_root
            ).as_posix()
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
        "source_workspace_id": source_workspace_id,
        "requires_agent_workspace_access": not bool(local_relative_path),
        "recommended_flow": [
            "rg_or_agent_file_search",
            "read_local_file_lines",
            "edit_with_agent_file_tools_if_needed",
        ],
        "shared_context_did_not_read_raw_text": True,
    }
    if not local_relative_path:
        payload["local_absolute_path"] = str(local_path)
    if hash_status == "different":
        payload["warning"] = "local_file_hash_differs_from_manifest_use_current_workspace_as_fact"
    return payload


def authorized_same_device_artifact_path(
    resource: ResourceManifest,
    source_workspace: Any | None,
    policies: LocalPolicies,
) -> Path | None:
    """Resolve an owner-local Artifact only inside an authorized local root.

    The current Agent workspace is deliberately not the authority here.  A
    same-endpoint owner may have several enabled workspaces, and the purpose
    of the local locator vault is to return the exact native path without
    routing a local file through the Central Broker.  Policy validation still
    confines the locator to its registered source workspace or an explicitly
    authorized personal root.
    """

    if source_workspace is not None and not bool(source_workspace.enabled):
        source_workspace = None
    candidates: list[Path] = []
    if source_workspace is not None and resource.source.relative_path:
        candidates.append(
            Path(source_workspace.root_path)
            / resource.source.relative_path
        )
    if resource.source.locator:
        candidates.append(Path(resource.source.locator).expanduser())
    allowed_roots = [
        Path(item).expanduser()
        for item in policies.allowed_personal_asset_roots
    ]
    gate = PolicyGate(policies)
    seen: set[str] = set()
    for candidate in candidates:
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        key = str(resolved).casefold()
        if key in seen:
            continue
        seen.add(key)
        try:
            gate.validate_local_path(
                resolved,
                allowed_roots,
                source_workspace,
            )
        except (OSError, PolicyError):
            continue
        return resolved
    return None


def local_file_tools_result(resource: ResourceManifest, operation: str, reference: dict[str, Any]) -> dict[str, Any]:
    cross_workspace = bool(
        reference.get("requires_agent_workspace_access", False)
    )
    return {
        "status": "use_local_file_tools",
        "resource_id": resource.resource_id,
        "operation": operation,
        "loaded_mode": "local_file_reference",
        "content_hash": reference.get("content_hash") or resource.source.last_known_hash,
        "local_content_hash": reference.get("local_content_hash", ""),
        "hash_status": reference.get("hash_status", ""),
        "source_boundary": "same_endpoint_authorized_file_reference",
        "reason": (
            "same_device_registered_workspace_file_should_be_read_with_agent_native_file_tools"
            if cross_workspace
            else "current_workspace_file_should_be_read_with_agent_native_file_tools"
        ),
        "local_relative_path": reference.get("local_relative_path", ""),
        "local_absolute_path": reference.get("local_absolute_path", ""),
        "path_display": reference.get("path_display") or resource.source.path_display or resource.source.relative_path,
        "content": "",
        "matches": [],
        "lines": [],
        "shared_context_did_not_read_raw_text": True,
        "requires_agent_workspace_access": cross_workspace,
        "recommended_flow": [
            "rg_or_agent_file_search",
            "read_local_file_lines",
            "edit_with_agent_file_tools_if_needed",
            "request_agent_workspace_access_if_native_tools_reject_absolute_path",
        ],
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


def _progress_canonical_json(value: Any) -> str:
    return json.dumps(
        utf8_safe_json_value(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _progress_require_business_item(
    value: Mapping[str, Any],
    *,
    allowed: set[str],
    required: set[str],
    label: str,
) -> dict[str, Any]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{label}_object_required")
    unknown = sorted(set(value) - allowed)
    if unknown:
        raise ValueError(f"{label}_unknown_fields:" + ",".join(unknown))
    missing = sorted(required - set(value))
    if missing:
        raise ValueError(f"{label}_required_fields_missing:" + ",".join(missing))
    return {str(key): utf8_safe_json_value(item) for key, item in value.items()}


def _progress_catalog_object_id(
    prefix: str,
    *,
    project_id: str,
    principal_user_id: str,
    expected_catalog_revision: int,
    client_ref: str,
    item: Mapping[str, Any],
) -> str:
    return stable_id(
        prefix,
        _progress_canonical_json(
            {
                "project_id": project_id,
                "principal_user_id": principal_user_id,
                "expected_catalog_revision": expected_catalog_revision,
                "client_ref": client_ref,
                "item": item,
            }
        ),
    )


def _progress_standard_stages() -> list[dict[str, Any]]:
    return [
        {"stage_id": "planning", "title": "方案与边界确认", "sequence": 1},
        {"stage_id": "implementation", "title": "开发实现", "sequence": 2},
        {"stage_id": "verification", "title": "测试验证", "sequence": 3},
        {"stage_id": "acceptance", "title": "验收完成", "sequence": 4},
    ]


def _progress_required_checks(
    value: Any,
    *,
    standard: bool,
) -> list[dict[str, str]]:
    if standard:
        return [
            {
                "check_id": "implementation-complete",
                "title": "实现内容与任务边界完整交付",
            },
            {
                "check_id": "tests-pass",
                "title": "相关自动化或人工测试通过",
            },
            {
                "check_id": "acceptance-confirmed",
                "title": "验收条件由负责人确认",
            },
        ]
    if not isinstance(value, list):
        raise ValueError("required_checks_array_required")
    result: list[dict[str, str]] = []
    for raw in value:
        item = _progress_require_business_item(
            raw,
            allowed={"check_id", "title"},
            required={"check_id", "title"},
            label="required_check",
        )
        result.append(
            {
                "check_id": str(item["check_id"]),
                "title": str(item["title"]),
            }
        )
    return result


def _progress_feature_policy(item: Mapping[str, Any]) -> dict[str, Any]:
    profile = str(
        item.get(
            "verification_profile_id", "derived_required_work_packages"
        )
    )
    if profile == "derived_required_work_packages":
        return {"aggregation_mode": "derived_from_required_work_packages"}
    if profile != "additional_required_checks":
        raise ValueError("feature_verification_profile_invalid")
    return {
        "aggregation_mode": "additional_required_checks",
        "verification_kind": str(
            item.get("verification_kind", "acceptance")
        ),
        "required_checks": _progress_required_checks(
            item.get("required_checks", []), standard=False
        ),
        "verification_owner_user_ids": [
            str(value)
            for value in item.get("verification_owner_user_ids", [])
        ],
        "verification_role": str(
            item.get("verification_role", "acceptance_owner")
        ),
        "authorized_result_sources": ["authenticated_mcp_attestation"],
        "pass_condition": "all_required_checks_pass",
        "delivery_subject_policy": {
            "allowed_subject_kinds": [
                str(value)
                for value in item.get(
                    "allowed_delivery_subject_kinds",
                    ["commit", "build", "artifact", "document", "acceptance_subject"],
                )
            ],
            "require_subject_digest": bool(
                item.get("require_subject_digest", True)
            ),
        },
    }


def _progress_work_package_policy(
    item: Mapping[str, Any],
) -> dict[str, Any] | None:
    profile = str(
        item.get(
            "verification_profile_id", "implementation_test_acceptance"
        )
    )
    if not profile:
        return None
    if profile not in {"implementation_test_acceptance", "custom"}:
        raise ValueError("work_package_verification_profile_invalid")
    acceptance_owners = [
        str(value) for value in item.get("acceptance_owner_user_ids", [])
    ]
    testers = [str(value) for value in item.get("tester_user_ids", [])]
    default_role = "acceptance_owner" if acceptance_owners else "tester"
    role = str(item.get("verification_role", default_role))
    owners = [
        str(value)
        for value in item.get(
            "verification_owner_user_ids",
            acceptance_owners if role == "acceptance_owner" else testers,
        )
    ]
    return {
        "verification_kind": str(
            item.get("verification_kind", "acceptance")
        ),
        "required_checks": _progress_required_checks(
            item.get("required_checks", []),
            standard=profile == "implementation_test_acceptance",
        ),
        "verification_owner_user_ids": owners,
        "verification_role": role,
        "authorized_result_sources": ["authenticated_mcp_attestation"],
        "pass_condition": "all_required_checks_pass",
        "delivery_subject_policy": {
            "allowed_subject_kinds": [
                str(value)
                for value in item.get(
                    "allowed_delivery_subject_kinds",
                    ["commit", "build", "artifact", "document", "acceptance_subject"],
                )
            ],
            "require_subject_digest": bool(
                item.get("require_subject_digest", True)
            ),
        },
    }


_PROGRESS_POLICY_INPUT_FIELDS = {
    "verification_profile_id",
    "verification_kind",
    "required_checks",
    "verification_owner_user_ids",
    "verification_role",
    "allowed_delivery_subject_kinds",
    "require_subject_digest",
}


def _compile_progress_catalog_business_request(
    *,
    project_id: str,
    principal_user_id: str,
    request: Mapping[str, Any],
) -> dict[str, Any]:
    expected_revision = int(request["expected_catalog_revision"])
    workstream_creates = [dict(item) for item in request["workstream_creates"]]
    feature_creates = [dict(item) for item in request["feature_creates"]]
    package_creates = [dict(item) for item in request["work_package_creates"]]
    total = sum(
        len(request[name])
        for name in (
            "workstream_creates",
            "workstream_updates",
            "feature_creates",
            "feature_updates",
            "work_package_creates",
            "work_package_updates",
        )
    )
    if total > 100:
        raise ValueError("catalog_transaction_changes_too_many")
    if total == 0 and not request["proposal_acceptances"] and not request[
        "proposal_rejections"
    ]:
        raise ValueError("catalog_transaction_change_required")

    client_refs: set[str] = set()
    id_maps: dict[str, dict[str, str]] = {
        "workstream": {},
        "feature": {},
        "work_package": {},
    }
    for kind, prefix, items in (
        ("workstream", "workstream", workstream_creates),
        ("feature", "feature", feature_creates),
        ("work_package", "wp", package_creates),
    ):
        for raw in items:
            client_ref = str(raw.get("client_ref", ""))
            if re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,191}", client_ref) is None:
                raise ValueError(f"{kind}_client_ref_invalid")
            if client_ref in client_refs:
                raise ValueError("catalog_client_ref_duplicate:" + client_ref)
            client_refs.add(client_ref)
            id_maps[kind][client_ref] = _progress_catalog_object_id(
                prefix,
                project_id=project_id,
                principal_user_id=principal_user_id,
                expected_catalog_revision=expected_revision,
                client_ref=client_ref,
                item=raw,
            )

    def resolve_ref(kind: str, value: Any) -> str:
        ref = str(value)
        return id_maps[kind].get(ref, ref)

    changes: list[dict[str, Any]] = []
    workstream_create_allowed = {
        "client_ref",
        "title",
        "goal_and_boundary",
        "milestone_id",
        "planned_start",
        "planned_end",
        "business_lifecycle",
    }
    for raw in workstream_creates:
        item = _progress_require_business_item(
            raw,
            allowed=workstream_create_allowed,
            required={"client_ref", "title", "goal_and_boundary"},
            label="workstream_create",
        )
        client_ref = str(item["client_ref"])
        fields = {
            "title": str(item["title"]),
            "aliases": [],
            "goal_and_boundary": str(item["goal_and_boundary"]),
            "milestone_id": str(item.get("milestone_id", "")),
            "planned_start": str(item.get("planned_start", "")),
            "planned_end": str(item.get("planned_end", "")),
            "business_lifecycle": str(
                item.get("business_lifecycle", "planned")
            ),
        }
        changes.append(
            {
                "client_ref": client_ref,
                "target": {
                    "target_kind": "workstream",
                    "workstream_id": id_maps["workstream"][client_ref],
                    "feature_id": "",
                    "work_package_id": "",
                },
                "patch": {"change_kind": "upsert", "set_fields": fields},
            }
        )

    feature_create_allowed = {
        "client_ref",
        "title",
        "goal_and_boundary",
        "workstream_ref",
        "primary_owner_user_id",
        "participant_user_ids",
        "coordinator_user_ids",
        "dependency_feature_refs",
        "business_lifecycle",
        "current_stage_id",
        "milestone_id",
        "module_id",
        "area",
        "release",
        "planned_start",
        "planned_end",
        *_PROGRESS_POLICY_INPUT_FIELDS,
    }
    for raw in feature_creates:
        item = _progress_require_business_item(
            raw,
            allowed=feature_create_allowed,
            required={"client_ref", "title", "goal_and_boundary"},
            label="feature_create",
        )
        client_ref = str(item["client_ref"])
        workstream_id = resolve_ref(
            "workstream", item.get("workstream_ref", "")
        )
        fields = {
            "workstream_id": workstream_id,
            "title": str(item["title"]),
            "aliases": [],
            "goal_and_boundary": str(item["goal_and_boundary"]),
            "milestone_id": str(item.get("milestone_id", "")),
            "module_id": str(item.get("module_id", "")),
            "area": str(item.get("area", "")),
            "release": str(item.get("release", "")),
            "planned_start": str(item.get("planned_start", "")),
            "planned_end": str(item.get("planned_end", "")),
            "primary_owner_user_id": str(
                item.get("primary_owner_user_id", "")
            ),
            "participant_user_ids": [
                str(value) for value in item.get("participant_user_ids", [])
            ],
            "coordinator_user_ids": [
                str(value) for value in item.get("coordinator_user_ids", [])
            ],
            "dependency_feature_ids": [
                resolve_ref("feature", value)
                for value in item.get("dependency_feature_refs", [])
            ],
            "business_lifecycle": str(
                item.get("business_lifecycle", "planned")
            ),
            "current_stage_id": str(
                item.get("current_stage_id", "planning")
            ),
            "verification_policy": _progress_feature_policy(item),
        }
        changes.append(
            {
                "client_ref": client_ref,
                "target": {
                    "target_kind": "feature",
                    "workstream_id": workstream_id,
                    "feature_id": id_maps["feature"][client_ref],
                    "work_package_id": "",
                },
                "patch": {"change_kind": "upsert", "set_fields": fields},
            }
        )

    package_create_allowed = {
        "client_ref",
        "parent_feature_ref",
        "title",
        "goal_and_boundary",
        "primary_owner_user_id",
        "contributor_user_ids",
        "reviewer_user_ids",
        "tester_user_ids",
        "acceptance_owner_user_ids",
        "dependency_work_package_refs",
        "required",
        "business_lifecycle",
        "current_stage_id",
        "stage_profile_id",
        "stages",
        "planned_start",
        "planned_end",
        "bound_development_document_refs",
        *_PROGRESS_POLICY_INPUT_FIELDS,
    }
    for raw in package_creates:
        item = _progress_require_business_item(
            raw,
            allowed=package_create_allowed,
            required={
                "client_ref",
                "parent_feature_ref",
                "title",
                "goal_and_boundary",
                "primary_owner_user_id",
            },
            label="work_package_create",
        )
        client_ref = str(item["client_ref"])
        feature_id = resolve_ref("feature", item["parent_feature_ref"])
        stage_profile = str(item.get("stage_profile_id", "standard_delivery"))
        if stage_profile not in {"standard_delivery", "custom"}:
            raise ValueError("work_package_stage_profile_invalid")
        stages = (
            _progress_standard_stages()
            if stage_profile == "standard_delivery"
            else [dict(value) for value in item.get("stages", [])]
        )
        fields: dict[str, Any] = {
            "title": str(item["title"]),
            "aliases": [],
            "goal_and_boundary": str(item["goal_and_boundary"]),
            "planned_start": str(item.get("planned_start", "")),
            "planned_end": str(item.get("planned_end", "")),
            "primary_owner_user_id": str(item["primary_owner_user_id"]),
            "contributor_user_ids": [
                str(value) for value in item.get("contributor_user_ids", [])
            ],
            "reviewer_user_ids": [
                str(value) for value in item.get("reviewer_user_ids", [])
            ],
            "tester_user_ids": [
                str(value) for value in item.get("tester_user_ids", [])
            ],
            "acceptance_owner_user_ids": [
                str(value)
                for value in item.get("acceptance_owner_user_ids", [])
            ],
            "dependency_work_package_ids": [
                resolve_ref("work_package", value)
                for value in item.get("dependency_work_package_refs", [])
            ],
            "required": bool(item.get("required", True)),
            "business_lifecycle": str(
                item.get("business_lifecycle", "planned")
            ),
            "current_stage_id": str(
                item.get("current_stage_id", "planning")
            ),
            "stages": stages,
            "bound_development_document_refs": [
                dict(value)
                for value in item.get("bound_development_document_refs", [])
            ],
        }
        policy = _progress_work_package_policy(item)
        if policy is not None:
            fields["verification_policy"] = policy
        changes.append(
            {
                "client_ref": client_ref,
                "target": {
                    "target_kind": "work_package",
                    "workstream_id": "",
                    "feature_id": feature_id,
                    "work_package_id": id_maps["work_package"][client_ref],
                },
                "patch": {"change_kind": "upsert", "set_fields": fields},
            }
        )

    def compile_updates(
        items: list[Mapping[str, Any]],
        *,
        kind: str,
        allowed_fields: set[str],
    ) -> None:
        for raw in items:
            item = _progress_require_business_item(
                raw,
                allowed={"submission_target_selector", *allowed_fields},
                required={"submission_target_selector"},
                label=f"{kind}_update",
            )
            selector = validate_public_project_work_target_selector(
                item["submission_target_selector"]
            )
            if str(selector["project_id"]) != project_id:
                raise ValueError(f"{kind}_update_project_mismatch")
            fields = {
                key: utf8_safe_json_value(value)
                for key, value in item.items()
                if key != "submission_target_selector"
            }
            if "dependency_feature_refs" in fields:
                fields["dependency_feature_ids"] = [
                    resolve_ref("feature", value)
                    for value in fields.pop("dependency_feature_refs")
                ]
            if "dependency_work_package_refs" in fields:
                fields["dependency_work_package_ids"] = [
                    resolve_ref("work_package", value)
                    for value in fields.pop("dependency_work_package_refs")
                ]
            if kind == "feature" and any(
                key in fields for key in _PROGRESS_POLICY_INPUT_FIELDS
            ):
                fields["verification_policy"] = _progress_feature_policy(fields)
                for key in _PROGRESS_POLICY_INPUT_FIELDS:
                    fields.pop(key, None)
            if kind == "work_package":
                if "stage_profile_id" in fields:
                    stage_profile = str(fields.pop("stage_profile_id"))
                    if stage_profile == "standard_delivery":
                        fields["stages"] = _progress_standard_stages()
                    elif stage_profile != "custom":
                        raise ValueError("work_package_stage_profile_invalid")
                if any(key in fields for key in _PROGRESS_POLICY_INPUT_FIELDS):
                    policy = _progress_work_package_policy(fields)
                    for key in _PROGRESS_POLICY_INPUT_FIELDS:
                        fields.pop(key, None)
                    if policy is None:
                        raise ValueError(
                            "work_package_update_policy_removal_not_supported"
                        )
                    fields["verification_policy"] = policy
            if not fields:
                raise ValueError(f"{kind}_update_empty")
            changes.append(
                {
                    "client_ref": "",
                    "target": {
                        "target_kind": kind,
                        "workstream_id": "",
                        "feature_id": str(selector["feature_id"]),
                        "work_package_id": (
                            str(selector["work_package_id"])
                            if kind == "work_package"
                            else ""
                        ),
                    },
                    "patch": {"change_kind": "patch", "set_fields": fields},
                }
            )

    compile_updates(
        request["feature_updates"],
        kind="feature",
        allowed_fields={
            "title",
            "goal_and_boundary",
            "primary_owner_user_id",
            "participant_user_ids",
            "coordinator_user_ids",
            "dependency_feature_refs",
            "business_lifecycle",
            "current_stage_id",
            "milestone_id",
            "module_id",
            "area",
            "release",
            "planned_start",
            "planned_end",
            *_PROGRESS_POLICY_INPUT_FIELDS,
        },
    )
    compile_updates(
        request["work_package_updates"],
        kind="work_package",
        allowed_fields={
            "title",
            "goal_and_boundary",
            "primary_owner_user_id",
            "contributor_user_ids",
            "reviewer_user_ids",
            "tester_user_ids",
            "acceptance_owner_user_ids",
            "dependency_work_package_refs",
            "required",
            "business_lifecycle",
            "current_stage_id",
            "stage_profile_id",
            "stages",
            "planned_start",
            "planned_end",
            "bound_development_document_refs",
            *_PROGRESS_POLICY_INPUT_FIELDS,
        },
    )
    for raw in request["workstream_updates"]:
        item = _progress_require_business_item(
            raw,
            allowed={
                "workstream_id",
                "title",
                "goal_and_boundary",
                "milestone_id",
                "planned_start",
                "planned_end",
                "business_lifecycle",
            },
            required={"workstream_id"},
            label="workstream_update",
        )
        fields = {
            key: value for key, value in item.items() if key != "workstream_id"
        }
        if not fields:
            raise ValueError("workstream_update_empty")
        changes.append(
            {
                "client_ref": "",
                "target": {
                    "target_kind": "workstream",
                    "workstream_id": str(item["workstream_id"]),
                    "feature_id": "",
                    "work_package_id": "",
                },
                "patch": {"change_kind": "patch", "set_fields": fields},
            }
        )
    return {"changes": changes, "id_maps": id_maps}


def _progress_contribution_is_verification_only(
    facts: Mapping[str, Any],
) -> bool:
    return bool(facts.get("verification_claims")) and not (
        str(facts.get("observed_stage", "")).strip()
        or str(facts.get("understanding_delta", "")).strip()
        or str(facts.get("approach_delta", "")).strip()
        or str(facts.get("execution_plan_delta", "")).strip()
        or str(facts.get("progress_delta", "")).strip()
        or facts.get("blockers")
        or facts.get("next_actions")
        or bool(facts.get("completion_claim"))
    )


def _progress_evidence_refs(values: list[str]) -> list[dict[str, Any]]:
    observed_at = now_iso()
    return [
        {
            "evidence_ref": value,
            "evidence_kind": "opaque_reference",
            "digest": sha256_text(value),
            "observed_at": observed_at,
            "coverage": [],
        }
        for value in dict.fromkeys(values)
        if value.strip()
    ]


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
