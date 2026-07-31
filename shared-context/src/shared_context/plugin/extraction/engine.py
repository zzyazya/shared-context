from __future__ import annotations

import time
from typing import Any, Callable

from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernanceAuthorizationError,
    GovernanceConflictError,
    GovernedScopeDirectory,
)
from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.policy import PolicyError, PolicyGate
from ...contracts.utils import to_plain
from ..state import LocalState
from ..plugin_llm import plugin_llm_doctor
from ..lease_heartbeat import LeaseLostError, lease_heartbeat
from ..background_execution import WorkspaceBackgroundAdmission
from ..artifact_registry import (
    LocalArtifactRegistry,
    is_local_workspace_artifact_view,
)
from ..route_opportunity import (
    DurableRouteOpportunityGate,
    route_opportunity_coalesce_seconds,
    route_opportunity_lease_seconds,
)
from .abilities import ProjectContextAbilityRegistry
from .detectors import ProjectContextEventRouter
from .effects import EffectApplier
from .materials import WorkspaceMaterialBuilder
from .models import ContextSignal, ExtractionContext, ExtractionPlan
from .routing import ProjectContextRouteRuleSet
from .sources import WorkspaceSourceCollector


class ProjectContextAssetExtractionEngine:
    route_scope = "project_context_assets"
    direct_events = {"workspace_enabled", "index_workspace"}
    opportunity_events = {
        "workspace_opened",
        "explicit_refresh",
        "service_reconcile",
        "agent_window_long_silence_observed",
    }
    subscriptions = frozenset(direct_events | opportunity_events)

    def __init__(
        self,
        state: LocalState,
        *,
        scope_directory: GovernedScopeDirectory,
    ):
        self.state = state
        self.scope_directory = scope_directory
        self.opportunity_gate = DurableRouteOpportunityGate(self.state.paths.root)
        self._background_admission = WorkspaceBackgroundAdmission(self.state)

    def accepts(self, event: ContextEvent) -> bool:
        return event.action in self.subscriptions and bool(self.route_action_for(event))

    def route_action_for(self, event: ContextEvent) -> str:
        if event.action in self.direct_events:
            return event.action
        if event.action in self.opportunity_events:
            return "refresh_project_context_assets"
        return ""

    def run_event(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        outer_guard = execution_guard or (lambda: None)
        policy_baseline = to_plain(policies)

        def assert_runtime_authority() -> None:
            outer_guard()
            latest_workspace = self.state.find_workspace(
                workspace_id=workspace.workspace_id
            )
            if latest_workspace is None or not latest_workspace.enabled:
                raise LeaseLostError("workspace_disabled_during_route")
            if to_plain(self.state.get_policies()) != policy_baseline:
                raise LeaseLostError("route_policy_changed_during_route")

        assert_runtime_authority()
        route_action = self.route_action_for(event)
        if not route_action:
            return {
                "status": "skipped",
                "route_scope": self.route_scope,
                "reason": "event_not_accepted",
                "source_event": event.action,
            }
        execution_forced = bool(
            event.action in self.direct_events
            or event.action == "explicit_refresh"
            or event.payload.get("forced") is True
        )
        forced = bool(
            execution_forced
            or (
                event.action == "service_reconcile"
                and self._durable_recovery_required(identity, workspace)
            )
        )
        execution_mode = _route_opportunity_execution_mode(
            event.action,
            execution_forced,
        )
        route_payload = {
            **event.payload,
            "route_scope": self.route_scope,
            "execution_mode": execution_mode,
            "source_event": {
                "action": event.action,
                "source": event.source,
                "activation": event.activation,
            },
        }
        route_context_event = ContextEvent(
            actor_user_id=event.actor_user_id or identity.user_id,
            action=route_action,
            source=event.source,
            workspace_path=event.workspace_path or workspace.root_path,
            activation=event.activation,
            scope=event.scope,
            payload=route_payload,
        )
        try:
            PolicyGate(policies).require(route_context_event, identity=identity, workspace=workspace)
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "route_scope": self.route_scope,
                "source_event": event.action,
                "route_action": route_action,
                "reason": str(exc),
            }
        source_event = event.action
        lease_seconds = route_opportunity_lease_seconds()
        claim = self.opportunity_gate.claim(
            route_scope=self.route_scope,
            workspace_id=workspace.workspace_id,
            refresh_action="refresh_project_context_assets",
            source_event=source_event,
            forced=forced,
            coalesce_seconds=route_opportunity_coalesce_seconds(),
            lease_seconds=lease_seconds,
        )
        if claim.get("status") != "claimed":
            return {
                "status": "skipped",
                "route_scope": self.route_scope,
                "source_event": event.action,
                "route_action": route_action,
                "reason": str(claim.get("status") or "route_opportunity_not_claimed"),
                "opportunity_gate": claim,
            }
        effective_source_event = str(
            claim.get("effective_source_event") or source_event
        )
        effective_forced = bool(claim.get("effective_forced", forced))
        passes = 0
        gate_history: list[dict[str, Any]] = [dict(claim)]
        current_route_event = route_context_event
        if (
            bool(claim.get("recovered_pending"))
            or bool(claim.get("recovered_expired"))
            or effective_source_event != source_event
            or effective_forced != forced
        ):
            current_route_event = _coalesced_route_context_event(
                route_context_event,
                effective_source_event,
                effective_forced,
                execution_mode,
            )
        source_event = effective_source_event
        forced = effective_forced
        all_artifact_command_ids: set[str] = set()
        while True:
            pass_route_event = current_route_event
            pass_execution_mode = execution_mode
            lease_token = str(claim["lease_token"])
            renew_lease = lambda: self.opportunity_gate.renew(
                route_scope=self.route_scope,
                workspace_id=workspace.workspace_id,
                refresh_action="refresh_project_context_assets",
                lease_token=lease_token,
                lease_seconds=lease_seconds,
            )
            try:
                with lease_heartbeat(
                    renew_lease,
                    interval_seconds=min(60.0, max(5.0, lease_seconds / 3)),
                ) as lease_guard:
                    last_synchronous_fence = {"at": 0.0}

                    def execution_fence(force: bool = False) -> None:
                        lease_guard.assert_owned()
                        monotonic_now = time.monotonic()
                        if (
                            not force
                            and monotonic_now - last_synchronous_fence["at"] < 0.25
                        ):
                            return
                        assert_runtime_authority()
                        if not renew_lease():
                            lease_guard.mark_lost()
                            raise LeaseLostError("route_opportunity_lease_lost")
                        self._assert_background_execution_fence(
                            pass_route_event,
                            workspace,
                            execution_mode=pass_execution_mode,
                        )
                        last_synchronous_fence["at"] = monotonic_now

                    result = self._run_route_action(
                        pass_route_event,
                        identity,
                        workspace,
                        policies,
                        lease_check=lambda: execution_fence(False),
                        commit_check=lambda: execution_fence(True),
                    )
                    all_artifact_command_ids.update(
                        str(item)
                        for item in result.get("artifact_command_ids", [])
                        if str(item)
                    )
            except Exception as exc:
                self.opportunity_gate.complete(
                    route_scope=self.route_scope,
                    workspace_id=workspace.workspace_id,
                    refresh_action="refresh_project_context_assets",
                    lease_token=lease_token,
                    success=False,
                    error=f"{type(exc).__name__}:{exc}",
                    retryable_failure=not isinstance(exc, LeaseLostError),
                )
                raise
            passes += 1
            completion = self.opportunity_gate.complete(
                route_scope=self.route_scope,
                workspace_id=workspace.workspace_id,
                refresh_action="refresh_project_context_assets",
                lease_token=lease_token,
                success=result.get("status") == "ok",
                error=str(result.get("reason", "")),
            )
            gate_history.append(dict(completion))
            if not completion.get("rerun_required"):
                break
            source_event = str(
                completion.get("rerun_source_event") or source_event
            )
            rerun_forced = bool(completion.get("rerun_forced"))
            claim = self.opportunity_gate.claim(
                route_scope=self.route_scope,
                workspace_id=workspace.workspace_id,
                refresh_action="refresh_project_context_assets",
                source_event=source_event,
                forced=rerun_forced,
                coalesce_seconds=route_opportunity_coalesce_seconds(),
                lease_seconds=lease_seconds,
            )
            gate_history.append(dict(claim))
            if claim.get("status") != "claimed":
                break
            source_event = str(
                claim.get("effective_source_event") or source_event
            )
            rerun_forced = bool(
                claim.get("effective_forced", rerun_forced)
            )
            execution_mode = _route_opportunity_execution_mode(
                source_event,
                rerun_forced,
            )
            current_route_event = _coalesced_route_context_event(
                route_context_event,
                source_event,
                rerun_forced,
                execution_mode,
            )
        result["artifact_command_ids"] = sorted(
            all_artifact_command_ids
        )
        result["opportunity_gate"] = {
            "passes": passes,
            "history": gate_history,
            "coalesces_by_route_workspace_action": True,
        }
        result["runtime_summary"] = {
            "resources_changed": result.get("indexed_resources", 0),
            "signals_detected": result.get("signals_detected", 0),
            "artifact_commands_queued": len(result.get("artifact_command_ids", [])),
        }
        return result

    def _durable_recovery_required(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> bool:
        """Route-owned recovery; workspace setup never inspects this state."""

        runtime = self.state.store.read_json(
            self.state.paths.runtime / "route1_source_cursors.json",
            {"workspaces": {}},
        )
        source_cursor = dict(
            runtime.get("workspaces", {}).get(workspace.workspace_id, {})
        )
        if not (
            int(source_cursor.get("generation", 0) or 0) >= 1
            and source_cursor.get("inventory_digest")
        ):
            return True
        try:
            self.scope_directory.resolve_workspace_project_scope(
                AuthenticatedPrincipal.from_identity(identity),
                workspace.workspace_id,
            )
        except (GovernanceAuthorizationError, GovernanceConflictError):
            return False
        registry = LocalArtifactRegistry(self.state.paths.root)
        cursor = ""
        while True:
            page = registry.list_records(cursor=cursor, limit=500)
            for item in page["items"]:
                claim = dict(
                    item.get("route_claims", {}).get(self.route_scope, {})
                )
                metadata = dict(claim.get("metadata", {}))
                if metadata.get("workspace_id") != workspace.workspace_id:
                    continue
                for view in dict(item.get("route_views", {})).values():
                    if is_local_workspace_artifact_view(
                        str(view.get("scope_ref", "")),
                        dict(view.get("projection", {})),
                    ):
                        return True
            if not page.get("has_more"):
                return False
            cursor = str(page.get("next_cursor", ""))

    def _run_route_action(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        lease_check: Callable[[], None] | None = None,
        commit_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        check = lease_check or (lambda: None)
        commit_fence = commit_check or check
        check()
        source_collector = WorkspaceSourceCollector(self.state, policies)
        refs = source_collector.collect(
            workspace,
            identity,
            cancel_check=check,
        )
        check()
        source_event = str(
            dict(event.payload.get("source_event", {})).get("action")
            or event.action
        )
        bundle = WorkspaceMaterialBuilder(policies, self.state).build(
            event.action,
            refs,
            workspace,
            identity,
            source_event=source_event,
            lease_check=check,
        )
        check()
        project_scope = None
        try:
            project_scope = self.scope_directory.resolve_workspace_project_scope(
                AuthenticatedPrincipal.from_identity(identity),
                workspace.workspace_id,
            )
        except (GovernanceAuthorizationError, GovernanceConflictError):
            # Discovery remains local until the central Project fact has been
            # projected and synchronized.  Route 1 never mints a replacement.
            project_scope = None
        context = ExtractionContext(
            event=event,
            identity=identity,
            workspace=workspace,
            policies=policies,
            materials=bundle,
            governed_project_scope=project_scope,
            known_resource_ids=[item.resource_id for item in self.state.list_resources()],
            runtime_state=self._runtime_state(),
        )
        detectors = ProjectContextEventRouter().detectors_for(event.action)
        signals: list[ContextSignal] = []
        for detector in detectors:
            check()
            signals.extend(detector.detect(context))
        rule_set = ProjectContextRouteRuleSet()
        plans: list[ExtractionPlan] = []
        for signal in signals:
            check()
            plans.extend(rule_set.plan(signal, context))
        ability_registry = ProjectContextAbilityRegistry()
        signal_by_key = {signal.signal_key: signal for signal in signals}
        effects = []
        for plan in plans:
            check()
            signal = signal_by_key.get(plan.signal_key)
            if signal is None:
                continue
            effects.extend(ability_registry.run(plan, signal, context))
        commit_fence()
        effect_applier = EffectApplier(self.state)
        applied = effect_applier.apply(effects, lease_check=check)
        commit_fence()
        if bool(source_collector.coverage.get("inventory_complete")):
            inventory_reconciliation = (
                effect_applier.reconcile_missing_project_context_assets(
                    workspace,
                    identity,
                    source_collector.inventory_source_displays,
                    lease_check=check,
                )
            )
        else:
            inventory_reconciliation = {
                "missing_count": 0,
                "local_artifact_ids": [],
                "artifact_command_ids": [],
                "inventory_complete": False,
                "reason": "source_inventory_incomplete",
                "inventory_error_codes": list(
                    source_collector.coverage.get(
                        "inventory_error_codes",
                        [],
                    )
                ),
            }
        applied.artifact_command_ids = sorted(
            set(applied.artifact_command_ids)
            | set(inventory_reconciliation["artifact_command_ids"])
        )
        commit_fence()
        source_scan = source_collector.commit()
        plugin_llm = plugin_llm_doctor(check_connection=False)
        return {
            "status": "ok",
            "route_action": event.action,
            "source_event": event.payload.get("source_event", {"action": event.action, "source": event.source}),
            "route_scope": self.route_scope,
            "pipeline": [
                "ContextEvent",
                "SourceCollector",
                "MaterialBundle",
                "ExtractionContext",
                "SignalDetector",
                "ExtractionRouteRule",
                "ExtractionAbility",
                "ContextEffect",
                "EffectApplier",
            ],
            "detectors": [detector.key for detector in detectors],
            "route_rules": sorted({plan.rule_key for plan in plans}),
            "abilities": sorted({plan.ability_key for plan in plans}),
            "sources_collected": len(refs),
            "source_scan": source_scan,
            "inventory_reconciliation": inventory_reconciliation,
            "materials_built": len(bundle.materials),
            "extraction_cache_hits": bundle.extraction_cache_hits,
            "extraction_llm_attempts": bundle.extraction_llm_attempts,
            "extraction_provider_circuit_skips": bundle.extraction_provider_circuit_skips,
            "extraction_budget_deferrals": bundle.extraction_budget_deferrals,
            "signals_detected": len(signals),
            "plans_created": len(plans),
            "effects_created": len(effects),
            "effects_applied": to_plain(applied),
            "indexed_resources": len(applied.local_artifact_ids),
            "local_artifact_ids": applied.local_artifact_ids,
            "artifact_command_ids": applied.artifact_command_ids,
            "project_scope_required": bool(
                applied.project_scope_required_count
            ),
            "publication_status": (
                "project_scope_required"
                if applied.project_scope_required_count
                else "ready"
            ),
            "route_hints": applied.route_hint_count,
            "negative_cache_entries": applied.negative_cache_count,
            "runtime_updates": applied.runtime_updates,
            "does_not_cache_raw_text": True,
            "plugin_llm": {
                "role": "client_side_extraction_llm",
                "enabled": plugin_llm.get("status") == "ready",
                "status": plugin_llm.get("status", ""),
                "mode": plugin_llm.get("enabled", "auto"),
                "reason": "used_for_local_manifest_enrichment_when_needed; deterministic_fallback_on_failure",
                "does_not_decide_permissions": True,
                "does_not_decide_publish": True,
            },
            "central_steward_llm": {
                "role": "server_side_registry_steward",
                "executed_in_this_engine": False,
            },
        }

    def _assert_background_execution_fence(
        self,
        event: ContextEvent,
        workspace: WorkspaceRecord,
        *,
        execution_mode: str,
    ) -> None:
        if execution_mode == "live_explicit":
            return
        self._background_admission.assert_allowed(
            workspace.workspace_id,
            allow_recent_agent=(
                str(event.payload.get("agent_name", ""))
                if execution_mode == "workspace_opened"
                else ""
            ),
            allow_recent_through_observed_order=(
                int(event.payload.get("observed_order", 0) or 0)
                if execution_mode == "workspace_opened"
                else 0
            ),
        )

    def _runtime_state(self) -> dict[str, Any]:
        return {
            "detectors": self.state.store.read_json(self.state.paths.runtime_detectors, {}),
            "policies": self.state.store.read_json(self.state.paths.runtime_policies, {}),
            "abilities": self.state.store.read_json(self.state.paths.runtime_abilities, {}),
        }


def _coalesced_route_context_event(
    base_event: ContextEvent,
    source_event: str,
    forced: bool,
    execution_mode: str,
) -> ContextEvent:
    payload = dict(base_event.payload)
    source = dict(payload.get("source_event", {}))
    activation = "explicit_context" if forced else "observed_context"
    source.update(
        {
            "action": source_event,
            "source": "coalesced_route_opportunity",
            "activation": activation,
        }
    )
    payload["source_event"] = source
    payload["forced"] = bool(forced)
    payload["execution_mode"] = execution_mode
    return ContextEvent(
        actor_user_id=base_event.actor_user_id,
        action=base_event.action,
        source="coalesced_route_opportunity",
        workspace_path=base_event.workspace_path,
        activation=activation,
        scope=base_event.scope,
        payload=payload,
    )


def _route_opportunity_execution_mode(
    source_event: str,
    forced: bool,
) -> str:
    if forced or source_event in {
        "explicit_refresh",
        "workspace_enabled",
        "index_workspace",
    }:
        return "live_explicit"
    if source_event == "workspace_opened":
        return "workspace_opened"
    return "background"
