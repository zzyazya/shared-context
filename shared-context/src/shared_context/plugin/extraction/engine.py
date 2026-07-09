from __future__ import annotations

from typing import Any

from ...contracts.models import ContextEvent, Identity, LocalPolicies, WorkspaceRecord
from ...contracts.utils import to_plain
from ..state import LocalState
from .abilities import WorkspaceAbilityRegistry
from .detectors import WorkspaceEventRouter
from .effects import EffectApplier
from .materials import WorkspaceMaterialBuilder
from .models import ContextSignal, ExtractionContext, ExtractionPlan
from .routing import WorkspaceRouteRuleSet
from .sources import WorkspaceSourceCollector


class WorkspaceEnableExtractionEngine:
    event_type = "workspace_enabled"
    route_scope = "workspace_enabled_route1"

    def __init__(self, state: LocalState):
        self.state = state

    def run(self, identity: Identity, workspace: WorkspaceRecord, policies: LocalPolicies) -> dict[str, Any]:
        event = ContextEvent(
            actor_user_id=identity.user_id,
            action=self.event_type,
            source="local_sidecar",
            workspace_path=workspace.root_path,
            payload={"route_scope": self.route_scope},
        )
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
        detectors = WorkspaceEventRouter().detectors_for(event.action)
        signals: list[ContextSignal] = []
        for detector in detectors:
            signals.extend(detector.detect(context))
        rule_set = WorkspaceRouteRuleSet()
        plans: list[ExtractionPlan] = []
        for signal in signals:
            plans.extend(rule_set.plan(signal, context))
        ability_registry = WorkspaceAbilityRegistry()
        signal_by_key = {signal.signal_key: signal for signal in signals}
        effects = []
        for plan in plans:
            signal = signal_by_key.get(plan.signal_key)
            if signal is None:
                continue
            effects.extend(ability_registry.run(plan, signal, context))
        applied = EffectApplier(self.state).apply(effects)
        return {
            "status": "ok",
            "event_type": event.action,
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
                "enabled": False,
                "reason": "route1_uses_deterministic_rules_first",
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
