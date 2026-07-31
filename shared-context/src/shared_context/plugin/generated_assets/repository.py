from __future__ import annotations

import json
import re
import uuid
from pathlib import Path
from typing import Any

from ...contracts.paths import ContextPaths
from ...contracts.storage import JsonStore
from ...contracts.text_quality import require_clean_canonical_text
from ...contracts.utils import now_iso, sha256_text, stable_id, to_plain
from .models import (
    CanonicalBinding,
    GeneratedProposalReceipt,
    GeneratedRevisionRef,
    LocalGeneratedAsset,
    LocalGeneratedHeads,
    LocalGeneratedRevision,
    model_from_dict,
)


_SAFE_COMPONENT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")


class GeneratedAssetConflictError(RuntimeError):
    pass


class GeneratedAssetNotFoundError(FileNotFoundError):
    pass


class LocalGeneratedAssetRepository:
    """Durable local repository for Route-generated content.

    Every body is an immutable full snapshot.  Heads and the canonical binding
    are small control records and never duplicate or stand in for the body.
    """

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        store: JsonStore | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.store = store or JsonStore(self.paths)
        self.root = self.paths.root / "resources" / "generated"
        self.root.mkdir(parents=True, exist_ok=True)

    @staticmethod
    def allocate_local_resource_id() -> str:
        return f"local_{uuid.uuid4().hex}"

    def create_asset(
        self,
        route_scope: str,
        resource_type: str,
        owner_user_id: str,
        *,
        local_resource_id: str = "",
        manifest: dict[str, Any] | None = None,
    ) -> LocalGeneratedAsset:
        local_id = local_resource_id or self.allocate_local_resource_id()
        self._validate_identity(route_scope, local_id)
        if not resource_type or not owner_user_id:
            raise ValueError("generated_asset_identity_incomplete")
        require_clean_canonical_text(
            manifest or {},
            error_prefix="local_generated_manifest_text_quality_invalid",
        )
        asset = LocalGeneratedAsset(
            route_scope=route_scope,
            local_resource_id=local_id,
            resource_type=resource_type,
            owner_user_id=owner_user_id,
            manifest=dict(manifest or {}),
        )
        with self.store.lock():
            self._reject_tombstoned_asset(route_scope, local_id)
            path = self._asset_dir(route_scope, local_id) / "asset.json"
            current = self.store.read_json(path, None)
            if current:
                existing = model_from_dict(LocalGeneratedAsset, current)
                if (
                    existing.route_scope != route_scope
                    or existing.resource_type != resource_type
                    or existing.owner_user_id != owner_user_id
                ):
                    raise GeneratedAssetConflictError("generated_asset_identity_conflict")
                return existing
            self.store.write_json(path, asset)
            self.store.write_json(
                self._heads_path(route_scope, local_id),
                LocalGeneratedHeads(route_scope=route_scope, local_resource_id=local_id),
            )
            self.store.write_json(
                self._canonical_link_path(route_scope, local_id),
                CanonicalBinding(route_scope=route_scope, local_resource_id=local_id),
            )
            self._bump_catalog_state(route_scope, "asset_created")
        return asset

    def catalog_state(self, route_scope: str) -> dict[str, Any]:
        """Return a constant-time invalidation token for route-local assets."""

        if not _SAFE_COMPONENT.fullmatch(route_scope or ""):
            raise ValueError("invalid_generated_route_scope")
        value = self.store.read_json(self._catalog_state_path(route_scope), {})
        return {
            "schema_version": "local_generated_catalog_state.v1",
            "route_scope": route_scope,
            "generation": int(value.get("generation", 0) or 0),
            "updated_at": str(value.get("updated_at", "")),
        }

    def get_asset(self, route_scope: str, local_resource_id: str) -> LocalGeneratedAsset | None:
        self._validate_identity(route_scope, local_resource_id)
        value = self.store.read_json(self._asset_dir(route_scope, local_resource_id) / "asset.json", None)
        return model_from_dict(LocalGeneratedAsset, value) if value else None

    def list_assets(self, route_scope: str) -> list[LocalGeneratedAsset]:
        if not _SAFE_COMPONENT.fullmatch(route_scope or ""):
            raise ValueError("invalid_generated_route_scope")
        route_root = self.root / route_scope
        if not route_root.exists():
            return []
        assets: list[LocalGeneratedAsset] = []
        for path in sorted(route_root.glob("*/asset.json")):
            value = self.store.read_json(path, None)
            if value:
                assets.append(model_from_dict(LocalGeneratedAsset, value))
        return assets

    def update_manifest(
        self,
        route_scope: str,
        local_resource_id: str,
        manifest: dict[str, Any],
        *,
        expected_control_revision: int,
    ) -> LocalGeneratedAsset:
        require_clean_canonical_text(
            manifest,
            error_prefix="local_generated_manifest_text_quality_invalid",
        )
        with self.store.lock():
            self._require_active_asset(route_scope, local_resource_id)
            path = self._asset_dir(route_scope, local_resource_id) / "asset.json"
            value = self.store.read_json(path, None)
            if not value:
                raise GeneratedAssetNotFoundError("generated_asset_not_found")
            asset = model_from_dict(LocalGeneratedAsset, value)
            if asset.control_revision != int(expected_control_revision):
                raise GeneratedAssetConflictError("generated_asset_control_revision_conflict")
            asset.manifest = dict(manifest)
            asset.control_revision += 1
            asset.updated_at = now_iso()
            self.store.write_json(path, asset)
            self._bump_catalog_state(route_scope, "manifest_updated")
            return asset

    def append_local_revision(
        self,
        route_scope: str,
        local_resource_id: str,
        content: str,
        *,
        processing_unit_id: str,
        local_revision: int | None = None,
        expected_parent_revision: int | None = None,
        expected_parent_content_hash: str | None = None,
        content_format: str = "markdown",
        governance_run_id: str = "",
        source_hashes: list[str] | None = None,
        artifact_refs: list[str] | None = None,
        route_payload: dict[str, Any] | None = None,
        generated_at: str = "",
    ) -> LocalGeneratedRevision:
        self._require_active_asset(route_scope, local_resource_id)
        if not _SAFE_COMPONENT.fullmatch(processing_unit_id or ""):
            raise ValueError("generated_processing_unit_id_required")
        if not isinstance(content, str) or not content:
            raise ValueError("generated_content_required")
        require_clean_canonical_text(
            {
                "content": content,
                "route_payload": route_payload or {},
            },
            error_prefix="local_generated_revision_text_quality_invalid",
        )
        content_hash = sha256_text(content)
        unit_payload_hash = sha256_text(json.dumps(
            {
                "route_scope": route_scope,
                "local_resource_id": local_resource_id,
                "content_hash": content_hash,
                "content_format": content_format,
                "source_hashes": list(source_hashes or []),
                "artifact_refs": list(artifact_refs or []),
                "route_payload": dict(route_payload or {}),
            },
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ))
        with self.store.lock():
            self._require_active_asset(route_scope, local_resource_id)
            heads = self._read_heads_unlocked(route_scope, local_resource_id)
            parent = heads.latest_local
            actual_parent_revision = parent.revision if parent else 0
            actual_parent_hash = parent.content_hash if parent else ""
            unit_path = self._processing_unit_path(route_scope, processing_unit_id)
            unit = self.store.read_json(unit_path, None)
            if unit:
                if unit.get("payload_hash") != unit_payload_hash:
                    raise GeneratedAssetConflictError("generated_processing_unit_payload_conflict")
                if unit.get("local_resource_id") != local_resource_id:
                    raise GeneratedAssetConflictError("generated_processing_unit_resource_conflict")
                revision_number = int(unit.get("local_revision", 0) or 0)
                if local_revision is not None and revision_number != int(local_revision):
                    raise GeneratedAssetConflictError("generated_processing_unit_revision_conflict")
            else:
                revision_number = int(local_revision) if local_revision is not None else actual_parent_revision + 1
            if revision_number < 1:
                raise ValueError("generated_revision_must_be_positive")

            if not unit:
                unit = {
                    "processing_unit_id": processing_unit_id,
                    "payload_hash": unit_payload_hash,
                    "route_scope": route_scope,
                    "local_resource_id": local_resource_id,
                    "local_revision": revision_number,
                    "local_content_hash": content_hash,
                    "state": "prepared",
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                self.store.write_json(unit_path, unit)

            metadata_path = self._revision_metadata_path(route_scope, local_resource_id, revision_number)
            existing_metadata = self.store.read_json(metadata_path, None)
            if existing_metadata:
                existing = self._read_revision_unlocked(
                    route_scope,
                    local_resource_id,
                    revision_number,
                    content_hash,
                )
                if existing is None:
                    existing_hash = str(existing_metadata.get("local_content_hash", ""))
                    if existing_hash and existing_hash != content_hash:
                        raise GeneratedAssetConflictError("generated_revision_conflict")
                    raise GeneratedAssetConflictError("generated_revision_corrupt")
                if not heads.latest_local or heads.latest_local.revision < revision_number:
                    heads.latest_local = GeneratedRevisionRef(revision_number, content_hash)
                    heads.generation += 1
                    heads.updated_at = now_iso()
                    self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
                    self._bump_catalog_state(route_scope, "revision_head_recovered")
                unit["state"] = "committed"
                unit["updated_at"] = now_iso()
                self.store.write_json(unit_path, unit)
                return existing

            if revision_number != actual_parent_revision + 1:
                raise GeneratedAssetConflictError("generated_revision_out_of_order")
            if expected_parent_revision is not None and int(expected_parent_revision) != actual_parent_revision:
                raise GeneratedAssetConflictError("generated_revision_parent_conflict")
            if expected_parent_content_hash is not None and expected_parent_content_hash != actual_parent_hash:
                raise GeneratedAssetConflictError("generated_revision_parent_hash_conflict")
            if revision_number == 1 and (actual_parent_revision or actual_parent_hash):
                raise GeneratedAssetConflictError("generated_initial_revision_conflict")

            revision = LocalGeneratedRevision(
                route_scope=route_scope,
                local_resource_id=local_resource_id,
                local_revision=revision_number,
                content=content,
                local_content_hash=content_hash,
                processing_unit_id=processing_unit_id,
                parent_local_revision=actual_parent_revision,
                base_local_content_hash=actual_parent_hash,
                content_format=content_format,
                governance_run_id=governance_run_id,
                source_hashes=list(source_hashes or []),
                artifact_refs=list(artifact_refs or []),
                route_payload=dict(route_payload or {}),
                generated_at=generated_at or now_iso(),
            )
            body_path = self._revision_body_path(route_scope, local_resource_id, revision_number, content_hash)
            self._write_immutable_text(body_path, content)
            metadata = to_plain(revision)
            metadata.pop("content", None)
            self._write_immutable_json(metadata_path, metadata)
            heads.latest_local = GeneratedRevisionRef(revision_number, content_hash)
            heads.generation += 1
            heads.updated_at = now_iso()
            self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
            self._bump_catalog_state(route_scope, "revision_appended")
            unit["state"] = "committed"
            unit["updated_at"] = now_iso()
            self.store.write_json(unit_path, unit)
            return revision

    def resource_id_for_processing_unit(self, route_scope: str, processing_unit_id: str) -> str:
        if not _SAFE_COMPONENT.fullmatch(route_scope or "") or not _SAFE_COMPONENT.fullmatch(processing_unit_id or ""):
            raise ValueError("invalid_generated_processing_unit_identity")
        value = self.store.read_json(self._processing_unit_path(route_scope, processing_unit_id), None)
        return str(value.get("local_resource_id", "")) if value else ""

    def read_local_revision(
        self,
        route_scope: str,
        local_resource_id: str,
        local_revision: int,
        local_content_hash: str = "",
    ) -> LocalGeneratedRevision | None:
        self._validate_identity(route_scope, local_resource_id)
        if int(local_revision) < 1:
            raise ValueError("exact_generated_revision_required")
        tombstone = self.store.read_json(self._tombstone_path(route_scope, local_resource_id), None)
        if tombstone and tombstone.get("lifecycle_status") == "deleted_tombstone":
            return None
        return self._read_revision_unlocked(
            route_scope,
            local_resource_id,
            int(local_revision),
            local_content_hash,
        )

    def read_local_head(
        self,
        route_scope: str,
        local_resource_id: str,
        head_name: str = "latest_local",
    ) -> LocalGeneratedRevision | None:
        heads = self.get_heads(route_scope, local_resource_id)
        if head_name not in {"latest_local", "latest_local_confirmed"}:
            raise ValueError("unsupported_local_generated_head")
        ref = getattr(heads, head_name)
        if ref is None:
            return None
        return self.read_local_revision(route_scope, local_resource_id, ref.revision, ref.content_hash)

    def list_local_revisions(self, route_scope: str, local_resource_id: str) -> list[LocalGeneratedRevision]:
        self._validate_identity(route_scope, local_resource_id)
        revisions_dir = self._asset_dir(route_scope, local_resource_id) / "revisions"
        if not revisions_dir.exists():
            return []
        result: list[LocalGeneratedRevision] = []
        for path in sorted(revisions_dir.glob("*.json"), key=lambda item: int(item.stem)):
            try:
                revision = self.read_local_revision(route_scope, local_resource_id, int(path.stem))
            except (ValueError, GeneratedAssetConflictError):
                continue
            if revision is not None:
                result.append(revision)
        return result

    def get_heads(self, route_scope: str, local_resource_id: str) -> LocalGeneratedHeads:
        self._require_asset(route_scope, local_resource_id)
        return self._read_heads_unlocked(route_scope, local_resource_id)

    def set_head(
        self,
        route_scope: str,
        local_resource_id: str,
        head_name: str,
        revision: int,
        content_hash: str,
        *,
        expected_generation: int,
    ) -> LocalGeneratedHeads:
        self._require_active_asset(route_scope, local_resource_id)
        if head_name not in {"latest_local", "latest_local_confirmed"}:
            raise ValueError("unsupported_local_generated_head")
        if self.read_local_revision(route_scope, local_resource_id, revision, content_hash) is None:
            raise GeneratedAssetNotFoundError("generated_revision_not_found")
        with self.store.lock():
            self._require_active_asset(route_scope, local_resource_id)
            heads = self._read_heads_unlocked(route_scope, local_resource_id)
            if heads.generation != int(expected_generation):
                raise GeneratedAssetConflictError("generated_head_generation_conflict")
            current = getattr(heads, head_name)
            if current and revision < current.revision:
                raise GeneratedAssetConflictError("generated_head_regression")
            setattr(heads, head_name, GeneratedRevisionRef(revision, content_hash))
            heads.generation += 1
            heads.updated_at = now_iso()
            self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
            self._bump_catalog_state(route_scope, "head_updated")
            return heads

    def confirm_local_revision(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
        content_hash: str,
        *,
        expected_generation: int,
        command_id: str,
        command_payload_hash: str,
    ) -> LocalGeneratedHeads:
        """Durably confirm one exact revision without regressing the head.

        Every exact revision receives its own immutable confirmation record.
        ``latest_local_confirmed`` advances only when the confirmed revision is
        newer than the current confirmed head; confirming an older revision is
        therefore a durable, idempotent fact rather than a head rollback.
        """

        self._validate_control_identity(route_scope, local_resource_id, command_id, command_payload_hash)
        with self.store.lock():
            self._require_active_asset(route_scope, local_resource_id)
            revision_value = self._read_revision_unlocked(
                route_scope,
                local_resource_id,
                int(revision),
                content_hash,
            )
            if revision_value is None:
                raise GeneratedAssetNotFoundError("generated_revision_not_found")
            effect_path = self._control_effect_path(route_scope, local_resource_id, command_id)
            heads = self._read_heads_unlocked(route_scope, local_resource_id)
            exact_ref = GeneratedRevisionRef(int(revision), content_hash)
            effect = self.store.read_json(effect_path, None)
            if effect:
                if (
                    effect.get("command_payload_hash") != command_payload_hash
                    or effect.get("operation") != "confirm"
                ):
                    raise GeneratedAssetConflictError("generated_control_command_conflict")
                if effect.get("state") == "completed":
                    self._require_revision_confirmation_unlocked(
                        route_scope,
                        local_resource_id,
                        int(revision),
                        content_hash,
                    )
                    return heads
                target_generation = int(effect["head_generation"])
                advances_head = bool(effect["advances_head"])
                self._record_revision_confirmation_unlocked(
                    route_scope,
                    local_resource_id,
                    int(revision),
                    content_hash,
                    command_id,
                )
                if advances_head and heads.generation == int(expected_generation):
                    heads.latest_local_confirmed = exact_ref
                    heads.generation = target_generation
                    heads.updated_at = now_iso()
                    self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
                elif advances_head and not (
                    heads.generation == target_generation and heads.latest_local_confirmed == exact_ref
                ):
                    raise GeneratedAssetConflictError("generated_confirm_recovery_conflict")
            else:
                if heads.generation != int(expected_generation):
                    raise GeneratedAssetConflictError("generated_head_generation_conflict")
                current = heads.latest_local_confirmed
                advances_head = current is None or int(revision) > current.revision
                target_generation = heads.generation + (1 if advances_head else 0)
                effect = {
                    "command_id": command_id,
                    "command_payload_hash": command_payload_hash,
                    "operation": "confirm",
                    "local_resource_id": local_resource_id,
                    "local_revision": int(revision),
                    "local_content_hash": content_hash,
                    "head_generation": target_generation,
                    "advances_head": advances_head,
                    "state": "prepared",
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                self.store.write_json(effect_path, effect)
                self._record_revision_confirmation_unlocked(
                    route_scope,
                    local_resource_id,
                    int(revision),
                    content_hash,
                    command_id,
                )
                if advances_head:
                    heads.latest_local_confirmed = exact_ref
                    heads.generation = target_generation
                    heads.updated_at = now_iso()
                    self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
            effect["state"] = "completed"
            effect["updated_at"] = now_iso()
            effect["completed_at"] = now_iso()
            self.store.write_json(
                effect_path,
                effect,
            )
            self._bump_catalog_state(route_scope, "revision_confirmed")
            return heads

    def get_local_revision_confirmation(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
        content_hash: str = "",
    ) -> dict[str, Any] | None:
        self._validate_identity(route_scope, local_resource_id)
        value = self.store.read_json(
            self._revision_confirmation_path(
                route_scope,
                local_resource_id,
                int(revision),
            ),
            None,
        )
        if not value:
            return None
        if content_hash and value.get("local_content_hash") != content_hash:
            return None
        return dict(value)

    def mark_needs_refresh(
        self,
        route_scope: str,
        local_resource_id: str,
        *,
        expected_generation: int,
        command_id: str,
        command_payload_hash: str,
    ) -> dict[str, Any]:
        """Atomically remove an asset from clean/default use after evidence loss."""

        self._validate_control_identity(route_scope, local_resource_id, command_id, command_payload_hash)
        with self.store.lock():
            self._require_active_asset(route_scope, local_resource_id)
            effect_path = self._control_effect_path(route_scope, local_resource_id, command_id)
            effect = self.store.read_json(effect_path, None)
            asset_path = self._asset_dir(route_scope, local_resource_id) / "asset.json"
            asset = model_from_dict(LocalGeneratedAsset, self.store.read_json(asset_path, {}))
            heads = self._read_heads_unlocked(route_scope, local_resource_id)
            if effect:
                if (
                    effect.get("command_payload_hash") != command_payload_hash
                    or effect.get("operation") != "mark_needs_refresh"
                ):
                    raise GeneratedAssetConflictError("generated_control_command_conflict")
                target_generation = int(effect["head_generation"])
                if heads.generation == int(expected_generation):
                    heads.generation = target_generation
                    heads.updated_at = now_iso()
                    self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
                elif heads.generation != target_generation:
                    raise GeneratedAssetConflictError("generated_needs_refresh_recovery_conflict")
            else:
                if heads.generation != int(expected_generation):
                    raise GeneratedAssetConflictError("generated_head_generation_conflict")
                effect = {
                    "command_id": command_id,
                    "command_payload_hash": command_payload_hash,
                    "operation": "mark_needs_refresh",
                    "local_resource_id": local_resource_id,
                    "head_generation": heads.generation + 1,
                    "state": "prepared",
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                self.store.write_json(effect_path, effect)
                heads.generation += 1
                heads.updated_at = now_iso()
                self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
            if asset.manifest.get("maintenance_state") != "needs_refresh":
                asset.manifest = {**asset.manifest, "maintenance_state": "needs_refresh"}
                asset.control_revision += 1
                asset.updated_at = now_iso()
                self.store.write_json(asset_path, asset)
            effect["state"] = "completed"
            effect["updated_at"] = now_iso()
            self.store.write_json(effect_path, effect)
            self._bump_catalog_state(route_scope, "maintenance_state_updated")
            return {
                "local_resource_id": local_resource_id,
                "maintenance_state": "needs_refresh",
                "head_generation": heads.generation,
            }

    def tombstone_asset(
        self,
        route_scope: str,
        local_resource_id: str,
        *,
        owner_user_id: str,
        exact_revision: int,
        exact_content_hash: str,
        expected_generation: int,
        expected_lifecycle_epoch: int,
        command_id: str,
        command_payload_hash: str,
    ) -> dict[str, Any]:
        """Fail closed before deleting any generated body.

        The fixed tombstone is written first.  A retry can therefore finish the
        control update after a crash without making the asset readable again.
        """

        self._validate_control_identity(route_scope, local_resource_id, command_id, command_payload_hash)
        with self.store.lock():
            asset_path = self._asset_dir(route_scope, local_resource_id) / "asset.json"
            value = self.store.read_json(asset_path, None)
            if not value:
                raise GeneratedAssetNotFoundError("generated_asset_not_found")
            asset = model_from_dict(LocalGeneratedAsset, value)
            if asset.owner_user_id != owner_user_id:
                raise GeneratedAssetConflictError("generated_asset_owner_conflict")
            heads = self._read_heads_unlocked(route_scope, local_resource_id)
            tombstone_path = self._tombstone_path(route_scope, local_resource_id)
            tombstone = self.store.read_json(tombstone_path, None)
            if tombstone:
                if (
                    tombstone.get("command_id") != command_id
                    or tombstone.get("command_payload_hash") != command_payload_hash
                ):
                    raise GeneratedAssetConflictError("generated_asset_already_tombstoned")
            else:
                if asset.manifest.get("lifecycle_status", "active") != "active":
                    raise GeneratedAssetConflictError("generated_asset_inactive")
                lifecycle_epoch = int(asset.manifest.get("lifecycle_epoch", 1) or 1)
                if lifecycle_epoch != int(expected_lifecycle_epoch):
                    raise GeneratedAssetConflictError("generated_lifecycle_epoch_conflict")
                if heads.generation != int(expected_generation):
                    raise GeneratedAssetConflictError("generated_head_generation_conflict")
                if (
                    heads.latest_local is None
                    or heads.latest_local.revision != int(exact_revision)
                    or heads.latest_local.content_hash != exact_content_hash
                ):
                    raise GeneratedAssetConflictError("generated_exact_revision_conflict")
                tombstone = {
                    "command_id": command_id,
                    "command_payload_hash": command_payload_hash,
                    "route_scope": route_scope,
                    "local_resource_id": local_resource_id,
                    "owner_user_id": owner_user_id,
                    "resource_type": asset.resource_type,
                    "exact_local_revision": int(exact_revision),
                    "exact_local_content_hash": exact_content_hash,
                    "expected_head_generation": int(expected_generation),
                    "expected_lifecycle_epoch": int(expected_lifecycle_epoch),
                    "lifecycle_status": "deleted_tombstone",
                    "lifecycle_epoch": lifecycle_epoch + 1,
                    "head_generation": heads.generation + 1,
                    "asset_control_revision": asset.control_revision + 1,
                    "state": "prepared",
                    "purge_state": "pending",
                    "created_at": now_iso(),
                    "updated_at": now_iso(),
                }
                self.store.write_json(tombstone_path, tombstone)

            asset.manifest = {
                "route_scope": route_scope,
                "resource_type": asset.resource_type,
                "lifecycle_status": "deleted_tombstone",
                "lifecycle_epoch": int(tombstone["lifecycle_epoch"]),
                "semantic_content_deleted": True,
                "tombstone_command_id": command_id,
            }
            asset.control_revision = int(tombstone["asset_control_revision"])
            asset.updated_at = now_iso()
            heads.latest_local = None
            heads.latest_local_confirmed = None
            heads.generation = int(tombstone["head_generation"])
            heads.updated_at = now_iso()
            self.store.write_json(asset_path, asset)
            self.store.write_json(self._heads_path(route_scope, local_resource_id), heads)
            tombstone["state"] = "committed"
            tombstone["updated_at"] = now_iso()
            self.store.write_json(tombstone_path, tombstone)
            self._bump_catalog_state(route_scope, "asset_tombstoned")
            return dict(tombstone)

    def purge_tombstoned_asset(
        self,
        route_scope: str,
        local_resource_id: str,
        *,
        command_id: str,
        command_payload_hash: str,
    ) -> dict[str, Any]:
        """Physically remove immutable bodies only after the fail-closed tombstone."""

        self._validate_control_identity(route_scope, local_resource_id, command_id, command_payload_hash)
        with self.store.lock():
            tombstone_path = self._tombstone_path(route_scope, local_resource_id)
            tombstone = self.store.read_json(tombstone_path, None)
            if not tombstone or tombstone.get("state") != "committed":
                raise GeneratedAssetConflictError("generated_purge_requires_committed_tombstone")
            if (
                tombstone.get("command_id") != command_id
                or tombstone.get("command_payload_hash") != command_payload_hash
            ):
                raise GeneratedAssetConflictError("generated_purge_command_conflict")
            if tombstone.get("purge_state") == "completed":
                return dict(tombstone.get("purge_result", {}))

            revisions_dir = self._asset_dir(route_scope, local_resource_id) / "revisions"
            target_names = list(tombstone.get("purge_targets", []))
            if not target_names:
                target_names = sorted(path.name for path in revisions_dir.glob("*") if path.is_file())
                tombstone["purge_targets"] = target_names
                tombstone["updated_at"] = now_iso()
                self.store.write_json(tombstone_path, tombstone)
            resolved_root = revisions_dir.resolve(strict=False)
            for name in target_names:
                target = (revisions_dir / name).resolve(strict=False)
                try:
                    target.relative_to(resolved_root)
                except ValueError as exc:
                    raise GeneratedAssetConflictError("generated_purge_target_outside_asset") from exc
                if target.is_file():
                    target.unlink()
            result = {
                "local_resource_id": local_resource_id,
                "purged_file_count": len(target_names),
                "purged_files_digest": sha256_text(json.dumps(target_names, separators=(",", ":"))),
                "completed_at": now_iso(),
            }
            tombstone["purge_state"] = "completed"
            tombstone["purge_result"] = result
            tombstone["updated_at"] = now_iso()
            self.store.write_json(tombstone_path, tombstone)
            self._bump_catalog_state(route_scope, "asset_purged")
            return result

    def find_assets_by_canonical_resource_id(
        self,
        route_scope: str,
        canonical_resource_id: str,
    ) -> list[LocalGeneratedAsset]:
        result: list[LocalGeneratedAsset] = []
        for asset in self.list_assets(route_scope):
            binding = self.get_canonical_binding(route_scope, asset.local_resource_id)
            if binding.canonical_resource_id == canonical_resource_id:
                result.append(asset)
        return result

    def get_canonical_binding(self, route_scope: str, local_resource_id: str) -> CanonicalBinding:
        self._require_asset(route_scope, local_resource_id)
        value = self.store.read_json(self._canonical_link_path(route_scope, local_resource_id), None)
        return (
            model_from_dict(CanonicalBinding, value)
            if value
            else CanonicalBinding(route_scope=route_scope, local_resource_id=local_resource_id)
        )

    def attach_canonical_base(
        self,
        route_scope: str,
        local_resource_id: str,
        resource_type: str,
        owner_user_id: str,
        *,
        canonical_resource_id: str,
        exact_canonical_revision: int,
        exact_canonical_content_hash: str,
        content: str,
        manifest: dict[str, Any],
        attachment_id: str,
    ) -> tuple[LocalGeneratedAsset, LocalGeneratedRevision, CanonicalBinding]:
        """Attach one authenticated canonical snapshot as a real local base.

        This is intentionally distinct from :meth:`apply_receipt_binding`: an
        exact owner read is not a Proposal receipt and must never manufacture
        proposal ids, receipt cursors, or engine outcomes.  Replaying the same
        attachment is idempotent; advancing the same canonical resource to a
        newer exact revision is allowed, while identity changes and revision
        regressions fail closed.
        """

        self._validate_identity(route_scope, local_resource_id)
        self._validate_identity("canonical_base", attachment_id)
        if not _SAFE_COMPONENT.fullmatch(canonical_resource_id or ""):
            raise ValueError("invalid_canonical_generated_resource_id")
        if int(exact_canonical_revision) < 1:
            raise ValueError("exact_canonical_revision_required")
        if sha256_text(content) != exact_canonical_content_hash:
            raise GeneratedAssetConflictError(
                "canonical_base_content_hash_conflict"
            )

        asset = self.create_asset(
            route_scope,
            resource_type,
            owner_user_id,
            local_resource_id=local_resource_id,
            manifest=manifest,
        )
        current_binding = self.get_canonical_binding(
            route_scope, local_resource_id
        )
        if (
            current_binding.canonical_resource_id
            and current_binding.canonical_resource_id != canonical_resource_id
        ):
            raise GeneratedAssetConflictError(
                "canonical_base_resource_binding_conflict"
            )
        if (
            current_binding.accepted_canonical_revision
            > int(exact_canonical_revision)
        ):
            raise GeneratedAssetConflictError(
                "canonical_base_revision_regression"
            )
        if (
            current_binding.accepted_canonical_revision
            == int(exact_canonical_revision)
            and current_binding.accepted_canonical_content_hash
            and current_binding.accepted_canonical_content_hash
            != exact_canonical_content_hash
        ):
            raise GeneratedAssetConflictError(
                "canonical_base_revision_hash_conflict"
            )

        current = self.read_local_head(route_scope, local_resource_id)
        if current is None or current.local_content_hash != exact_canonical_content_hash:
            current = self.append_local_revision(
                route_scope,
                local_resource_id,
                content,
                processing_unit_id=stable_id(
                    "canonical-base",
                    f"{attachment_id}:{canonical_resource_id}:"
                    f"{exact_canonical_revision}:{exact_canonical_content_hash}",
                ),
                expected_parent_revision=(
                    current.local_revision if current is not None else 0
                ),
                expected_parent_content_hash=(
                    current.local_content_hash if current is not None else ""
                ),
                governance_run_id=attachment_id,
                route_payload={
                    "manifest": dict(manifest),
                    "owner_action": "attach_canonical_base",
                    "canonical_base": {
                        "canonical_resource_id": canonical_resource_id,
                        "exact_canonical_revision": int(
                            exact_canonical_revision
                        ),
                        "exact_canonical_content_hash": (
                            exact_canonical_content_hash
                        ),
                    },
                },
            )

        current_asset = self.get_asset(route_scope, local_resource_id)
        if current_asset is None:
            raise GeneratedAssetNotFoundError("generated_asset_not_found")
        if current_asset.manifest != manifest:
            current_asset = self.update_manifest(
                route_scope,
                local_resource_id,
                manifest,
                expected_control_revision=current_asset.control_revision,
            )

        with self.store.lock():
            path = self._canonical_link_path(route_scope, local_resource_id)
            stored = self.store.read_json(path, None)
            latest = (
                model_from_dict(CanonicalBinding, stored)
                if stored
                else CanonicalBinding(
                    route_scope=route_scope,
                    local_resource_id=local_resource_id,
                )
            )
            if (
                latest.canonical_resource_id
                and latest.canonical_resource_id != canonical_resource_id
            ):
                raise GeneratedAssetConflictError(
                    "canonical_base_resource_binding_conflict"
                )
            if latest.accepted_canonical_revision > int(
                exact_canonical_revision
            ):
                raise GeneratedAssetConflictError(
                    "canonical_base_revision_regression"
                )
            if (
                latest.accepted_canonical_revision
                == int(exact_canonical_revision)
                and latest.accepted_canonical_content_hash
                and latest.accepted_canonical_content_hash
                != exact_canonical_content_hash
            ):
                raise GeneratedAssetConflictError(
                    "canonical_base_revision_hash_conflict"
                )
            binding = CanonicalBinding(
                route_scope=route_scope,
                local_resource_id=local_resource_id,
                binding_status="bound",
                canonical_resource_id=canonical_resource_id,
                accepted_canonical_revision=int(exact_canonical_revision),
                accepted_canonical_content_hash=exact_canonical_content_hash,
                binding_action="canonical_base_attached",
                proposal_id=latest.proposal_id,
                proposal_payload_hash=latest.proposal_payload_hash,
                receipt_cursor=latest.receipt_cursor,
                updated_at=now_iso(),
            )
            self.store.write_json(path, binding)
            self._bump_catalog_state(route_scope, "canonical_base_attached")
        return current_asset, current, binding

    def get_tombstone(self, route_scope: str, local_resource_id: str) -> dict[str, Any] | None:
        """Return the durable deletion control record without exposing repository paths."""

        self._validate_identity(route_scope, local_resource_id)
        value = self.store.read_json(self._tombstone_path(route_scope, local_resource_id), None)
        return dict(value) if value else None

    def apply_receipt_binding(
        self,
        local_resource_id: str,
        receipt: GeneratedProposalReceipt,
    ) -> CanonicalBinding:
        route_scope = receipt.route_scope
        if receipt.outcome not in {"completed", "review_required", "rejected"}:
            raise ValueError("generated_receipt_not_terminal")
        with self.store.lock():
            asset = self._require_active_asset(route_scope, local_resource_id)
            if (
                receipt.local_resource_id != local_resource_id
                or receipt.route_scope != asset.route_scope
                or not receipt.owner_user_id
                or receipt.owner_user_id != asset.owner_user_id
                or not receipt.origin_endpoint_id
                or receipt.local_revision < 1
                or re.fullmatch(
                    r"sha256:[0-9a-f]{64}", receipt.local_content_hash
                )
                is None
                or self._read_revision_unlocked(
                    route_scope,
                    local_resource_id,
                    receipt.local_revision,
                    receipt.local_content_hash,
                )
                is None
            ):
                raise GeneratedAssetConflictError(
                    "generated_receipt_local_asset_identity_mismatch"
                )
            path = self._canonical_link_path(route_scope, local_resource_id)
            current_value = self.store.read_json(path, None)
            current = (
                model_from_dict(CanonicalBinding, current_value)
                if current_value
                else CanonicalBinding(route_scope=route_scope, local_resource_id=local_resource_id)
            )
            if receipt.receipt_cursor and receipt.receipt_cursor < current.receipt_cursor:
                return current
            if (
                receipt.receipt_cursor == current.receipt_cursor
                and current.proposal_id
                and (
                    current.proposal_id != receipt.proposal_id
                    or current.proposal_payload_hash != receipt.proposal_payload_hash
                )
            ):
                raise GeneratedAssetConflictError("generated_binding_cursor_conflict")
            status = "bound" if receipt.canonical_resource_id and receipt.outcome == "completed" else receipt.outcome
            binding = CanonicalBinding(
                route_scope=route_scope,
                local_resource_id=local_resource_id,
                binding_status=status,
                canonical_resource_id=receipt.canonical_resource_id,
                accepted_canonical_revision=receipt.accepted_canonical_revision,
                accepted_canonical_content_hash=receipt.accepted_canonical_content_hash,
                binding_action=receipt.binding_action,
                proposal_id=receipt.proposal_id,
                proposal_payload_hash=receipt.proposal_payload_hash,
                receipt_cursor=receipt.receipt_cursor,
                updated_at=now_iso(),
            )
            self.store.write_json(path, binding)
            self._bump_catalog_state(route_scope, "receipt_binding_updated")
            return binding

    def reconcile_catalog_bindings(
        self,
        route_scope: str,
        canonical_resource_ids: set[str],
        *,
        reconciliation_high_watermark: int,
    ) -> list[str]:
        """Fail closed on bindings absent from one completed catalog snapshot."""

        cleared: list[str] = []
        with self.store.lock():
            for asset in self.list_assets(route_scope):
                path = self._canonical_link_path(route_scope, asset.local_resource_id)
                value = self.store.read_json(path, None)
                if not value:
                    continue
                binding = model_from_dict(CanonicalBinding, value)
                if (
                    not binding.canonical_resource_id
                    or binding.canonical_resource_id in canonical_resource_ids
                    or binding.receipt_cursor > int(reconciliation_high_watermark)
                ):
                    continue
                binding.binding_status = "withdrawn"
                binding.canonical_resource_id = ""
                binding.accepted_canonical_revision = 0
                binding.accepted_canonical_content_hash = ""
                binding.binding_action = "catalog_removed"
                binding.receipt_cursor = max(binding.receipt_cursor, int(reconciliation_high_watermark))
                binding.updated_at = now_iso()
                self.store.write_json(path, binding)
                cleared.append(asset.local_resource_id)
            if cleared:
                self._bump_catalog_state(route_scope, "catalog_binding_reconciled")
        return cleared

    def _read_revision_unlocked(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
        expected_hash: str = "",
    ) -> LocalGeneratedRevision | None:
        metadata = self.store.read_json(
            self._revision_metadata_path(route_scope, local_resource_id, revision),
            None,
        )
        if not metadata:
            return None
        content_hash = str(metadata.get("local_content_hash", ""))
        if expected_hash and expected_hash != content_hash:
            return None
        content = self.store.read_text(
            self._revision_body_path(route_scope, local_resource_id, revision, content_hash),
            "",
        )
        if not content or sha256_text(content) != content_hash:
            return None
        return model_from_dict(LocalGeneratedRevision, {**metadata, "content": content})

    def _read_heads_unlocked(self, route_scope: str, local_resource_id: str) -> LocalGeneratedHeads:
        value = self.store.read_json(self._heads_path(route_scope, local_resource_id), None)
        return (
            model_from_dict(LocalGeneratedHeads, value)
            if value
            else LocalGeneratedHeads(route_scope=route_scope, local_resource_id=local_resource_id)
        )

    def _require_asset(self, route_scope: str, local_resource_id: str) -> LocalGeneratedAsset:
        asset = self.get_asset(route_scope, local_resource_id)
        if asset is None:
            raise GeneratedAssetNotFoundError("generated_asset_not_found")
        return asset

    def _require_active_asset(self, route_scope: str, local_resource_id: str) -> LocalGeneratedAsset:
        asset = self._require_asset(route_scope, local_resource_id)
        self._reject_tombstoned_asset(route_scope, local_resource_id)
        if asset.manifest.get("lifecycle_status", "active") != "active":
            raise GeneratedAssetConflictError("generated_asset_inactive")
        return asset

    def _reject_tombstoned_asset(self, route_scope: str, local_resource_id: str) -> None:
        tombstone = self.store.read_json(self._tombstone_path(route_scope, local_resource_id), None)
        if tombstone and tombstone.get("lifecycle_status") == "deleted_tombstone":
            raise GeneratedAssetConflictError("generated_asset_deleted_tombstone")

    def _asset_dir(self, route_scope: str, local_resource_id: str) -> Path:
        self._validate_identity(route_scope, local_resource_id)
        return self.root / route_scope / local_resource_id

    def _catalog_state_path(self, route_scope: str) -> Path:
        if not _SAFE_COMPONENT.fullmatch(route_scope or ""):
            raise ValueError("invalid_generated_route_scope")
        return self.root / route_scope / "catalog-state.json"

    def _bump_catalog_state(self, route_scope: str, reason: str) -> None:
        path = self._catalog_state_path(route_scope)
        current = self.store.read_json(path, {})
        self.store.write_json(
            path,
            {
                "schema_version": "local_generated_catalog_state.v1",
                "route_scope": route_scope,
                "generation": int(current.get("generation", 0) or 0) + 1,
                "reason": str(reason),
                "updated_at": now_iso(),
            },
        )

    def _heads_path(self, route_scope: str, local_resource_id: str) -> Path:
        return self._asset_dir(route_scope, local_resource_id) / "heads.json"

    def _canonical_link_path(self, route_scope: str, local_resource_id: str) -> Path:
        return self._asset_dir(route_scope, local_resource_id) / "canonical-link.json"

    def _tombstone_path(self, route_scope: str, local_resource_id: str) -> Path:
        return self._asset_dir(route_scope, local_resource_id) / "tombstone.json"

    def _control_effect_path(self, route_scope: str, local_resource_id: str, command_id: str) -> Path:
        return self._asset_dir(route_scope, local_resource_id) / "control-effects" / f"{command_id}.json"

    def _processing_unit_path(self, route_scope: str, processing_unit_id: str) -> Path:
        return self.root / route_scope / "processing-units" / f"{processing_unit_id}.json"

    def _revision_metadata_path(self, route_scope: str, local_resource_id: str, revision: int) -> Path:
        return self._asset_dir(route_scope, local_resource_id) / "revisions" / f"{revision}.json"

    def _revision_confirmation_path(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
    ) -> Path:
        return (
            self._asset_dir(route_scope, local_resource_id)
            / "revision-confirmations"
            / f"{revision}.json"
        )

    def _revision_body_path(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
        content_hash: str,
    ) -> Path:
        digest_token = content_hash.removeprefix("sha256:")
        if not re.fullmatch(r"[0-9a-f]{64}", digest_token):
            raise ValueError("invalid_generated_content_hash")
        return self._asset_dir(route_scope, local_resource_id) / "revisions" / f"{revision}-{digest_token}.md"

    def _validate_identity(self, route_scope: str, local_resource_id: str) -> None:
        if not _SAFE_COMPONENT.fullmatch(route_scope or ""):
            raise ValueError("invalid_generated_route_scope")
        if not _SAFE_COMPONENT.fullmatch(local_resource_id or ""):
            raise ValueError("invalid_local_generated_resource_id")

    def _validate_control_identity(
        self,
        route_scope: str,
        local_resource_id: str,
        command_id: str,
        command_payload_hash: str,
    ) -> None:
        self._validate_identity(route_scope, local_resource_id)
        if not _SAFE_COMPONENT.fullmatch(command_id or ""):
            raise ValueError("invalid_generated_control_command_id")
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", command_payload_hash or ""):
            raise ValueError("invalid_generated_control_command_hash")

    def _write_immutable_text(self, path: Path, value: str) -> None:
        if path.exists():
            if self.store.read_text(path, "") != value:
                raise GeneratedAssetConflictError("immutable_generated_body_conflict")
            return
        self.store.write_text(path, value)

    def _write_immutable_json(self, path: Path, value: dict[str, Any]) -> None:
        if path.exists():
            if self.store.read_json(path, None) != value:
                raise GeneratedAssetConflictError("immutable_generated_metadata_conflict")
            return
        self.store.write_json(path, value)

    def _record_revision_confirmation_unlocked(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
        content_hash: str,
        command_id: str,
    ) -> dict[str, Any]:
        path = self._revision_confirmation_path(
            route_scope,
            local_resource_id,
            revision,
        )
        existing = self.store.read_json(path, None)
        if existing:
            if (
                existing.get("route_scope") != route_scope
                or existing.get("local_resource_id") != local_resource_id
                or int(existing.get("local_revision", 0) or 0) != revision
                or existing.get("local_content_hash") != content_hash
                or existing.get("confirmation_state") != "owner_confirmed"
            ):
                raise GeneratedAssetConflictError(
                    "generated_revision_confirmation_conflict"
                )
            return dict(existing)
        value = {
            "schema_version": "generated-local-revision-confirmation.v1",
            "route_scope": route_scope,
            "local_resource_id": local_resource_id,
            "local_revision": revision,
            "local_content_hash": content_hash,
            "confirmation_state": "owner_confirmed",
            "first_command_id": command_id,
            "confirmed_at": now_iso(),
        }
        self._write_immutable_json(path, value)
        return value

    def _require_revision_confirmation_unlocked(
        self,
        route_scope: str,
        local_resource_id: str,
        revision: int,
        content_hash: str,
    ) -> dict[str, Any]:
        value = self.get_local_revision_confirmation(
            route_scope,
            local_resource_id,
            revision,
            content_hash,
        )
        if value is None:
            raise GeneratedAssetConflictError(
                "generated_revision_confirmation_missing"
            )
        return value
