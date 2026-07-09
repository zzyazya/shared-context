from __future__ import annotations

from pathlib import Path

from ...contracts.models import Identity, LocalPolicies, WorkspaceRecord
from ..source_reader import discover_context_files, display_path, resource_type_for_path
from .models import SourceRef


class WorkspaceSourceCollector:
    """Collects Route 1 project-context asset candidates for the enabled workspace."""

    def __init__(self, policies: LocalPolicies):
        self.policies = policies

    def collect(self, workspace: WorkspaceRecord, identity: Identity, limit: int = 300) -> list[SourceRef]:
        root = Path(workspace.root_path).resolve()
        refs: list[SourceRef] = []
        seen: set[Path] = set()
        for path in discover_context_files(root, self.policies, limit=limit):
            ref = self._source_ref(path, root, identity, is_readme_hint=False)
            refs.append(ref)
            seen.add(path.resolve())
        readme = find_root_readme(root)
        if readme and readme.resolve() not in seen and len(refs) < limit:
            refs.append(self._source_ref(readme, root, identity, is_readme_hint=True))
        return refs

    def _source_ref(self, path: Path, root: Path, identity: Identity, is_readme_hint: bool) -> SourceRef:
        rel = display_path(path, root)
        resource_type = "readme_hint" if is_readme_hint else resource_type_for_path(path, rel)
        material_type = material_type_for_resource(resource_type)
        return SourceRef(
            source_type="local_file",
            uri=str(path.resolve()),
            source_display=rel,
            owner_user_id=identity.user_id,
            access_status="readable_now",
            metadata={
                "resource_type": resource_type,
                "material_type": material_type,
                "route_scope": "project_context_assets",
            },
        )


def material_type_for_resource(resource_type: str) -> str:
    if resource_type == "readme_hint":
        return "project_identity_material"
    if "skill" in resource_type:
        return "project_skill_candidate"
    if "workflow" in resource_type:
        return "project_workflow_candidate"
    if resource_type in {"agent_asset", "claude_agent", "claude_command"}:
        return "project_agent_asset_candidate"
    if "tool" in resource_type:
        return "project_tooling_candidate"
    return "project_rule_candidate"


def find_root_readme(root: Path) -> Path | None:
    for name in ["README.md", "readme.md", "Readme.md"]:
        path = root / name
        if path.exists() and path.is_file():
            return path
    return None
