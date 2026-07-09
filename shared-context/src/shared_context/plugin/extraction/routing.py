from __future__ import annotations

from ...contracts.utils import stable_id
from .models import ContextSignal, ExtractionContext, ExtractionPlan


class WorkspaceRouteRuleSet:
    def plan(self, signal: ContextSignal, context: ExtractionContext) -> list[ExtractionPlan]:
        if signal.signal_type == "workspace_context_found":
            return self._workspace_context_plans(signal, context)
        if signal.signal_type == "workspace_identity_hint_found":
            return [
                make_plan(
                    "workspace_identity_to_match_hint",
                    "WriteWorkspaceMatchHintAbility",
                    signal,
                    "write_workspace_match_hint",
                    signal.confidence,
                    {"workspace_id": context.workspace.workspace_id},
                )
            ]
        if signal.signal_type == "workspace_material_risk_found":
            return [
                make_plan(
                    "risk_to_negative_cache",
                    "WriteNegativeCacheAbility",
                    signal,
                    "write_negative_cache",
                    signal.confidence,
                    {"reason": signal.evidence.get("risk_reason", "risk_found")},
                )
            ]
        return []

    def _workspace_context_plans(self, signal: ContextSignal, _context: ExtractionContext) -> list[ExtractionPlan]:
        route = signal.metadata.get("route_hint", "user_view")
        plans = [
            make_plan(
                "workspace_context_to_local_manifest",
                "UpsertLocalResourceManifestAbility",
                signal,
                "upsert_local_resource_manifest",
                signal.confidence,
                {},
            ),
            make_plan(
                "workspace_context_to_user_view_hint",
                "WriteRouteHintAbility",
                signal,
                "write_user_view_route_hint",
                signal.confidence,
                {"route_hint": "user_view"},
            ),
        ]
        if route == "project_view":
            plans.append(
                make_plan(
                    "workspace_context_to_project_view_hint",
                    "WriteRouteHintAbility",
                    signal,
                    "write_project_view_route_hint",
                    signal.confidence,
                    {"route_hint": "project_view"},
                )
            )
        if route == "capability_view":
            plans.append(
                make_plan(
                    "workspace_context_to_capability_view_hint",
                    "WriteRouteHintAbility",
                    signal,
                    "write_capability_view_route_hint",
                    signal.confidence,
                    {"route_hint": "capability_view"},
                )
            )
        return plans


def make_plan(
    rule_key: str,
    ability_key: str,
    signal: ContextSignal,
    action: str,
    confidence: float,
    payload: dict,
) -> ExtractionPlan:
    return ExtractionPlan(
        plan_key=stable_id("plan", f"{rule_key}:{signal.signal_key}:{action}:{payload}"),
        rule_key=rule_key,
        ability_key=ability_key,
        signal_key=signal.signal_key,
        action=action,
        confidence=confidence,
        payload=payload,
    )
