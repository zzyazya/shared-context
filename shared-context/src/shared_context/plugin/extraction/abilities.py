from __future__ import annotations

from pathlib import Path

from ...contracts.utils import stable_id, text_summary, to_plain
from ..source_reader import LocalSourceReader
from .models import ContextEffect, ContextSignal, ExtractionContext, ExtractionPlan


class WorkspaceAbilityRegistry:
    def __init__(self):
        self._abilities = {
            "UpsertLocalResourceManifestAbility": UpsertLocalResourceManifestAbility(),
            "WriteRouteHintAbility": WriteRouteHintAbility(),
            "WriteWorkspaceMatchHintAbility": WriteWorkspaceMatchHintAbility(),
            "WriteNegativeCacheAbility": WriteNegativeCacheAbility(),
        }

    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        ability = self._abilities.get(plan.ability_key)
        if ability is None:
            return []
        return ability.run(plan, signal, context)


class UpsertLocalResourceManifestAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        if signal.source_ref is None:
            return []
        path = Path(signal.source_ref.uri)
        manifest = LocalSourceReader(context.policies).manifest_for_file(
            path,
            Path(context.workspace.root_path),
            context.identity,
            context.workspace,
            space="workspace",
        )
        manifest.source.metadata.update(
            {
                "extraction_event": context.event.action,
                "detector_key": signal.detector_key,
                "material_type": signal.evidence.get("material_type", ""),
                "route_rule": plan.rule_key,
                "route_hint": signal.metadata.get("route_hint", ""),
            }
        )
        return [
            ContextEffect(
                "UpsertLocalResourceManifest",
                plan.plan_key,
                signal.signal_key,
                {"resource": manifest},
            ),
            ContextEffect(
                "AllowOwnerReadThrough",
                plan.plan_key,
                signal.signal_key,
                {"resource_id": manifest.resource_id},
            ),
            runtime_effect("UpdateDetectorRuntime", plan, signal, signal.detector_key),
            runtime_effect("UpdateAbilityRuntime", plan, signal, plan.ability_key),
            ContextEffect(
                "AppendEventLog",
                plan.plan_key,
                signal.signal_key,
                {
                    "event_type": context.event.action,
                    "route_scope": "workspace_enabled_route1",
                    "detector_key": signal.detector_key,
                    "route_rule": plan.rule_key,
                    "ability_key": plan.ability_key,
                    "resource_id": manifest.resource_id,
                    "content_hash": signal.evidence.get("content_hash", ""),
                    "source_display": signal.evidence.get("source_display", ""),
                },
            ),
            source_fingerprint_effect(plan, signal, context, resource_id=manifest.resource_id, last_operation="upsert_local_resource_manifest"),
        ]


class WriteRouteHintAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        if signal.source_ref is None:
            return []
        route_hint = str(plan.payload.get("route_hint") or "user_view")
        material = next((item for item in context.materials.materials if item.material_id == signal.material_id), None)
        summary = text_summary(material.text, limit=240) if material else ""
        hint = {
            "hint_id": stable_id("route_hint", f"{context.event.action}:{route_hint}:{signal.signal_key}"),
            "status": "classified",
            "event_type": context.event.action,
            "route_scope": "workspace_enabled_route1",
            "route_hint": route_hint,
            "actor_user_id": context.identity.user_id,
            "workspace_id": context.workspace.workspace_id,
            "source_ref": {
                "source_type": signal.source_ref.source_type,
                "source_display": signal.source_ref.source_display,
                "content_hash": signal.evidence.get("content_hash", ""),
            },
            "summary": summary,
            "tags": [str(signal.evidence.get("material_type", "")), route_hint],
            "evidence": to_plain(signal.evidence),
            "steward_hint": "local_route1_route_hint; central_steward_reclassifies_after_publish",
            "does_not_include_raw_text": True,
        }
        return [
            ContextEffect(
                "AppendRouteHint",
                plan.plan_key,
                signal.signal_key,
                {"hint": hint},
            ),
            runtime_effect("UpdatePolicyRuntime", plan, signal, plan.rule_key),
            runtime_effect("UpdateAbilityRuntime", plan, signal, plan.ability_key),
        ]


class WriteWorkspaceMatchHintAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        hint = {
            "workspace_id": context.workspace.workspace_id,
            "workspace_root": context.workspace.root_path,
            "display_name": context.workspace.display_name,
            "vcs_root": context.workspace.vcs_root,
            "confidence": signal.confidence,
            "evidence": to_plain(signal.evidence),
            "does_not_include_raw_text": True,
        }
        effects = [
            ContextEffect("WriteWorkspaceMatchHint", plan.plan_key, signal.signal_key, {"hint": hint}),
            runtime_effect("UpdateDetectorRuntime", plan, signal, signal.detector_key),
            runtime_effect("UpdateAbilityRuntime", plan, signal, plan.ability_key),
        ]
        if signal.source_ref is not None:
            effects.append(source_fingerprint_effect(plan, signal, context, last_operation="write_workspace_match_hint"))
        return effects


class WriteNegativeCacheAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, _context: ExtractionContext) -> list[ContextEffect]:
        return [
            ContextEffect(
                "WriteNegativeCache",
                plan.plan_key,
                signal.signal_key,
                {
                    "cache_key": stable_id("neg", f"{signal.signal_key}:{signal.evidence.get('content_hash', '')}"),
                    "reason": plan.payload.get("reason", "risk_found"),
                    "evidence": {
                        "content_hash": signal.evidence.get("content_hash", ""),
                        "source_display": signal.evidence.get("source_display", ""),
                        "material_type": signal.evidence.get("material_type", ""),
                        "access_status": signal.evidence.get("access_status", ""),
                    },
                    "does_not_include_raw_text": True,
                },
            ),
            source_fingerprint_effect(plan, signal, _context, last_operation="write_negative_cache"),
            runtime_effect("UpdateAbilityRuntime", plan, signal, plan.ability_key),
        ]


def runtime_effect(effect_type: str, plan: ExtractionPlan, signal: ContextSignal, runtime_key: str) -> ContextEffect:
    return ContextEffect(
        effect_type,
        plan.plan_key,
        signal.signal_key,
        {
            "runtime_key": runtime_key,
            "last_signal_key": signal.signal_key,
            "last_plan_key": plan.plan_key,
            "last_hash": signal.evidence.get("content_hash", ""),
        },
    )


def source_fingerprint_effect(
    plan: ExtractionPlan,
    signal: ContextSignal,
    context: ExtractionContext,
    resource_id: str = "",
    last_operation: str = "",
) -> ContextEffect:
    source_ref = signal.source_ref
    source_display = source_ref.source_display if source_ref else str(signal.evidence.get("source_display", ""))
    source_uri = source_ref.uri if source_ref else source_display
    stat_payload = source_stat_payload(source_uri)
    return ContextEffect(
        "UpsertSourceFingerprintCache",
        plan.plan_key,
        signal.signal_key,
        {
            "source_key": stable_id("src", f"{context.workspace.workspace_id}:{source_uri}"),
            "resource_id": resource_id,
            "workspace_id": context.workspace.workspace_id,
            "owner_user_id": context.identity.user_id,
            "source_type": source_ref.source_type if source_ref else "",
            "source_display": source_display,
            "content_hash": signal.evidence.get("content_hash") or signal.evidence.get("readme_hash", ""),
            "access_status": signal.evidence.get("access_status", "readable_now"),
            "last_operation": last_operation or plan.action,
            "source_boundary": "workspace_enabled_route1",
            **stat_payload,
        },
    )


def source_stat_payload(source_uri: str) -> dict:
    try:
        stat = Path(source_uri).stat()
    except OSError:
        return {"mtime_ns": 0, "size_bytes": 0}
    return {"mtime_ns": stat.st_mtime_ns, "size_bytes": stat.st_size}
