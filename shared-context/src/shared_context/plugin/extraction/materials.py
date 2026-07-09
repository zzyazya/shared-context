from __future__ import annotations

from pathlib import Path

from ...contracts.models import LocalPolicies, WorkspaceRecord
from ...contracts.policy import PolicyError, PolicyGate
from ...contracts.utils import sha256_file, stable_id
from ..source_reader import contains_secret, read_text_limited
from .models import Material, MaterialBundle, SourceRef


class WorkspaceMaterialBuilder:
    def __init__(self, policies: LocalPolicies):
        self.policies = policies
        self.gate = PolicyGate(policies)

    def build(self, event_type: str, refs: list[SourceRef], workspace: WorkspaceRecord) -> MaterialBundle:
        materials: list[Material] = []
        root = Path(workspace.root_path).resolve()
        for ref in refs:
            path = Path(ref.uri)
            try:
                self.gate.validate_local_path(path, roots=[root], workspace=workspace)
                text = read_text_limited(path, self.policies.max_read_bytes)
                content_hash = sha256_file(path, self.policies.max_read_bytes)
                access_status = "readable_now"
                risk_flags = ["sensitive_content_detected"] if contains_secret(text) else []
            except (OSError, UnicodeError, PolicyError) as exc:
                text = ""
                content_hash = stable_id("unreadable", f"{ref.uri}:{type(exc).__name__}:{exc}")
                access_status = "forbidden"
                risk_flags = [str(exc)]
            materials.append(
                Material(
                    material_id=stable_id("mat", f"{event_type}:{ref.uri}:{content_hash}"),
                    material_type=str(ref.metadata.get("material_type") or "workspace_rule"),
                    source_ref=ref,
                    content_hash=content_hash,
                    text=text,
                    access_status=access_status,
                    metadata={
                        "resource_type": ref.metadata.get("resource_type", "context_asset"),
                        "risk_flags": risk_flags,
                        "text_size": len(text),
                    },
                )
            )
        return MaterialBundle(event_type=event_type, materials=materials)
