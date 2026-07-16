from __future__ import annotations

from ...contracts.utils import stable_id
from .models import ContextSignal, ExtractionContext, ExtractionPlan


class ProjectContextRouteRuleSet:
    def plan(self, signal: ContextSignal, context: ExtractionContext) -> list[ExtractionPlan]:
        if signal.signal_type == "project_context_asset_found":
            return self._project_context_asset_plans(signal, context)
        if signal.signal_type == "project_context_uncertain":
            return [
                make_plan(
                    "uncertain_context_to_review_queue",
                    "WriteProjectContextReviewHintAbility",
                    signal,
                    "write_review_hint",
                    signal.confidence,
                    {"status": "pending_review"},
                )
            ]
        if signal.signal_type == "project_identity_hint_found":
            return [
                make_plan(
                    "project_identity_to_match_hint",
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

    def _project_context_asset_plans(self, signal: ContextSignal, context: ExtractionContext) -> list[ExtractionPlan]:
        route = signal.metadata.get("route_hint", "user_view")
        plans = [
            make_plan(
                "project_context_asset_to_local_manifest",
                "UpsertLocalResourceManifestAbility",
                signal,
                "upsert_local_resource_manifest",
                signal.confidence,
                {},
            ),
        ]
        plans.append(
            make_plan(
                "project_context_to_user_view_hint",
                "WriteRouteHintAbility",
                signal,
                "write_user_view_route_hint",
                signal.confidence,
                {"route_hint": "user_view"},
            )
        )
        if should_publish_to_central(signal, context):
            plans.append(
                make_plan(
                    "project_context_asset_to_artifact_command",
                    "SubmitProjectContextArtifactCommandAbility",
                    signal,
                    "enqueue_artifact_registry_command",
                    signal.confidence,
                    {},
                )
            )
        if route == "project_view":
            plans.append(
                make_plan(
                    "project_context_to_project_view_hint",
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
                    "project_context_to_capability_hint",
                    "WriteRouteHintAbility",
                    signal,
                    "write_capability_view_route_hint",
                    signal.confidence,
                    {"route_hint": "capability_view"},
                )
            )
        return plans


def should_publish_to_central(signal: ContextSignal, context: ExtractionContext) -> bool:
    policies = context.policies
    if not (policies.upload_enabled and policies.share_enabled and policies.team_broker_enabled and policies.owner_read_through_enabled):
        return False
    if signal.confidence < 0.75:
        return False
    if context.governed_project_scope is None:
        return False
    role = str(signal.evidence.get("project_context_role", ""))
    if role in {"", "uncertain_project_context", "project_identity_hint"}:
        return False
    return True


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
