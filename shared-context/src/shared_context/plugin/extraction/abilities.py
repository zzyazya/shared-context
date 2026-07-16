from __future__ import annotations

from pathlib import Path

from ...contracts.utils import stable_id, text_summary, to_plain
from ..artifact_registry import (
    ArtifactPrincipal,
    workspace_file_observation_payload,
    workspace_file_canonical_key,
)
from ..source_reader import intents_for_resource, tags_for_resource, title_for_path
from ..state import repo_fingerprint_for_path
from .models import ContextEffect, ContextSignal, ExtractionContext, ExtractionPlan


class ProjectContextAbilityRegistry:
    def __init__(self):
        self._abilities = {
            "UpsertLocalResourceManifestAbility": UpsertLocalResourceManifestAbility(),
            "SubmitProjectContextArtifactCommandAbility": SubmitProjectContextArtifactCommandAbility(),
            "WriteRouteHintAbility": WriteRouteHintAbility(),
            "WriteProjectContextReviewHintAbility": WriteProjectContextReviewHintAbility(),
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
        payload = artifact_effect_payload(plan, signal, context)
        if payload is None:
            return []
        return [
            ContextEffect(
                "ResolveProjectContextArtifact",
                plan.plan_key,
                signal.signal_key,
                payload,
            ),
            runtime_effect("UpdateDetectorRuntime", plan, signal, signal.detector_key),
            runtime_effect("UpdateAbilityRuntime", plan, signal, plan.ability_key),
        ]


class SubmitProjectContextArtifactCommandAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        project_scope = context.governed_project_scope
        if project_scope is None:
            return []
        payload = artifact_effect_payload(plan, signal, context)
        if payload is None:
            return []
        manifest = dict(payload["manifest"])
        central_manifest = {
            "schema_version": "artifact_manifest.v1",
            "resource_type": manifest["resource_type"],
            "title": manifest["title"],
            "description": manifest["description"],
            "workspace_id": manifest["workspace_id"],
            "visibility": "project",
            "binding_display": manifest["relative_path"],
            "repo_fingerprint": manifest["repo_fingerprint"],
            "content_index": manifest["content_index"],
            "project_context_role": manifest["project_context_role"],
            "route_scope": "project_context_assets",
        }
        scope_ref = project_scope.scope_ref
        payload["command"] = {
            "operation": "publish_manifest",
            "bytes_hashed": payload["source_version"]["bytes_hashed"],
            "file_size": payload["source_version"]["file_size"],
            "visibility": "project",
            "scope_ref": scope_ref,
            "canonical_key": workspace_file_canonical_key(
                str(manifest["repo_fingerprint"]),
                str(manifest["relative_path"]),
            ),
            "manifest": central_manifest,
            "read_operations": ["summary", "search", "line_range", "full_text"],
            "read_principals": [context.identity.user_id],
            "read_scopes": [scope_ref],
            "acl_version": int(project_scope.acl_version),
            "scope_lifecycle_epoch": int(project_scope.lifecycle_epoch),
            "reason": "high_confidence_project_context_asset",
            "does_not_include_raw_text": True,
        }
        return [
            ContextEffect("EnqueueArtifactRegistryCommand", plan.plan_key, signal.signal_key, payload),
            runtime_effect("UpdateAbilityRuntime", plan, signal, plan.ability_key),
        ]


def artifact_effect_payload(
    plan: ExtractionPlan,
    signal: ContextSignal,
    context: ExtractionContext,
) -> dict | None:
    if signal.source_ref is None:
        return None
    material = next((item for item in context.materials.materials if item.material_id == signal.material_id), None)
    if material is None or material.source_version is None:
        return None
    path = Path(signal.source_ref.uri).resolve()
    root = Path(context.workspace.root_path).resolve()
    resource_type = str(material.metadata.get("resource_type") or "context_asset")
    local_hints = material.metadata.get("local_extraction_hints")
    title = title_for_path(path, material.text)
    summary = local_hints.summary if local_hints else text_summary(material.text)
    relative_path = signal.source_ref.source_display
    repo_fingerprint = repo_fingerprint_for_path(root)
    project_context_role = str(signal.evidence.get("project_context_role", ""))
    grant_scope = context.governed_project_scope
    return {
        "observation": workspace_file_observation_payload(
            principal=ArtifactPrincipal(
                context.identity.user_id,
                context.identity.local_device_id,
            ),
            workspace_root=root,
            path=path,
            binding_display=relative_path,
        ),
        "source_version": to_plain(material.source_version),
        "route_claim": {
            "route_scope": "project_context_assets",
            "claim_type": project_context_role,
            "metadata": {
                "resource_type": resource_type,
                "material_type": signal.evidence.get("material_type", ""),
                "route_hint": signal.metadata.get("route_hint", ""),
                "workspace_id": context.workspace.workspace_id,
                "project_binding_evidence": signal.evidence.get("project_binding_evidence", []),
            },
        },
        "manifest": {
            "resource_type": resource_type,
            "title": title,
            "description": summary,
            "workspace_id": context.workspace.workspace_id,
            "grant_scope_ref": grant_scope.scope_ref if grant_scope is not None else "",
            "grant_acl_version": (
                int(grant_scope.acl_version)
                if grant_scope is not None
                else 0
            ),
            "grant_scope_lifecycle_epoch": (
                int(grant_scope.lifecycle_epoch)
                if grant_scope is not None
                else 0
            ),
            "relative_path": relative_path,
            "repo_fingerprint": repo_fingerprint,
            "project_context_role": project_context_role,
            "project_binding_evidence": signal.evidence.get("project_binding_evidence", []),
            "route_hint": signal.metadata.get("route_hint", ""),
            "content_index": {
                "summary": summary,
                "tags": local_hints.tags if local_hints else tags_for_resource(resource_type, relative_path),
                "intents": local_hints.intents if local_hints else intents_for_resource(resource_type),
                "examples": local_hints.examples if local_hints else [],
            },
            "local_preprocess": local_hints.metadata() if local_hints else {},
            "extraction_event": context.event.action,
            "detector_key": signal.detector_key,
            "route_rule": plan.rule_key,
            "content_max_bytes": context.policies.max_read_bytes,
        },
        "audit": {
            "event_type": context.event.action,
            "route_scope": "project_context_assets",
            "detector_key": signal.detector_key,
            "route_rule": plan.rule_key,
            "publication_status": (
                "ready"
                if grant_scope is not None
                else "project_scope_required"
            ),
            "ability_key": plan.ability_key,
            "content_hash": material.source_version.full_content_digest,
            "source_display": relative_path,
        },
    }


class WriteRouteHintAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        if signal.source_ref is None:
            return []
        route_hint = str(plan.payload.get("route_hint") or "user_view")
        material = next((item for item in context.materials.materials if item.material_id == signal.material_id), None)
        local_hints = material.metadata.get("local_extraction_hints") if material else None
        summary = local_hints.summary if local_hints else (text_summary(material.text, limit=240) if material else "")
        hint = {
            "hint_id": stable_id("route_hint", f"{context.event.action}:{route_hint}:{signal.signal_key}"),
            "status": "classified",
            "event_type": context.event.action,
            "route_scope": "project_context_assets",
            "route_hint": route_hint,
            "actor_user_id": context.identity.user_id,
            "workspace_id": context.workspace.workspace_id,
            "source_ref": {
                "source_type": signal.source_ref.source_type,
                "source_display": signal.source_ref.source_display,
                "content_hash": signal.evidence.get("content_hash", ""),
            },
            "summary": summary,
            "tags": (local_hints.tags if local_hints else [str(signal.evidence.get("material_type", "")), route_hint]),
            "intents": local_hints.intents if local_hints else [],
            "examples": local_hints.examples if local_hints else [],
            "project_context_role": signal.evidence.get("project_context_role", ""),
            "project_binding_evidence": signal.evidence.get("project_binding_evidence", []),
            "local_preprocess": local_hints.metadata() if local_hints else {},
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


class WriteProjectContextReviewHintAbility:
    def run(self, plan: ExtractionPlan, signal: ContextSignal, context: ExtractionContext) -> list[ContextEffect]:
        material = next((item for item in context.materials.materials if item.material_id == signal.material_id), None)
        local_hints = material.metadata.get("local_extraction_hints") if material else None
        hint = {
            "hint_id": stable_id("review_hint", f"{context.event.action}:{signal.signal_key}"),
            "status": "pending_review",
            "event_type": context.event.action,
            "route_scope": "project_context_assets",
            "actor_user_id": context.identity.user_id,
            "workspace_id": context.workspace.workspace_id,
            "source_ref": {
                "source_type": signal.source_ref.source_type if signal.source_ref else "",
                "source_display": signal.source_ref.source_display if signal.source_ref else "",
                "content_hash": signal.evidence.get("content_hash", ""),
            },
            "summary": local_hints.summary if local_hints else "",
            "tags": local_hints.tags if local_hints else [],
            "intents": local_hints.intents if local_hints else [],
            "project_context_role": "uncertain_project_context",
            "evidence": to_plain(signal.evidence),
            "review_reason": signal.evidence.get("uncertain_reason", "insufficient_project_context_evidence"),
            "does_not_include_raw_text": True,
        }
        return [
            ContextEffect("AppendReviewHint", plan.plan_key, signal.signal_key, {"hint": hint}),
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
            "source_boundary": "project_context_assets",
            **stat_payload,
        },
    )


def source_stat_payload(source_uri: str) -> dict:
    try:
        stat = Path(source_uri).stat()
    except OSError:
        return {"mtime_ns": 0, "size_bytes": 0}
    return {"mtime_ns": stat.st_mtime_ns, "size_bytes": stat.st_size}
