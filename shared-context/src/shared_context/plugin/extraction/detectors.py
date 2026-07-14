from __future__ import annotations

from typing import Protocol

from ...contracts.utils import stable_id
from .models import ContextSignal, ExtractionContext, Material


class SignalDetector(Protocol):
    key: str
    accepts: set[str]

    def detect(self, context: ExtractionContext) -> list[ContextSignal]:
        ...


class ProjectContextAssetDetector:
    key = "ProjectContextAssetDetector"
    accepts = {
        "project_rule_candidate",
        "project_skill_candidate",
        "project_workflow_candidate",
        "project_agent_asset_candidate",
        "project_tooling_candidate",
    }

    def detect(self, context: ExtractionContext) -> list[ContextSignal]:
        signals: list[ContextSignal] = []
        for material in context.materials.materials:
            if material.material_type not in self.accepts:
                continue
            if material.access_status != "readable_now":
                signals.append(risk_signal(material, self.key, "unreadable_workspace_material"))
                continue
            if material.metadata.get("risk_flags"):
                signals.append(risk_signal(material, self.key, "sensitive_workspace_material"))
                continue
            resource_type = str(material.metadata.get("resource_type") or "context_asset")
            local_hints = material.metadata.get("local_extraction_hints")
            project_context_role = local_hints.project_context_role if local_hints else ""
            if project_context_role == "uncertain_project_context":
                continue
            signals.append(
                ContextSignal(
                    signal_key=stable_id("sig", f"{self.key}:{material.material_id}:{material.content_hash}"),
                    signal_type="project_context_asset_found",
                    detector_key=self.key,
                    confidence=1.0,
                    material_id=material.material_id,
                    source_ref=material.source_ref,
                    evidence={
                        "detector_key": self.key,
                        "content_hash": material.content_hash,
                        "material_type": material.material_type,
                        "resource_type": resource_type,
                        "source_display": material.source_ref.source_display,
                        "access_status": material.access_status,
                        "project_context_role": local_hints.project_context_role if local_hints else "",
                        "project_binding_evidence": local_hints.project_binding_evidence if local_hints else [],
                        "local_preprocess_status": local_hints.status if local_hints else "",
                        "local_preprocess_source": local_hints.source if local_hints else "",
                    },
                    metadata={
                        "resource_type": resource_type,
                        "route_hint": route_hint_for(material),
                        "project_context_role": project_context_role,
                    },
                )
            )
        return signals


class ProjectContextUncertaintyDetector:
    key = "ProjectContextUncertaintyDetector"
    accepts = {
        "project_rule_candidate",
        "project_skill_candidate",
        "project_workflow_candidate",
        "project_agent_asset_candidate",
        "project_tooling_candidate",
    }

    def detect(self, context: ExtractionContext) -> list[ContextSignal]:
        signals: list[ContextSignal] = []
        for material in context.materials.materials:
            if material.material_type not in self.accepts or material.access_status != "readable_now":
                continue
            local_hints = material.metadata.get("local_extraction_hints")
            if not local_hints or local_hints.project_context_role != "uncertain_project_context":
                continue
            signals.append(
                ContextSignal(
                    signal_key=stable_id("sig", f"{self.key}:{material.material_id}:{material.content_hash}"),
                    signal_type="project_context_uncertain",
                    detector_key=self.key,
                    confidence=0.55,
                    material_id=material.material_id,
                    source_ref=material.source_ref,
                    evidence={
                        "detector_key": self.key,
                        "content_hash": material.content_hash,
                        "material_type": material.material_type,
                        "resource_type": str(material.metadata.get("resource_type") or "context_asset"),
                        "source_display": material.source_ref.source_display,
                        "access_status": material.access_status,
                        "project_context_role": "uncertain_project_context",
                        "project_binding_evidence": local_hints.project_binding_evidence,
                        "local_preprocess_status": local_hints.status,
                        "local_preprocess_source": local_hints.source,
                        "uncertain_reason": local_hints.reason or "insufficient_project_context_evidence",
                    },
                )
            )
        return signals


class ProjectIdentityHintDetector:
    key = "ProjectIdentityHintDetector"
    accepts = {"project_identity_material"}

    def detect(self, context: ExtractionContext) -> list[ContextSignal]:
        readme_materials = [item for item in context.materials.materials if item.material_type in self.accepts]
        if readme_materials:
            material = readme_materials[0]
            return [
                ContextSignal(
                    signal_key=stable_id("sig", f"{self.key}:{context.workspace.workspace_id}:{material.content_hash}"),
                    signal_type="project_identity_hint_found",
                    detector_key=self.key,
                    confidence=0.8,
                    material_id=material.material_id,
                    source_ref=material.source_ref,
                    evidence={
                        "detector_key": self.key,
                        "workspace_id": context.workspace.workspace_id,
                        "workspace_root": context.workspace.root_path,
                        "vcs_root": context.workspace.vcs_root,
                        "readme_hash": material.content_hash,
                        "source_display": material.source_ref.source_display,
                    },
                )
            ]
        return [
            ContextSignal(
                signal_key=stable_id("sig", f"{self.key}:{context.workspace.workspace_id}:no_readme"),
                signal_type="project_identity_hint_found",
                detector_key=self.key,
                confidence=0.5,
                evidence={
                    "detector_key": self.key,
                    "workspace_id": context.workspace.workspace_id,
                    "workspace_root": context.workspace.root_path,
                    "vcs_root": context.workspace.vcs_root,
                    "source_display": "",
                },
            )
        ]


class ProjectContextEventRouter:
    route_actions = {"workspace_enabled", "index_workspace", "refresh_project_context_assets"}

    def detectors_for(self, route_action: str) -> list[SignalDetector]:
        if route_action not in self.route_actions:
            return []
        return [ProjectContextAssetDetector(), ProjectContextUncertaintyDetector(), ProjectIdentityHintDetector()]


def risk_signal(material: Material, detector_key: str, reason: str) -> ContextSignal:
    return ContextSignal(
        signal_key=stable_id("sig", f"{detector_key}:{reason}:{material.material_id}:{material.content_hash}"),
        signal_type="workspace_material_risk_found",
        detector_key=detector_key,
        confidence=1.0,
        material_id=material.material_id,
        source_ref=material.source_ref,
        evidence={
            "detector_key": detector_key,
            "content_hash": material.content_hash,
            "material_type": material.material_type,
            "source_display": material.source_ref.source_display,
            "access_status": material.access_status,
            "risk_reason": reason,
            "risk_flags": material.metadata.get("risk_flags", []),
        },
    )


def route_hint_for(material: Material) -> str:
    role = getattr(material.metadata.get("local_extraction_hints"), "project_context_role", "")
    if role in {"project_rule", "project_tooling", "project_identity_hint"}:
        return "project_view"
    if role in {"project_skill", "project_workflow", "project_agent_asset", "project_specific_adaptation"}:
        return "capability_view"
    return "user_view"
