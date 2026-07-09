from __future__ import annotations

from pathlib import Path

from ...contracts.models import Identity, LocalPolicies, WorkspaceRecord
from ..source_reader import discover_context_files, display_path, resource_type_for_path
from .models import SourceRef


class WorkspaceSourceCollector:
    """Collects only route-1 sources for the currently enabled workspace."""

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
                "workspace_route": "workspace_enabled_route1",
            },
        )


def material_type_for_resource(resource_type: str) -> str:
    if resource_type == "readme_hint":
        return "workspace_readme_hint"
    if "skill" in resource_type:
        return "workspace_skill"
    if "workflow" in resource_type:
        return "workspace_workflow"
    if resource_type in {"agent_asset", "claude_agent", "claude_command"}:
        return "workspace_agent_asset"
    return "workspace_rule"


def find_root_readme(root: Path) -> Path | None:
    for name in ["README.md", "readme.md", "Readme.md"]:
        path = root / name
        if path.exists() and path.is_file():
            return path
    return None
