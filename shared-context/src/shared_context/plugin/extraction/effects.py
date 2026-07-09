from __future__ import annotations

from typing import Any

from ...contracts.models import ResourceManifest
from ...contracts.utils import now_iso, stable_id, to_plain
from ..state import LocalState, manifest_from_dict
from .models import AppliedEffects, ContextEffect


class EffectApplier:
    def __init__(self, state: LocalState):
        self.state = state
        self.paths = state.paths

    def apply(self, effects: list[ContextEffect]) -> AppliedEffects:
        applied = AppliedEffects()
        for effect in effects:
            applied.effect_counts[effect.effect_type] = applied.effect_counts.get(effect.effect_type, 0) + 1
            if effect.effect_type == "UpsertLocalResourceManifest":
                resource = resource_from_payload(effect.payload.get("resource"))
                self.state.upsert_resource(resource)
                applied.resource_ids.append(resource.resource_id)
            elif effect.effect_type == "AllowOwnerReadThrough":
                self.state.allow_owner_read_through(str(effect.payload.get("resource_id", "")))
            elif effect.effect_type == "AppendRouteHint":
                if self._append_route_hint(effect.payload.get("hint", {})):
                    applied.route_hint_count += 1
            elif effect.effect_type == "AppendReviewHint":
                if self._append_review_hint(effect.payload.get("hint", {})):
                    applied.review_hint_count += 1
            elif effect.effect_type == "QueueCentralManifestPublish":
                if self._queue_central_publish(effect.payload):
                    resource_id = str(effect.payload.get("resource_id", ""))
                    if resource_id:
                        applied.central_publish_resource_ids.append(resource_id)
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
                self.state.store.append_jsonl(self.paths.logs / "extraction-events.jsonl", with_time(effect.payload))
                applied.event_log_count += 1
        applied.resource_ids = sorted(set(applied.resource_ids))
        applied.central_publish_resource_ids = sorted(set(applied.central_publish_resource_ids))
        return applied

    def _append_route_hint(self, hint: dict[str, Any]) -> bool:
        path = self.paths.queue / "route-hints" / "project_context_assets.jsonl"
        hint_id = str(hint.get("hint_id", ""))
        if hint_id and path.exists() and hint_id in path.read_text(encoding="utf-8"):
            return False
        self.state.store.append_jsonl(path, with_time(hint))
        return True

    def _append_review_hint(self, hint: dict[str, Any]) -> bool:
        path = self.paths.queue / "review-hints" / "project_context_assets.jsonl"
        hint_id = str(hint.get("hint_id", ""))
        if hint_id and path.exists() and hint_id in path.read_text(encoding="utf-8"):
            return False
        self.state.store.append_jsonl(path, with_time(hint))
        return True

    def _queue_central_publish(self, payload: dict[str, Any]) -> bool:
        path = self.paths.queue / "central-publish" / "project_context_assets.jsonl"
        resource_id = str(payload.get("resource_id", ""))
        if not resource_id:
            return False
        if path.exists() and resource_id in path.read_text(encoding="utf-8"):
            return False
        self.state.store.append_jsonl(path, with_time(payload))
        return True

    def _upsert_workspace_hint(self, hint: dict[str, Any]) -> None:
        data = self.state.store.read_json(self.paths.cache / "indexes" / "workspace-match-hints.json", {"hints": []})
        workspace_id = hint.get("workspace_id", "")
        hints = [item for item in data.get("hints", []) if item.get("workspace_id") != workspace_id]
        hints.append(with_time(hint))
        self.state.store.write_json(self.paths.cache / "indexes" / "workspace-match-hints.json", {"hints": hints})

    def _write_negative_cache(self, payload: dict[str, Any]) -> None:
        path = self.paths.cache / "negative_cache.json"
        data = self.state.store.read_json(path, {"items": []})
        cache_key = payload.get("cache_key", "")
        items = [item for item in data.get("items", []) if item.get("cache_key") != cache_key]
        items.append(with_time(payload))
        self.state.store.write_json(path, {"items": items})

    def _upsert_source_fingerprint(self, payload: dict[str, Any]) -> None:
        path = self.paths.cache / "hashes" / "source_fingerprints.json"
        data = self.state.store.read_json(path, {"items": {}})
        items = dict(data.get("items", {}))
        source_key = str(payload.get("source_key") or stable_id("src", str(payload.get("source_display", ""))))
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
        self.state.store.write_json(path, {"updated_at": now_iso(), "items": items})

    def _update_runtime(self, path, payload: dict[str, Any]) -> None:
        data = self.state.store.read_json(path, {})
        key = str(payload.get("runtime_key", "default"))
        entry = dict(data.get(key, {}))
        entry.update({key_name: value for key_name, value in payload.items() if key_name != "runtime_key"})
        entry["bucket_count"] = int(entry.get("bucket_count", 0)) + 1
        entry["updated_at"] = now_iso()
        data[key] = entry
        self.state.store.write_json(path, data)


def resource_from_payload(value: Any) -> ResourceManifest:
    if isinstance(value, ResourceManifest):
        return value
    return manifest_from_dict(to_plain(value))


def with_time(payload: dict[str, Any]) -> dict[str, Any]:
    result = dict(to_plain(payload))
    result.setdefault("created_at", now_iso())
    result["updated_at"] = now_iso()
    return result
