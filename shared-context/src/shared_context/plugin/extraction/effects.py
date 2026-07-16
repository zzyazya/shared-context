from __future__ import annotations

from pathlib import Path
import stat
from typing import Any, Callable

from ...contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from ...contracts.utils import now_iso, stable_id, to_plain
from ..artifact_registry import (
    ArtifactHandle,
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactVersion,
    CENTRAL_GOVERNED_ARTIFACT_VIEW_AUTHORITY,
    LocalArtifactRegistry,
    LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY,
    artifact_route_view_id,
    is_local_workspace_artifact_view,
    local_workspace_artifact_view_ref,
)
from ..state import LocalState
from ..source_reader import DEFAULT_CONTEXT_PATTERNS, is_context_asset
from .models import AppliedEffects, ContextEffect


class EffectApplier:
    def __init__(self, state: LocalState):
        self.state = state
        self.paths = state.paths
        self.artifacts = LocalArtifactRegistry(self.paths.root)

    def apply(
        self,
        effects: list[ContextEffect],
        *,
        lease_check: Callable[[], None] | None = None,
    ) -> AppliedEffects:
        applied = AppliedEffects()
        resolved_handles: dict[tuple[str, ...], ArtifactHandle] = {}

        def resolve(payload: dict[str, Any]) -> ArtifactHandle:
            observation = dict(payload.get("observation", {}))
            claim = dict(payload.get("route_claim", {}))
            key = (
                str(observation.get("principal_user_id", "")),
                str(observation.get("principal_endpoint_id", "")),
                str(observation.get("resolver_kind", "")),
                str(observation.get("source_namespace_id", "")),
                str(observation.get("locator", "")),
                str(claim.get("route_scope", "")),
            )
            handle = resolved_handles.get(key)
            if handle is None:
                handle = self._resolve_artifact(payload)
                resolved_handles[key] = handle
            return handle

        for effect in effects:
            if lease_check is not None:
                lease_check()
            applied.effect_counts[effect.effect_type] = applied.effect_counts.get(effect.effect_type, 0) + 1
            if effect.effect_type == "ResolveProjectContextArtifact":
                handle = resolve(effect.payload)
                manifest = dict(effect.payload.get("manifest", {}))
                scope_ref = str(manifest.get("grant_scope_ref", ""))
                if scope_ref:
                    resource = self._project_manifest(
                        handle,
                        effect.payload,
                        local_only=False,
                    )
                    self.state.upsert_artifact_view(
                        handle,
                        route_scope="project_context_assets",
                        scope_ref=scope_ref,
                        resource=resource,
                        replace_local_workspace_view=True,
                    )
                else:
                    # This is a same-machine use view, not a replacement
                    # GovernedScope. It is owner-only, carries no central ACL,
                    # and never produces a central command. If an exact
                    # governed view already exists, retain that single view.
                    record = self.artifacts.get_record(
                        handle.local_artifact_id
                    )
                    route_views = (
                        dict(record.get("route_views", {}))
                        if record is not None
                        else {}
                    )
                    governed_view_exists = any(
                        item.get("route_scope")
                        == "project_context_assets"
                        and not is_local_workspace_artifact_view(
                            str(item.get("scope_ref", "")),
                            dict(item.get("projection", {})),
                        )
                        for item in route_views.values()
                    )
                    if governed_view_exists:
                        self.state.rebuild_artifact_projection(
                            handle.local_artifact_id,
                            self.artifacts,
                        )
                    else:
                        local_view_ref = (
                            local_workspace_artifact_view_ref(
                                str(manifest.get("workspace_id", ""))
                            )
                        )
                        resource = self._project_manifest(
                            handle,
                            effect.payload,
                            local_only=True,
                        )
                        self.state.upsert_artifact_view(
                            handle,
                            route_scope="project_context_assets",
                            scope_ref=local_view_ref,
                            resource=resource,
                        )
                    applied.project_scope_required_count += 1
                    applied.project_scope_required_local_artifact_ids.append(
                        handle.local_artifact_id
                    )
                applied.local_artifact_ids.append(handle.local_artifact_id)
                self._write_artifact_audit(handle, effect.payload)
                self._upsert_artifact_fingerprint(handle, effect.payload)
                applied.event_log_count += 1
                applied.source_fingerprint_cache_count += 1
            elif effect.effect_type == "EnqueueArtifactRegistryCommand":
                handle = resolve(effect.payload)
                principal = self._principal(effect.payload)
                command_payload = dict(effect.payload.get("command", {}))
                operation = str(command_payload.get("operation", ""))
                manifest = dict(effect.payload.get("manifest", {}))
                scope_ref = str(manifest.get("grant_scope_ref", ""))
                if handle.resolution_action == "move_binding":
                    operation = "move_binding"
                    observation = dict(
                        effect.payload.get("observation", {})
                    )
                    command_payload = {
                        "operation": operation,
                        "binding_display": str(
                            observation.get("binding_display", "")
                        ),
                    }
                else:
                    accepted_key = self.artifacts.canonical_key_for_publish(
                        handle.local_artifact_id
                    )
                    if accepted_key:
                        command_payload["canonical_key"] = accepted_key
                    command_payload.update(
                        {
                            "artifact_view_id": artifact_route_view_id(
                                handle.local_artifact_id,
                                "project_context_assets",
                                scope_ref,
                            ),
                            "route_scope": "project_context_assets",
                            "view_scope_ref": scope_ref,
                        }
                    )
                command = self.artifacts.enqueue_command(handle, operation, principal, command_payload)
                applied.local_artifact_ids.append(handle.local_artifact_id)
                applied.artifact_command_ids.append(command.command_id)
            elif effect.effect_type == "AppendRouteHint":
                if self._append_route_hint(effect.payload.get("hint", {})):
                    applied.route_hint_count += 1
            elif effect.effect_type == "AppendReviewHint":
                if self._append_review_hint(effect.payload.get("hint", {})):
                    applied.review_hint_count += 1
            elif effect.effect_type == "WriteWorkspaceMatchHint":
                self._upsert_workspace_hint(effect.payload.get("hint", {}))
                applied.workspace_hint_count += 1
            elif effect.effect_type == "WriteNegativeCache":
                self._write_negative_cache(effect.payload)
                applied.negative_cache_count += 1
            elif effect.effect_type == "UpsertSourceFingerprintCache":
                self._upsert_source_fingerprint(effect.payload)
                applied.source_fingerprint_cache_count += 1
            elif effect.effect_type == "UpdateDetectorRuntime":
                self._update_runtime(self.paths.runtime_detectors, effect.payload)
                applied.runtime_updates += 1
            elif effect.effect_type == "UpdatePolicyRuntime":
                self._update_runtime(self.paths.runtime_policies, effect.payload)
                applied.runtime_updates += 1
            elif effect.effect_type == "UpdateAbilityRuntime":
                self._update_runtime(self.paths.runtime_abilities, effect.payload)
                applied.runtime_updates += 1
            elif effect.effect_type == "AppendEventLog":
                self._append_event_log(effect.payload)
                applied.event_log_count += 1
        applied.local_artifact_ids = sorted(set(applied.local_artifact_ids))
        applied.artifact_command_ids = sorted(set(applied.artifact_command_ids))
        applied.project_scope_required_local_artifact_ids = sorted(
            set(applied.project_scope_required_local_artifact_ids)
        )
        return applied

    def reconcile_missing_project_context_assets(
        self,
        workspace: WorkspaceRecord,
        identity: Identity,
        current_source_displays: set[str],
        *,
        lease_check: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        check = lease_check or (lambda: None)
        root = Path(workspace.root_path).resolve()
        patterns = [pattern.replace("\\", "/") for pattern in DEFAULT_CONTEXT_PATTERNS]
        missing_ids: list[str] = []
        command_ids: list[str] = []
        uncertain_source_ids: list[str] = []
        cursor = ""
        while True:
            check()
            page = self.artifacts.list_records(cursor=cursor, limit=500)
            for record in page["items"]:
                check()
                claim = dict(
                    record.get("route_claims", {}).get(
                        "project_context_assets", {}
                    )
                )
                metadata = dict(claim.get("metadata", {}))
                lifecycle_status = str(record.get("lifecycle_status"))
                if (
                    lifecycle_status not in {"active", "missing"}
                    or str(metadata.get("workspace_id", ""))
                    != workspace.workspace_id
                ):
                    continue
                route_bindings = [
                    dict(item)
                    for item in record.get("bindings", [])
                    if str(item.get("binding_status"))
                    in {"active", "missing"}
                ]
                if not route_bindings:
                    continue
                binding = route_bindings[0]
                source_display = str(binding.get("binding_display", ""))
                if source_display in current_source_displays:
                    continue
                try:
                    candidate = (root / Path(source_display)).resolve()
                    candidate_mode = candidate.stat().st_mode
                except FileNotFoundError:
                    candidate = root / Path(source_display)
                    candidate_mode = 0
                except OSError:
                    uncertain_source_ids.append(
                        str(record["local_artifact_id"])
                    )
                    continue
                still_candidate = bool(
                    stat.S_ISREG(candidate_mode)
                    and candidate.suffix.lower()
                    in self.state.get_policies().allowed_text_extensions
                    and (
                        (
                            candidate.parent == root
                            and candidate.name.casefold() == "readme.md"
                        )
                        or is_context_asset(source_display, patterns)
                    )
                )
                if still_candidate:
                    continue
                handle = ArtifactHandle(
                    str(record["local_artifact_id"]),
                    int(record["record_revision"]),
                    str(binding["binding_id"]),
                    str(record["source_version"]["full_content_digest"]),
                )
                reason = "route1_source_missing_from_complete_inventory"
                route_views = [
                    dict(item)
                    for item in dict(
                        record.get("route_views", {})
                    ).values()
                ]
                local_only_views = bool(route_views) and all(
                    is_local_workspace_artifact_view(
                        str(item.get("scope_ref", "")),
                        dict(item.get("projection", {})),
                    )
                    for item in route_views
                )
                unpublished_local_only = (
                    not route_views or local_only_views
                ) and str(
                    dict(record.get("canonical_binding", {})).get(
                        "status", ""
                    )
                ) != "bound"
                if unpublished_local_only:
                    missing_handle = (
                        self.artifacts.ensure_missing_local_only(
                            handle,
                            ArtifactPrincipal(
                                identity.user_id,
                                identity.local_device_id,
                            ),
                        )
                    )
                    command = None
                else:
                    missing_handle, command = (
                        self.artifacts.ensure_missing_with_unregister(
                            handle,
                            ArtifactPrincipal(
                                identity.user_id,
                                identity.local_device_id,
                            ),
                            {
                                "operation": "unregister_binding",
                                "binding_display": source_display,
                                "reason": reason,
                                "does_not_include_raw_text": True,
                            },
                        )
                    )
                self.state.deprecate_resource_projection(
                    missing_handle.local_artifact_id,
                    reason,
                )
                self._append_route_hint(
                    {
                        "hint_id": stable_id(
                            "route_hint_tombstone",
                            f"{workspace.workspace_id}:{source_display}",
                        ),
                        "status": "source_missing",
                        "route_scope": "project_context_assets",
                        "workspace_id": workspace.workspace_id,
                        "source_ref": {"source_display": source_display},
                        "local_artifact_id": missing_handle.local_artifact_id,
                        "does_not_include_raw_text": True,
                    }
                )
                self._mark_source_fingerprint_missing(
                    workspace.workspace_id,
                    source_display,
                    missing_handle.local_artifact_id,
                    operation=(
                        "local_missing_view_deleted"
                        if command is None
                        else "unregister_binding"
                    ),
                )
                missing_ids.append(missing_handle.local_artifact_id)
                if command is not None:
                    command_ids.append(command.command_id)
            if not page["has_more"]:
                break
            cursor = str(page["next_cursor"])
        return {
            "missing_count": len(missing_ids),
            "local_artifact_ids": sorted(missing_ids),
            "artifact_command_ids": sorted(command_ids),
            "uncertain_source_count": len(set(uncertain_source_ids)),
            "uncertain_local_artifact_ids": sorted(
                set(uncertain_source_ids)
            ),
            "inventory_complete": True,
        }

    def _resolve_artifact(self, payload: dict[str, Any]) -> ArtifactHandle:
        observation_payload = dict(payload.get("observation", {}))
        version_payload = dict(payload.get("source_version", {}))
        claim_payload = dict(payload.get("route_claim", {}))
        observation = ArtifactObservation(
            principal=self._principal(payload),
            resolver_kind=str(observation_payload.get("resolver_kind", "")),
            source_namespace_id=str(observation_payload.get("source_namespace_id", "")),
            locator=str(observation_payload.get("locator", "")),
            binding_display=str(observation_payload.get("binding_display", "")),
            source_kind=str(observation_payload.get("source_kind", "local_file")),
        )
        version = ArtifactVersion(
            full_content_digest=str(version_payload.get("full_content_digest", "")),
            bytes_hashed=int(version_payload.get("bytes_hashed", 0)),
            file_size=int(version_payload.get("file_size", 0)),
            mtime_ns=int(version_payload.get("mtime_ns", 0)),
            stable_read_proof=str(version_payload.get("stable_read_proof", "")),
            file_identity_key=str(
                version_payload.get("file_identity_key", "")
            ),
        )
        claim = ArtifactRouteClaim(
            route_scope=str(claim_payload.get("route_scope", "project_context_assets")),
            claim_type=str(claim_payload.get("claim_type", "")),
            metadata=dict(claim_payload.get("metadata", {})),
        )
        return self.artifacts.resolve_or_register(observation, version, claim)

    def _principal(self, payload: dict[str, Any]) -> ArtifactPrincipal:
        observation = dict(payload.get("observation", {}))
        return ArtifactPrincipal(
            str(observation.get("principal_user_id", "")),
            str(observation.get("principal_endpoint_id", "")),
        )

    def _project_manifest(
        self,
        handle: ArtifactHandle,
        payload: dict[str, Any],
        *,
        local_only: bool,
    ) -> ResourceManifest:
        manifest = dict(payload.get("manifest", {}))
        version = dict(payload.get("source_version", {}))
        observation = dict(payload.get("observation", {}))
        owner_user_id = str(observation.get("principal_user_id", ""))
        endpoint_id = str(observation.get("principal_endpoint_id", ""))
        workspace_id = str(manifest.get("workspace_id", ""))
        principals = [f"user:{owner_user_id}"]
        if not local_only:
            principals.append(f"workspace:{workspace_id}")
        content_index = dict(manifest.get("content_index", {}))
        authority_metadata = {
            "artifact_view_authority": (
                LOCAL_WORKSPACE_ARTIFACT_VIEW_AUTHORITY
                if local_only
                else CENTRAL_GOVERNED_ARTIFACT_VIEW_AUTHORITY
            )
        }
        if local_only:
            authority_metadata.update(
                {
                    "local_workspace_id": workspace_id,
                    "local_workspace_view_ref": (
                        local_workspace_artifact_view_ref(workspace_id)
                    ),
                }
            )
        return ResourceManifest(
            resource_id=handle.local_artifact_id,
            resource_type=str(manifest.get("resource_type", "context_asset")),
            title=str(manifest.get("title", "")),
            description=str(manifest.get("description", "")),
            owner_user_id=owner_user_id,
            space="workspace",
            workspace_id=workspace_id,
            visibility="private" if local_only else "workspace",
            source=ResourceSource(
                source_type="local_artifact",
                locator="",
                path_display=str(manifest.get("relative_path", "")),
                repo_fingerprint=str(manifest.get("repo_fingerprint", "")),
                relative_path=str(manifest.get("relative_path", "")),
                owner_endpoint_id=endpoint_id,
                last_known_hash=str(version.get("full_content_digest", "")),
                metadata={
                    "identity_kind": "local_artifact",
                    "local_artifact_id": handle.local_artifact_id,
                    "artifact_record_revision": handle.record_revision,
                    "binding_id": handle.binding_id,
                    "route_scope": "project_context_assets",
                    "project_context_role": manifest.get("project_context_role", ""),
                    "project_binding_evidence": manifest.get("project_binding_evidence", []),
                    "route_hint": manifest.get("route_hint", ""),
                    "local_preprocess": manifest.get("local_preprocess", {}),
                    "full_content_digest": version.get("full_content_digest", ""),
                    "bytes_hashed": version.get("bytes_hashed", 0),
                    "file_size": version.get("file_size", 0),
                    "stable_read_proof": version.get("stable_read_proof", ""),
                    **authority_metadata,
                    "grant_scope_ref": (
                        ""
                        if local_only
                        else manifest.get("grant_scope_ref", "")
                    ),
                    "grant_acl_version": (
                        0
                        if local_only
                        else manifest.get("grant_acl_version", 0)
                    ),
                    "grant_scope_lifecycle_epoch": (
                        0
                        if local_only
                        else manifest.get(
                            "grant_scope_lifecycle_epoch", 0
                        )
                    ),
                },
            ),
            content_strategy=ContentStrategy(
                mode="source_read",
                max_bytes=int(manifest.get("content_max_bytes", 32768)),
                allowed_load_modes=["summary", "search", "line_range", "full_text"],
            ),
            access=AccessPolicy(
                discover=principals,
                read=principals,
                publish_state="private" if local_only else "shared",
                permission_hint=(
                    "local_workspace_owner_only"
                    if local_only
                    else "artifact_registry_grant_required"
                ),
            ),
            content_index=ContentIndex(
                summary=str(content_index.get("summary", "")),
                tags=[str(item) for item in content_index.get("tags", [])],
                intents=[str(item) for item in content_index.get("intents", [])],
                examples=[str(item) for item in content_index.get("examples", [])],
            ),
            quality=ResourceQuality(confidence=1.0, review_state="auto"),
            status="private" if local_only else "shared",
        )

    def _write_artifact_audit(self, handle: ArtifactHandle, payload: dict[str, Any]) -> None:
        audit = dict(payload.get("audit", {}))
        audit["local_artifact_id"] = handle.local_artifact_id
        audit["artifact_record_revision"] = handle.record_revision
        audit["full_content_digest"] = handle.full_content_digest
        self._append_event_log(audit)

    def _upsert_artifact_fingerprint(self, handle: ArtifactHandle, payload: dict[str, Any]) -> None:
        manifest = dict(payload.get("manifest", {}))
        observation = dict(payload.get("observation", {}))
        version = dict(payload.get("source_version", {}))
        self._upsert_source_fingerprint(
            {
                "source_key": stable_id("src", handle.local_artifact_id),
                "resource_id": handle.local_artifact_id,
                "workspace_id": manifest.get("workspace_id", ""),
                "owner_user_id": observation.get("principal_user_id", ""),
                "source_type": "local_artifact",
                "source_display": manifest.get("relative_path", ""),
                "content_hash": version.get("full_content_digest", ""),
                "access_status": "readable_now",
                "last_operation": "resolve_project_context_artifact",
                "source_boundary": "project_context_assets",
                "mtime_ns": version.get("mtime_ns", 0),
                "size_bytes": version.get("file_size", 0),
            }
        )

    def _append_route_hint(self, hint: dict[str, Any]) -> bool:
        path = self.paths.queue / "route-hints" / "project_context_assets.jsonl"
        hint_id = str(hint.get("hint_id", ""))
        with self.state.store.lock():
            if hint_id and path.exists() and hint_id in path.read_text(encoding="utf-8"):
                return False
            self.state.store.append_jsonl(path, with_time(hint))
            return True

    def _append_review_hint(self, hint: dict[str, Any]) -> bool:
        path = self.paths.queue / "review-hints" / "project_context_assets.jsonl"
        hint_id = str(hint.get("hint_id", ""))
        with self.state.store.lock():
            if hint_id and path.exists() and hint_id in path.read_text(encoding="utf-8"):
                return False
            self.state.store.append_jsonl(path, with_time(hint))
            return True

    def _upsert_workspace_hint(self, hint: dict[str, Any]) -> None:
        path = self.paths.cache / "indexes" / "workspace-match-hints.json"
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"hints": []})
            workspace_id = hint.get("workspace_id", "")
            hints = [
                item
                for item in data.get("hints", [])
                if item.get("workspace_id") != workspace_id
            ]
            hints.append(with_time(hint))
            self.state.store.write_json(path, {"hints": hints})

    def _write_negative_cache(self, payload: dict[str, Any]) -> None:
        path = self.paths.cache / "negative_cache.json"
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"items": []})
            cache_key = payload.get("cache_key", "")
            items = [
                item
                for item in data.get("items", [])
                if item.get("cache_key") != cache_key
            ]
            items.append(with_time(payload))
            self.state.store.write_json(path, {"items": items})

    def _upsert_source_fingerprint(self, payload: dict[str, Any]) -> None:
        path = self.paths.cache / "hashes" / "source_fingerprints.json"
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"items": {}})
            items = dict(data.get("items", {}))
            source_key = str(
                payload.get("source_key")
                or stable_id("src", str(payload.get("source_display", "")))
            )
            cached = {
                "source_key": source_key,
                "resource_id": payload.get("resource_id", ""),
                "workspace_id": payload.get("workspace_id", ""),
                "owner_user_id": payload.get("owner_user_id", ""),
                "source_type": payload.get("source_type", ""),
                "source_display": payload.get("source_display", ""),
                "content_hash": payload.get("content_hash", ""),
                "access_status": payload.get("access_status", ""),
                "last_operation": payload.get("last_operation", ""),
                "source_boundary": payload.get("source_boundary", ""),
                "mtime_ns": payload.get("mtime_ns", 0),
                "size_bytes": payload.get("size_bytes", 0),
                "does_not_cache_raw_text": True,
                "does_not_cache_query": True,
            }
            items[source_key] = with_time(cached)
            self.state.store.write_json(
                path,
                {"updated_at": now_iso(), "items": items},
            )

    def _update_runtime(self, path, payload: dict[str, Any]) -> None:
        with self.state.store.lock():
            data = self.state.store.read_json(path, {})
            key = str(payload.get("runtime_key", "default"))
            entry = dict(data.get(key, {}))
            entry.update(
                {
                    key_name: value
                    for key_name, value in payload.items()
                    if key_name != "runtime_key"
                }
            )
            entry["bucket_count"] = int(entry.get("bucket_count", 0)) + 1
            entry["updated_at"] = now_iso()
            data[key] = entry
            self.state.store.write_json(path, data)

    def _mark_source_fingerprint_missing(
        self,
        workspace_id: str,
        source_display: str,
        local_artifact_id: str,
        *,
        operation: str,
    ) -> None:
        if operation not in {
            "local_missing_view_deleted",
            "unregister_binding",
        }:
            raise ValueError("artifact_missing_operation_invalid")
        path = self.paths.cache / "hashes" / "source_fingerprints.json"
        with self.state.store.lock():
            data = self.state.store.read_json(path, {"items": {}})
            items = dict(data.get("items", {}))
            for key, raw in list(items.items()):
                item = dict(raw)
                if (
                    str(item.get("workspace_id", "")) == workspace_id
                    and str(item.get("source_display", "")) == source_display
                ):
                    item.update(
                        {
                            "access_status": "missing",
                            "last_operation": operation,
                            "updated_at": now_iso(),
                        }
                    )
                    items[key] = item
            tombstone_key = stable_id(
                "src",
                f"missing:{workspace_id}:{source_display}:{local_artifact_id}",
            )
            items[tombstone_key] = {
                "source_key": tombstone_key,
                "resource_id": local_artifact_id,
                "workspace_id": workspace_id,
                "source_display": source_display,
                "access_status": "missing",
                "last_operation": operation,
                "source_boundary": "project_context_assets",
                "does_not_cache_raw_text": True,
                "does_not_cache_query": True,
                "updated_at": now_iso(),
            }
            self.state.store.write_json(
                path,
                {"updated_at": now_iso(), "items": items},
            )

    def _append_event_log(self, payload: dict[str, Any]) -> None:
        with self.state.store.lock():
            self.state.store.append_jsonl(
                self.paths.logs / "extraction-events.jsonl",
                with_time(payload),
            )


def with_time(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(to_plain(payload))
    result.setdefault("created_at", now_iso())
    result["updated_at"] = now_iso()
    return result
