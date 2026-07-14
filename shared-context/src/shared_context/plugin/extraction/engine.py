from __future__ import annotations

from typing import Any, Callable

from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.policy import PolicyError, PolicyGate
from ...contracts.utils import to_plain
from ..state import LocalState
from ..plugin_llm import plugin_llm_doctor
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
        "explicit_refresh",
        "service_reconcile",
        "agent_window_long_silence_observed",
        "agent_user_input_observed",
        "agent_document_candidate_changed",
        "workspace_opened",
    }
    subscriptions = frozenset(direct_events | opportunity_events)

    def __init__(
        self,
        state: LocalState,
        publish_manifest_ids: Callable[[list[str], Identity], dict[str, Any]] | None = None,
    ):
        self.state = state
        self.publish_manifest_ids = publish_manifest_ids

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
    ) -> dict[str, Any]:
        route_action = self.route_action_for(event)
        if not route_action:
            return {
                "status": "skipped",
                "route_scope": self.route_scope,
                "reason": "event_not_accepted",
                "source_event": event.action,
            }
        if event.action == "workspace_enabled" and event.payload.get("initial_route_processing_requested") is False:
            return {
                "status": "skipped",
                "route_scope": self.route_scope,
                "source_event": event.action,
                "route_action": route_action,
                "reason": "initial_route_processing_not_requested",
                "runtime_summary": {"reason": "initial_route_processing_not_requested"},
            }
        route_payload = {
            **event.payload,
            "route_scope": self.route_scope,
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
        result = self._run_route_action(route_context_event, identity, workspace, policies)
        central_publish_ids = result.get("effects_applied", {}).get("central_publish_resource_ids", [])
        if self.publish_manifest_ids is not None:
            result["central_publish"] = self.publish_manifest_ids(central_publish_ids, identity)
        result["runtime_summary"] = {
            "resources_changed": result.get("indexed_resources", 0),
            "signals_detected": result.get("signals_detected", 0),
            "publish_status": result.get("central_publish", {}).get("status", "not_configured"),
        }
        return result

    def _run_route_action(
        self,
        event: ContextEvent,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        refs = WorkspaceSourceCollector(policies).collect(workspace, identity)
        bundle = WorkspaceMaterialBuilder(policies).build(event.action, refs, workspace)
        context = ExtractionContext(
            event=event,
            identity=identity,
            workspace=workspace,
            policies=policies,
            materials=bundle,
            known_resource_ids=[item.resource_id for item in self.state.list_resources()],
            runtime_state=self._runtime_state(),
        )
        detectors = ProjectContextEventRouter().detectors_for(event.action)
        signals: list[ContextSignal] = []
        for detector in detectors:
            signals.extend(detector.detect(context))
        rule_set = ProjectContextRouteRuleSet()
        plans: list[ExtractionPlan] = []
        for signal in signals:
            plans.extend(rule_set.plan(signal, context))
        ability_registry = ProjectContextAbilityRegistry()
        signal_by_key = {signal.signal_key: signal for signal in signals}
        effects = []
        for plan in plans:
            signal = signal_by_key.get(plan.signal_key)
            if signal is None:
                continue
            effects.extend(ability_registry.run(plan, signal, context))
        applied = EffectApplier(self.state).apply(effects)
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
            "materials_built": len(bundle.materials),
            "signals_detected": len(signals),
            "plans_created": len(plans),
            "effects_created": len(effects),
            "effects_applied": to_plain(applied),
            "indexed_resources": len(applied.resource_ids),
            "resource_ids": applied.resource_ids,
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

    def _runtime_state(self) -> dict[str, Any]:
        return {
            "detectors": self.state.store.read_json(self.state.paths.runtime_detectors, {}),
            "policies": self.state.store.read_json(self.state.paths.runtime_policies, {}),
            "abilities": self.state.store.read_json(self.state.paths.runtime_abilities, {}),
        }
