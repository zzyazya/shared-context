from __future__ import annotations

import configparser
from dataclasses import fields
from pathlib import Path
from typing import Any

from ..contracts.identity import validate_user_id
from ..contracts.generated_storage import (
    persist_bounded_generated_revision,
    read_bounded_generated_revision,
)
from ..contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Device,
    GeneratedContentRevision,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from ..contracts.paths import ContextPaths
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, safe_name, sha256_text, stable_id, to_plain


class LocalState:
    def __init__(self, home: Path | None = None, team_home: Path | None = None):
        self.paths = ContextPaths(home, team_home)
        self.store = JsonStore(self.paths)
        self.ensure_defaults()

    def ensure_defaults(self) -> None:
        with self.store.lock():
            if not self.paths.policies.exists():
                self.store.write_json(self.paths.policies, LocalPolicies())
            if not self.paths.workspaces.exists():
                self.store.write_json(self.paths.workspaces, {"workspaces": []})
            if not self.paths.resources.exists():
                self.store.write_json(self.paths.resources, {"resources": []})
            if not self.paths.owner_allowlist.exists():
                self.store.write_json(self.paths.owner_allowlist, {"resource_ids": []})

    def get_identity(self) -> Identity | None:
        data = self.store.read_json(self.paths.identity, None)
        return identity_from_dict(data) if data else None

    def register_identity(self, user_id: str, display_name: str = "", team_id: str = "default-team") -> Identity:
        user_id = validate_user_id(user_id)
        existing = self.get_identity()
        device_id = existing.local_device_id if existing else stable_id("device", user_id + str(self.paths.root))
        identity = Identity(
            user_id=user_id,
            display_name=display_name or (existing.display_name if existing else ""),
            team_id=team_id or (existing.team_id if existing else "default-team"),
            local_device_id=device_id,
            created_at=existing.created_at if existing else now_iso(),
            updated_at=now_iso(),
        )
        device = Device(
            local_device_id=device_id,
            owner_user_id=user_id,
            endpoint_id=device_id,
            created_at=identity.created_at,
            updated_at=identity.updated_at,
        )
        with self.store.lock():
            self.store.write_json(self.paths.identity, identity)
            self.store.write_json(self.paths.device, device)
        return identity

    def require_identity(self) -> Identity:
        identity = self.get_identity()
        if identity is None:
            raise RuntimeError("identity_required")
        return identity

    def get_device(self) -> Device | None:
        data = self.store.read_json(self.paths.device, None)
        return device_from_dict(data) if data else None

    def get_policies(self) -> LocalPolicies:
        data = self.store.read_json(self.paths.policies, to_plain(LocalPolicies()))
        allowed = {field.name for field in fields(LocalPolicies)}
        return LocalPolicies(**{key: value for key, value in data.items() if key in allowed})

    def save_policies(self, policies: LocalPolicies) -> None:
        with self.store.lock():
            self.store.write_json(self.paths.policies, policies)

    def list_workspaces(self) -> list[WorkspaceRecord]:
        data = self.store.read_json(self.paths.workspaces, {"workspaces": []})
        return [workspace_from_dict(item) for item in data.get("workspaces", [])]

    def find_workspace(
        self,
        workspace_id: str | None = None,
        workspace_path: Path | None = None,
        exact: bool = False,
    ) -> WorkspaceRecord | None:
        workspaces = self.list_workspaces()
        if workspace_id:
            for workspace in workspaces:
                if workspace.workspace_id == workspace_id:
                    return workspace
        if workspace_path:
            resolved = workspace_path.resolve()
            matches = [
                item
                for item in workspaces
                if workspace_matches(resolved, item, exact=exact)
            ]
            if matches:
                return sorted(matches, key=lambda item: len(item.root_path), reverse=True)[0]
        return None

    def enable_workspace(
        self,
        workspace_path: Path,
        workspace_id: str = "",
        display_name: str = "",
        opened_by_agent: str = "unknown",
        enabled_as: str = "workspace",
    ) -> WorkspaceRecord:
        root = workspace_path.resolve()
        actual_id = workspace_id or infer_workspace_id(root)
        workspace = WorkspaceRecord(
            workspace_id=actual_id,
            root_path=str(root),
            display_name=display_name or root.name or actual_id,
            opened_by_agent=opened_by_agent,
            vcs_root=str(find_vcs_root(root) or ""),
            enabled=True,
            enabled_as=enabled_as,
        )
        self.upsert_workspace(workspace)
        return workspace

    def mark_workspace_decision(
        self,
        workspace_path: Path,
        decision: str,
        workspace_id: str = "",
        display_name: str = "",
    ) -> WorkspaceRecord:
        root = workspace_path.resolve()
        actual_id = workspace_id or infer_workspace_id(root)
        workspace = WorkspaceRecord(
            workspace_id=actual_id,
            root_path=str(root),
            display_name=display_name or root.name or actual_id,
            enabled=False,
            enabled_as=decision,
            vcs_root=str(find_vcs_root(root) or ""),
        )
        self.upsert_workspace(workspace)
        return workspace

    def upsert_workspace(self, workspace: WorkspaceRecord) -> None:
        data = self.store.read_json(self.paths.workspaces, {"workspaces": []})
        items = [item for item in data.get("workspaces", []) if item.get("workspace_id") != workspace.workspace_id]
        items.append(to_plain(workspace))
        with self.store.lock():
            self.store.write_json(self.paths.workspaces, {"workspaces": items})

    def list_resources(self) -> list[ResourceManifest]:
        data = self.store.read_json(self.paths.resources, {"resources": []})
        return [manifest_from_dict(item) for item in data.get("resources", [])]

    def find_resource(self, resource_id: str) -> ResourceManifest | None:
        for resource in self.list_resources():
            if resource.resource_id == resource_id:
                return resource
        return None

    def upsert_resource(self, resource: ResourceManifest) -> None:
        with self.store.lock():
            data = self.store.read_json(self.paths.resources, {"resources": []})
            items = [item for item in data.get("resources", []) if item.get("resource_id") != resource.resource_id and item.get("id") != resource.resource_id]
            items.append(to_plain(resource))
            self.store.write_json(self.paths.resources, {"resources": items})

    def upsert_resources(self, resources: list[ResourceManifest]) -> None:
        with self.store.lock():
            data = self.store.read_json(self.paths.resources, {"resources": []})
            existing = {resource.resource_id: resource for resource in [manifest_from_dict(item) for item in data.get("resources", [])]}
            for resource in resources:
                existing[resource.resource_id] = resource
            self.store.write_json(self.paths.resources, {"resources": [to_plain(item) for item in existing.values()]})

    def allow_owner_read_through(self, resource_id: str) -> None:
        data = self.store.read_json(self.paths.owner_allowlist, {"resource_ids": []})
        ids = set(data.get("resource_ids", []))
        ids.add(resource_id)
        with self.store.lock():
            self.store.write_json(self.paths.owner_allowlist, {"resource_ids": sorted(ids)})

    def owner_allowlist(self) -> set[str]:
        data = self.store.read_json(self.paths.owner_allowlist, {"resource_ids": []})
        return set(data.get("resource_ids", []))

    def persist_generated_revision(self, revision: GeneratedContentRevision) -> dict[str, Any]:
        root = self.generated_resource_dir(revision.resource_id)
        with self.store.lock():
            return persist_bounded_generated_revision(self.store, root, revision)

    def restore_generated_snapshot(self, revision: GeneratedContentRevision) -> dict[str, Any]:
        root = self.generated_resource_dir(revision.resource_id)
        with self.store.lock():
            return persist_bounded_generated_revision(self.store, root, revision, replace_latest=True)

    def read_generated_revision(self, resource_id: str, revision: int = 0) -> GeneratedContentRevision | None:
        root = self.generated_resource_dir(resource_id)
        return read_bounded_generated_revision(self.store, root, revision)

    def generated_resource_dir(self, resource_id: str) -> Path:
        return self.paths.local_design_resources / safe_name(resource_id, "resource")


def manifest_from_dict(data: dict[str, Any]) -> ResourceManifest:
    copied = dict(data)
    copied.pop("id", None)
    copied["source"] = ResourceSource(**copied.get("source", {}))
    copied["content_strategy"] = ContentStrategy(**copied.get("content_strategy", {}))
    copied["access"] = AccessPolicy(**copied.get("access", {}))
    copied["content_index"] = ContentIndex(**copied.get("content_index", {}))
    copied["quality"] = ResourceQuality(**copied.get("quality", {}))
    return ResourceManifest(**copied)


def identity_from_dict(data: dict[str, Any]) -> Identity:
    allowed = {field.name for field in fields(Identity)}
    return Identity(**{key: value for key, value in data.items() if key in allowed})


def device_from_dict(data: dict[str, Any]) -> Device:
    allowed = {field.name for field in fields(Device)}
    return Device(**{key: value for key, value in data.items() if key in allowed})


def workspace_from_dict(data: dict[str, Any]) -> WorkspaceRecord:
    allowed = {field.name for field in fields(WorkspaceRecord)}
    return WorkspaceRecord(**{key: value for key, value in data.items() if key in allowed})


def workspace_matches(path: Path, workspace: WorkspaceRecord, exact: bool) -> bool:
    root = Path(workspace.root_path).resolve()
    if exact:
        return path == root
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def infer_workspace_id(path: Path) -> str:
    root = path.resolve()
    marker_root = find_vcs_root(root)
    if marker_root:
        try:
            relative = root.relative_to(marker_root)
        except ValueError:
            relative = Path()
        parts = [marker_root.name]
        if str(relative) not in {"", "."}:
            parts.extend(relative.parts)
        return safe_name("_".join(parts), "workspace")
    return safe_name(root.name, "workspace")


def find_vcs_root(path: Path) -> Path | None:
    current = path.resolve()
    if current.is_file():
        current = current.parent
    for parent_path in [current, *current.parents]:
        if (parent_path / ".git").exists() or (parent_path / ".svn").exists():
            return parent_path
    return None


def repo_fingerprint_for_path(path: Path) -> str:
    root = find_vcs_root(path) or path.resolve()
    return stable_id("repo", git_origin_url(root) or svn_identity(root) or str(root))


def git_origin_url(root: Path) -> str:
    config_path = root / ".git" / "config"
    if not config_path.exists():
        return ""
    parser = configparser.ConfigParser()
    try:
        parser.read(config_path, encoding="utf-8")
    except configparser.Error:
        return ""
    for section in ['remote "origin"', "remote 'origin'"]:
        if parser.has_section(section):
            return parser.get(section, "url", fallback="").strip()
    return ""


def svn_identity(root: Path) -> str:
    return str(root / ".svn") if (root / ".svn").exists() else ""
