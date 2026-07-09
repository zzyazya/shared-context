from __future__ import annotations

from typing import Protocol

from ...contracts.utils import stable_id
from .models import ContextSignal, ExtractionContext, Material


class SignalDetector(Protocol):
    key: str
    accepts: set[str]

    def detect(self, context: ExtractionContext) -> list[ContextSignal]:
        ...


class WorkspaceContextDetector:
    key = "WorkspaceContextDetector"
    accepts = {
        "workspace_rule",
        "workspace_skill",
        "workspace_workflow",
        "workspace_agent_asset",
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
            signals.append(
                ContextSignal(
                    signal_key=stable_id("sig", f"{self.key}:{material.material_id}:{material.content_hash}"),
                    signal_type="workspace_context_found",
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
                    },
                    metadata={
                        "resource_type": resource_type,
                        "route_hint": route_hint_for(material),
                    },
                )
            )
        return signals


class WorkspaceIdentityHintDetector:
    key = "WorkspaceIdentityHintDetector"
    accepts = {"workspace_readme_hint"}

    def detect(self, context: ExtractionContext) -> list[ContextSignal]:
        readme_materials = [item for item in context.materials.materials if item.material_type in self.accepts]
        if readme_materials:
            material = readme_materials[0]
            return [
                ContextSignal(
                    signal_key=stable_id("sig", f"{self.key}:{context.workspace.workspace_id}:{material.content_hash}"),
                    signal_type="workspace_identity_hint_found",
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
                signal_type="workspace_identity_hint_found",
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


class WorkspaceEventRouter:
    def detectors_for(self, event_type: str) -> list[SignalDetector]:
        if event_type != "workspace_enabled":
            return []
        return [WorkspaceContextDetector(), WorkspaceIdentityHintDetector()]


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
    if material.material_type == "workspace_rule":
        return "project_view"
    if material.material_type in {"workspace_skill", "workspace_workflow", "workspace_agent_asset"}:
        return "capability_view"
    return "user_view"
