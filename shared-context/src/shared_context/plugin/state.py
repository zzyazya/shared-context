from __future__ import annotations

import configparser
from dataclasses import fields
from pathlib import Path
import secrets
from typing import Any

from ..contracts.conflict_review import normalize_git_origin_url
from ..contracts.http_client import configure_dns_fallback_cache
from ..contracts.identity import normalize_identity_profile, validate_user_id
from ..contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Device,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
    WORKSPACE_RECORD_SCHEMA_VERSION,
)
from ..contracts.paths import ContextPaths
from ..contracts.storage import JsonStore
from ..contracts.utils import now_iso, safe_name, sha256_text, stable_id, to_plain


class LocalState:
    def __init__(self, home: Path | None = None, team_home: Path | None = None):
        self.paths = ContextPaths(home, team_home)
        configure_dns_fallback_cache(self.paths.dns_fallback_cache)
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

    def get_identity(self) -> Identity | None:
        data = self.store.read_json(self.paths.identity, None)
        return identity_from_dict(data) if data else None

    def preview_candidate_identity(
        self,
        user_id: str,
        display_name: str = "",
        team_id: str = "",
        *,
        job_title: str = "",
        device_id: str = "",
    ) -> Identity:
        user_id = validate_user_id(user_id)
        display_name, job_title = normalize_identity_profile(display_name, job_title)
        raw_existing = self.store.read_json(self.paths.identity, None)
        existing = identity_from_dict(raw_existing) if raw_existing else None
        normalized_team_id = str(team_id or "").strip()
        resolved_team_id = normalized_team_id or (
            existing.team_id if existing else "default-team"
        )
        if existing is not None and user_id != existing.user_id:
            raise ValueError("local_identity_owner_is_immutable")
        if existing is not None and resolved_team_id != existing.team_id:
            raise ValueError("local_identity_team_is_immutable")
        if existing is not None:
            resolved_device_id = existing.local_device_id
        elif device_id.strip():
            resolved_device_id = device_id.strip()
        else:
            raw_device = self.store.read_json(self.paths.device, None)
            existing_device_id = (
                str(raw_device.get("local_device_id") or "").strip()
                if isinstance(raw_device, dict)
                else ""
            )
            resolved_device_id = existing_device_id or f"device_{secrets.token_hex(10)}"
        return Identity(
            user_id=user_id,
            display_name=display_name or (existing.display_name if existing else ""),
            job_title=job_title or (existing.job_title if existing else ""),
            team_id=resolved_team_id,
            local_device_id=resolved_device_id,
            created_at=existing.created_at if existing else now_iso(),
            updated_at=now_iso(),
        )

    def register_identity(
        self,
        user_id: str,
        display_name: str = "",
        team_id: str = "",
        *,
        job_title: str = "",
        device_id: str = "",
    ) -> Identity:
        user_id = validate_user_id(user_id)
        display_name, job_title = normalize_identity_profile(display_name, job_title)
        with self.store.lock():
            raw_existing = self.store.read_json(self.paths.identity, None)
            existing = identity_from_dict(raw_existing) if raw_existing else None
            normalized_team_id = str(team_id or "").strip()
            resolved_team_id = normalized_team_id or (
                existing.team_id if existing else "default-team"
            )
            if existing is not None and user_id != existing.user_id:
                raise ValueError("local_identity_owner_is_immutable")
            if existing is not None and resolved_team_id != existing.team_id:
                raise ValueError("local_identity_team_is_immutable")
            if existing is not None:
                resolved_device_id = existing.local_device_id
            elif device_id.strip():
                resolved_device_id = device_id.strip()
            else:
                raw_device = self.store.read_json(self.paths.device, None)
                existing_device_id = (
                    str(raw_device.get("local_device_id") or "").strip()
                    if isinstance(raw_device, dict)
                    else ""
                )
                resolved_device_id = existing_device_id or f"device_{secrets.token_hex(10)}"
            identity = Identity(
                user_id=user_id,
                display_name=display_name
                or (existing.display_name if existing else ""),
                job_title=job_title or (existing.job_title if existing else ""),
                team_id=resolved_team_id,
                local_device_id=resolved_device_id,
                created_at=existing.created_at if existing else now_iso(),
                updated_at=now_iso(),
            )
            device = Device(
                local_device_id=resolved_device_id,
                owner_user_id=user_id,
                endpoint_id=resolved_device_id,
                created_at=identity.created_at,
                updated_at=identity.updated_at,
            )
            self.store.write_json(self.paths.identity, identity)
            self.store.write_json(self.paths.device, device)
        return identity

    def rename_local_identity(
        self,
        old_user_id: str,
        new_user_id: str,
    ) -> Identity:
        old_id = validate_user_id(old_user_id)
        new_id = validate_user_id(new_user_id)
        with self.store.lock():
            raw_existing = self.store.read_json(self.paths.identity, None)
            if not raw_existing:
                raise RuntimeError("identity_required")
            existing = identity_from_dict(raw_existing)
            if existing.user_id != old_id:
                raise ValueError("local_identity_owner_mismatch")
            stamp = now_iso()
            updated = Identity(
                user_id=new_id,
                display_name=existing.display_name,
                job_title=existing.job_title,
                team_id=existing.team_id,
                local_device_id=existing.local_device_id,
                created_at=existing.created_at,
                updated_at=stamp,
            )
            raw_device = self.store.read_json(self.paths.device, None)
            if raw_device:
                dev = device_from_dict(raw_device)
                updated_dev = Device(
                    local_device_id=dev.local_device_id,
                    owner_user_id=new_id,
                    endpoint_id=dev.endpoint_id,
                    created_at=dev.created_at,
                    updated_at=stamp,
                )
            else:
                updated_dev = Device(
                    local_device_id=updated.local_device_id,
                    owner_user_id=new_id,
                    endpoint_id=updated.local_device_id,
                    created_at=updated.created_at,
                    updated_at=stamp,
                )
            self.store.write_json(self.paths.identity, updated)
            self.store.write_json(self.paths.device, updated_dev)

            # Rewrite owner_user_id and user:<old_id> principals in local resources.json
            raw_res = self.store.read_json(self.paths.resources, {"resources": []})
            if isinstance(raw_res, dict) and isinstance(raw_res.get("resources"), list):
                res_changed = False
                next_resources: list[Any] = []
                for item in raw_res["resources"]:
                    if not isinstance(item, dict):
                        next_resources.append(item)
                        continue
                    copied = dict(item)
                    if copied.get("owner_user_id") == old_id:
                        copied["owner_user_id"] = new_id
                        res_changed = True
                    access = copied.get("access")
                    if isinstance(access, dict):
                        next_access = dict(access)
                        for key in ("discover", "read"):
                            vals = next_access.get(key)
                            if isinstance(vals, list) and f"user:{old_id}" in vals:
                                next_access[key] = list(
                                    dict.fromkeys(
                                        f"user:{new_id}" if v == f"user:{old_id}" else v
                                        for v in vals
                                    )
                                )
                                res_changed = True
                        copied["access"] = next_access
                    next_resources.append(copied)
                if res_changed:
                    self.store.write_json(self.paths.resources, {"resources": next_resources})
        return updated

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
        unknown = sorted(set(data) - allowed)
        if unknown:
            raise ValueError(
                f"LocalPolicies_unknown_fields:{','.join(unknown)}"
            )
        return LocalPolicies(**data)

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

    def find_enabled_hook_workspace(
        self,
        workspace_path: str,
    ) -> WorkspaceRecord | None:
        """Resolve an untrusted native Hook cwd to one enabled workspace.

        Some Windows Agent hook launchers pass UTF-8 JSON through an ANSI
        command boundary before Python receives it.  A non-ASCII cwd can then
        arrive as deterministic mojibake (and the final incomplete character
        may already be ``?``).  Direct filesystem resolution remains the
        primary path.  The fallback only accepts an alias generated from a
        workspace that is already enabled locally, and fails closed when the
        lossy alias is ambiguous.
        """

        direct = self.find_workspace(
            workspace_path=Path(workspace_path),
            exact=False,
        )
        if direct is not None and direct.enabled:
            return direct

        candidate_key = hook_path_alias_key(workspace_path)
        if not candidate_key:
            return None
        matches: list[tuple[int, WorkspaceRecord]] = []
        for workspace in self.list_workspaces():
            if not workspace.enabled:
                continue
            alias = windows_ansi_hook_path_alias(workspace.root_path)
            alias_key = hook_path_alias_key(alias)
            if not alias_key:
                continue
            if candidate_key == alias_key or candidate_key.startswith(
                alias_key + "/"
            ):
                matches.append((len(alias_key), workspace))
        if not matches:
            return None
        longest = max(length for length, _workspace in matches)
        best = [workspace for length, workspace in matches if length == longest]
        if len(best) != 1:
            return None
        return best[0]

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
        existing = self.find_workspace(
            workspace_path=root,
            exact=True,
        ) or self.find_workspace(workspace_id=actual_id)
        enabled_at = now_iso()
        workspace = WorkspaceRecord(
            workspace_id=actual_id,
            root_path=str(root),
            display_name=display_name or root.name or actual_id,
            opened_by_agent=opened_by_agent,
            vcs_root=str(find_vcs_root(root) or ""),
            enabled=True,
            enabled_as=enabled_as,
            enable_generation=(
                max(0, int(existing.enable_generation)) + 1
                if existing is not None
                else 1
            ),
            enabled_at=enabled_at,
            created_at=(
                existing.created_at if existing is not None else enabled_at
            ),
            updated_at=enabled_at,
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
        existing = self.find_workspace(
            workspace_path=root,
            exact=True,
        ) or self.find_workspace(workspace_id=actual_id)
        updated_at = now_iso()
        workspace = WorkspaceRecord(
            workspace_id=actual_id,
            root_path=str(root),
            display_name=display_name or root.name or actual_id,
            enabled=False,
            enabled_as=decision,
            vcs_root=str(find_vcs_root(root) or ""),
            enable_generation=(
                int(existing.enable_generation)
                if existing is not None
                else 0
            ),
            enabled_at=(
                existing.enabled_at if existing is not None else ""
            ),
            created_at=(
                existing.created_at if existing is not None else updated_at
            ),
            updated_at=updated_at,
        )
        self.upsert_workspace(workspace)
        return workspace

    def upsert_workspace(self, workspace: WorkspaceRecord) -> None:
        with self.store.lock():
            data = self.store.read_json(self.paths.workspaces, {"workspaces": []})
            candidate_root = Path(workspace.root_path).resolve()
            for item in data.get("workspaces", []):
                existing_id = str(item.get("workspace_id", ""))
                existing_root = Path(
                    str(item.get("root_path", ""))
                ).resolve()
                if (
                    existing_id == workspace.workspace_id
                    and existing_root != candidate_root
                ):
                    raise ValueError("workspace_id_root_is_immutable")
                if (
                    existing_root == candidate_root
                    and existing_id != workspace.workspace_id
                ):
                    raise ValueError("workspace_root_id_is_immutable")
            items = [
                item
                for item in data.get("workspaces", [])
                if item.get("workspace_id") != workspace.workspace_id
            ]
            items.append(to_plain(workspace))
            self.store.write_json(self.paths.workspaces, {"workspaces": items})

    def list_resources(self, *, include_artifacts: bool = True) -> list[ResourceManifest]:
        data = self.store.read_json(self.paths.resources, {"resources": []})
        resources = [
            manifest_from_dict(item)
            for item in data.get("resources", [])
            if include_artifacts
            or item.get("source", {}).get("metadata", {}).get("identity_kind") != "local_artifact"
        ]
        artifact_resources = [
            resource
            for resource in resources
            if resource.source.metadata.get("identity_kind") == "local_artifact"
            and resource.status != "deprecated"
        ]
        if not artifact_resources:
            return resources
        from .artifact_registry import LocalArtifactRegistry

        registry = LocalArtifactRegistry(self.paths.root)
        for resource in artifact_resources:
            record = registry.get_record(resource.resource_id)
            if record is None:
                raise RuntimeError(f"artifact_projection_without_registry_record:{resource.resource_id}")
            binding_id = str(resource.source.metadata.get("binding_id", ""))
            resource.source.locator = registry.resolve_locator(resource.resource_id, binding_id)
            resource.source.last_known_hash = str(record["source_version"]["full_content_digest"])
            resource.source.metadata["artifact_record_revision"] = int(record["record_revision"])
            resource.source.metadata["full_version_digest"] = str(record["source_version"]["full_content_digest"])
            resource.source.metadata["lifecycle_status"] = str(record["lifecycle_status"])
            resource.source.metadata["canonical_binding"] = dict(record["canonical_binding"])
        return resources

    def list_artifact_views(
        self,
        *,
        route_scope: str = "",
        scope_ref: str | None = None,
    ) -> list[ResourceManifest]:
        from .artifact_registry import LocalArtifactRegistry

        registry = LocalArtifactRegistry(self.paths.root)
        views = registry.list_route_views(route_scope=route_scope, scope_ref=scope_ref)
        snapshots = registry.get_source_snapshots([
            str(item["local_artifact_id"]) for item in views
        ])
        return [
            self._materialize_artifact_view(
                registry,
                item,
                source_snapshot=snapshots.get(str(item["local_artifact_id"]), {}),
            )
            for item in views
        ]

    def list_resources_for_access(
        self,
        identity: Identity,
        workspace: WorkspaceRecord | None,
    ) -> list[ResourceManifest]:
        """Return generic resources plus individually authorized views.

        Artifact bases are intentionally excluded: they carry identity only
        and cannot be discovered/read/published without selecting a governed
        view.  Exposed view ids are stable selectors, while the underlying
        local Artifact id remains in source metadata.
        """

        from ..contracts.policy import can_discover
        from .artifact_registry import (
            LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY,
        )

        generic = [
            item
            for item in self.list_resources(include_artifacts=False)
            if item.source.metadata.get("identity_kind") != "local_artifact"
        ]
        views: list[ResourceManifest] = []
        for resource in self.list_artifact_views():
            metadata = resource.source.metadata
            if metadata.get("artifact_view_authority") == (
                LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
            ) and (
                workspace is None
                or str(metadata.get("local_workspace_id", ""))
                != workspace.workspace_id
                or resource.workspace_id != workspace.workspace_id
                or resource.owner_user_id != identity.user_id
                or resource.source.owner_endpoint_id
                != identity.local_device_id
            ):
                continue
            if (
                metadata.get("artifact_role")
                == "design_artifact_member"
            ):
                # A member view is an exact authorized read selector carried
                # by its parent Design Note, not an independently recommended
                # Context Resource.
                continue
            if not can_discover(identity, resource, workspace):
                continue
            artifact_view_id = str(
                metadata.get("artifact_view_id", "")
            )
            if not artifact_view_id:
                raise RuntimeError("artifact_view_id_missing")
            resource.resource_id = artifact_view_id
            views.append(resource)
        return [*generic, *views]

    def find_artifact_view(
        self,
        local_artifact_id: str,
        route_scope: str,
        scope_ref: str | None = None,
    ) -> ResourceManifest | None:
        from .artifact_registry import LocalArtifactRegistry

        registry = LocalArtifactRegistry(self.paths.root)
        view = registry.resolve_route_view(
            local_artifact_id,
            route_scope,
            scope_ref,
        )
        return (
            self._materialize_artifact_view(registry, view)
            if view is not None
            else None
        )

    def upsert_artifact_view(
        self,
        handle: Any,
        *,
        route_scope: str,
        scope_ref: str,
        resource: ResourceManifest,
        replace_local_workspace_view: bool = False,
    ) -> dict[str, Any]:
        from .artifact_registry import (
            ArtifactRouteView,
            LocalArtifactRegistry,
        )

        registry = LocalArtifactRegistry(self.paths.root)
        stored = registry.upsert_route_view(
            handle,
            ArtifactRouteView(
                route_scope=route_scope,
                scope_ref=scope_ref,
                projection=resource_projection(resource),
            ),
            replace_local_workspace_view=(
                replace_local_workspace_view
            ),
        )
        self.rebuild_artifact_projection(handle.local_artifact_id, registry)
        return stored

    def remove_artifact_route_views(
        self,
        local_artifact_id: str,
        route_scope: str,
        scope_ref: str | None = None,
    ) -> int:
        from .artifact_registry import LocalArtifactRegistry

        registry = LocalArtifactRegistry(self.paths.root)
        removed = registry.remove_route_views(
            local_artifact_id,
            route_scope,
            scope_ref,
        )
        self.rebuild_artifact_projection(local_artifact_id, registry)
        return removed

    def rebuild_artifact_projection(
        self,
        local_artifact_id: str,
        registry: Any | None = None,
    ) -> ResourceManifest:
        from .artifact_registry import LocalArtifactRegistry

        artifacts = registry or LocalArtifactRegistry(self.paths.root)
        record = artifacts.get_record(local_artifact_id)
        if record is None:
            raise RuntimeError(
                f"artifact_projection_without_registry_record:{local_artifact_id}"
            )
        resource = artifact_base_projection(record)
        with self.store.lock():
            data = self.store.read_json(
                self.paths.resources,
                {"resources": []},
            )
            items = [
                item
                for item in data.get("resources", [])
                if str(item.get("resource_id", "")) != local_artifact_id
            ]
            items.append(resource_projection(resource))
            self.store.write_json(self.paths.resources, {"resources": items})
        return resource

    @staticmethod
    def _materialize_artifact_view(
        registry: Any,
        view: dict[str, Any],
        *,
        source_snapshot: dict[str, Any] | None = None,
    ) -> ResourceManifest:
        from .artifact_registry import (
            LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX,
            is_local_workspace_artifact_view,
        )

        resource = manifest_from_dict(dict(view["projection"]))
        local_artifact_id = str(view["local_artifact_id"])
        if source_snapshot is None:
            record = registry.get_record(local_artifact_id)
            if record is not None:
                binding_id = str(resource.source.metadata.get("binding_id", ""))
                source_snapshot = {
                    "record_revision": int(record["record_revision"]),
                    "lifecycle_status": str(record["lifecycle_status"]),
                    "full_content_digest": str(record["source_version"]["full_content_digest"]),
                    "default_locator": registry.resolve_locator(local_artifact_id, binding_id),
                    "binding_locators": {},
                }
        if not source_snapshot:
            raise RuntimeError(
                f"artifact_view_without_registry_record:{local_artifact_id}"
            )
        binding_id = str(resource.source.metadata.get("binding_id", ""))
        resource.source.locator = str(
            source_snapshot["binding_locators"].get(binding_id, "")
            if binding_id and source_snapshot["binding_locators"]
            else source_snapshot["default_locator"]
        )
        resource.source.last_known_hash = str(source_snapshot["full_content_digest"])
        metadata = resource.source.metadata
        scope_ref = str(view["scope_ref"])
        if scope_ref.startswith(
            LOCAL_WORKSPACE_ARTIFACT_VIEW_REF_PREFIX
        ):
            if not is_local_workspace_artifact_view(
                scope_ref,
                dict(view["projection"]),
            ):
                raise RuntimeError(
                    "artifact_local_workspace_view_authority_invalid"
                )
            metadata.pop("governed_view_scope_ref", None)
            metadata["local_workspace_view_ref"] = scope_ref
        else:
            metadata.pop("local_workspace_view_ref", None)
            metadata["governed_view_scope_ref"] = scope_ref
        metadata.update(
            {
                "artifact_view_id": str(view["artifact_view_id"]),
                "route_scope": str(view["route_scope"]),
                "artifact_view_revision": int(view["view_revision"]),
                "artifact_record_revision": int(source_snapshot["record_revision"]),
                "full_version_digest": str(source_snapshot["full_content_digest"]),
                "lifecycle_status": str(source_snapshot["lifecycle_status"]),
            }
        )
        return resource

    def find_resource(self, resource_id: str) -> ResourceManifest | None:
        if str(resource_id).startswith("aview_"):
            from .artifact_registry import LocalArtifactRegistry

            registry = LocalArtifactRegistry(self.paths.root)
            view = registry.get_route_view(resource_id)
            if view is None:
                return None
            resource = self._materialize_artifact_view(registry, view)
            resource.source.metadata["local_artifact_id"] = str(
                view["local_artifact_id"]
            )
            resource.resource_id = str(view["artifact_view_id"])
            return resource
        for resource in self.list_resources():
            if resource.resource_id == resource_id:
                return resource
        return None

    def upsert_resource(self, resource: ResourceManifest) -> None:
        if resource.source.metadata.get("identity_kind") == "local_artifact":
            raise RuntimeError("artifact_route_view_api_required")
        with self.store.lock():
            data = self.store.read_json(self.paths.resources, {"resources": []})
            items = [item for item in data.get("resources", []) if item.get("resource_id") != resource.resource_id]
            items.append(resource_projection(resource))
            self.store.write_json(self.paths.resources, {"resources": items})

    def upsert_resources(self, resources: list[ResourceManifest]) -> None:
        if any(
            item.source.metadata.get("identity_kind") == "local_artifact"
            for item in resources
        ):
            raise RuntimeError("artifact_route_view_api_required")
        with self.store.lock():
            data = self.store.read_json(self.paths.resources, {"resources": []})
            existing = {resource.resource_id: resource for resource in [manifest_from_dict(item) for item in data.get("resources", [])]}
            for resource in resources:
                existing[resource.resource_id] = resource
            self.store.write_json(self.paths.resources, {"resources": [resource_projection(item) for item in existing.values()]})

    def deprecate_resource_projection(self, resource_id: str, reason: str) -> bool:
        if str(resource_id).startswith("lart_"):
            resource = self.rebuild_artifact_projection(resource_id)
            return resource.status == "deprecated"
        with self.store.lock():
            data = self.store.read_json(self.paths.resources, {"resources": []})
            changed = False
            items: list[dict[str, Any]] = []
            for raw in data.get("resources", []):
                item = dict(raw)
                if str(item.get("resource_id", "")) == resource_id:
                    item["status"] = "deprecated"
                    access = dict(item.get("access", {}))
                    access["publish_state"] = "deprecated"
                    item["access"] = access
                    source = dict(item.get("source", {}))
                    source.pop("locator", None)
                    metadata = dict(source.get("metadata", {}))
                    metadata.update(
                        {
                            "binding_status": "missing",
                            "tombstone": True,
                            "deprecation_reason": reason,
                        }
                    )
                    source["metadata"] = metadata
                    item["source"] = source
                    item["updated_at"] = now_iso()
                    changed = True
                items.append(item)
            if changed:
                self.store.write_json(self.paths.resources, {"resources": items})
            return changed

def manifest_from_dict(data: dict[str, Any]) -> ResourceManifest:
    copied = dict(data)
    copied["source"] = ResourceSource(**copied.get("source", {}))
    copied["content_strategy"] = ContentStrategy(**copied.get("content_strategy", {}))
    copied["access"] = AccessPolicy(**copied.get("access", {}))
    copied["content_index"] = ContentIndex(**copied.get("content_index", {}))
    copied["quality"] = ResourceQuality(**copied.get("quality", {}))
    return ResourceManifest(**copied)


def resource_projection(resource: ResourceManifest) -> dict[str, Any]:
    projected = to_plain(resource)
    source = dict(projected.get("source", {}))
    metadata = dict(source.get("metadata", {}))
    if metadata.get("identity_kind") == "local_artifact":
        source.pop("locator", None)
        projected["source"] = source
    return projected


def artifact_base_projection(record: dict[str, Any]) -> ResourceManifest:
    """Build the deliberately non-semantic, owner-private Artifact base."""

    local_artifact_id = str(record["local_artifact_id"])
    bindings = [dict(item) for item in record.get("bindings", [])]
    binding = next(
        (
            item
            for item in bindings
            if str(item.get("binding_status", "")) == "active"
        ),
        bindings[0] if bindings else {},
    )
    source_version = dict(record.get("source_version", {}))
    route_views = [
        {
            "artifact_view_id": str(value.get("artifact_view_id", "")),
            "route_scope": str(value.get("route_scope", "")),
            "scope_ref": str(value.get("scope_ref", "")),
            "view_revision": int(value.get("view_revision", 0) or 0),
            "lifecycle_status": str(
                value.get("lifecycle_status", "")
            ),
        }
        for value in dict(record.get("route_views", {})).values()
    ]
    route_views.sort(
        key=lambda item: (
            item["route_scope"],
            item["scope_ref"],
            item["artifact_view_id"],
        )
    )
    owner_user_id = str(record["principal_user_id"])
    active = str(record.get("lifecycle_status", "")) == "active"
    display = str(binding.get("binding_display", ""))
    return ResourceManifest(
        resource_id=local_artifact_id,
        resource_type="artifact",
        title=(Path(display).stem[:120] if display else local_artifact_id),
        description=(
            "Artifact identity. Resolve an exact route/scope view before "
            "discovery, reading, or publication."
        ),
        owner_user_id=owner_user_id,
        space="personal",
        workspace_id="",
        visibility="private",
        source=ResourceSource(
            source_type="local_artifact",
            locator="",
            path_display=display,
            relative_path=display,
            owner_endpoint_id=str(record["principal_endpoint_id"]),
            last_known_hash=str(
                source_version.get("full_content_digest", "")
            ),
            metadata={
                "identity_kind": "local_artifact",
                "local_artifact_id": local_artifact_id,
                "binding_id": str(binding.get("binding_id", "")),
                "binding_status": str(
                    binding.get("binding_status", "")
                ),
                "artifact_record_revision": int(
                    record.get("record_revision", 0) or 0
                ),
                "full_version_digest": str(
                    source_version.get("full_content_digest", "")
                ),
                "lifecycle_status": str(
                    record.get("lifecycle_status", "")
                ),
                "route_view_refs": route_views,
                "canonical_binding": dict(
                    record.get("canonical_binding", {})
                ),
                "requires_explicit_artifact_view": True,
            },
        ),
        content_strategy=ContentStrategy(
            mode="reference_only",
            max_bytes=0,
            allowed_load_modes=["summary"],
        ),
        access=AccessPolicy(
            discover=[f"user:{owner_user_id}"],
            read=[f"user:{owner_user_id}"],
            publish_state="private" if active else "deprecated",
            permission_hint="exact_artifact_route_view_required",
        ),
        content_index=ContentIndex(),
        quality=ResourceQuality(confidence=1.0, review_state="auto"),
        status="private" if active else "deprecated",
        created_at=str(record.get("created_at", now_iso())),
        updated_at=str(record.get("updated_at", now_iso())),
    )


def identity_from_dict(data: dict[str, Any]) -> Identity:
    allowed = {field.name for field in fields(Identity)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"Identity_unknown_fields:{','.join(unknown)}")
    return Identity(**data)


def device_from_dict(data: dict[str, Any]) -> Device:
    allowed = {field.name for field in fields(Device)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(f"Device_unknown_fields:{','.join(unknown)}")
    return Device(**data)


def workspace_from_dict(data: dict[str, Any]) -> WorkspaceRecord:
    allowed = {field.name for field in fields(WorkspaceRecord)}
    unknown = sorted(set(data) - allowed)
    if unknown:
        raise ValueError(
            f"WorkspaceRecord_unknown_fields:{','.join(unknown)}"
        )
    required = {"schema_version", "enable_generation", "enabled_at"}
    missing = sorted(required - set(data))
    if missing:
        raise ValueError(
            "WorkspaceRecord_required_fields_missing:" + ",".join(missing)
        )
    if str(data.get("schema_version")) != WORKSPACE_RECORD_SCHEMA_VERSION:
        raise ValueError("WorkspaceRecord_schema_version_reset_required")
    return WorkspaceRecord(**data)


def workspace_matches(path: Path, workspace: WorkspaceRecord, exact: bool) -> bool:
    root = Path(workspace.root_path).resolve()
    if exact:
        return path == root
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def windows_ansi_hook_path_alias(value: str) -> str:
    """Model the UTF-8 -> Windows ANSI corruption seen at native Hook input."""

    try:
        return str(value).encode("utf-8").decode("gbk", errors="replace")
    except (LookupError, UnicodeError):
        return ""


def hook_path_alias_key(value: str) -> str:
    # ``?`` cannot be a Windows path component character.  Treat it and the
    # Unicode replacement scalar identically so the lossy terminal byte can
    # still be matched against one authoritative enabled root.
    return (
        str(value)
        .strip()
        .replace("\\", "/")
        .rstrip("/")
        .replace("\ufffd", "?")
        .casefold()
    )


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


def repo_fingerprints_for_path(path: Path) -> list[str]:
    root = find_vcs_root(path) or path.resolve()
    raw_origin = git_origin_url(root)
    if raw_origin:
        fingerprints: list[str] = []
        normalized = normalize_git_origin_url(raw_origin)
        if normalized:
            fingerprints.append(stable_id("repo", normalized))
        legacy = stable_id("repo", raw_origin)
        if legacy not in fingerprints:
            fingerprints.append(legacy)
        return fingerprints
    return [stable_id("repo", svn_identity(root) or str(root))]


def repo_fingerprint_for_path(path: Path) -> str:
    return repo_fingerprints_for_path(path)[0]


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
