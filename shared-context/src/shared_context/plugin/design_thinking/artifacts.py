from __future__ import annotations

from pathlib import Path
from typing import Any

from ...contracts.models import Identity, LocalPolicies, ResourceManifest, WorkspaceRecord
from ...contracts.utils import now_iso, stable_id
from ..artifact_inbox import ArtifactInbox
from ..plugin_llm import LocalExtractionHints
from ..source_reader import LocalSourceReader, contains_secret, read_text_limited, title_for_path
from ..state import LocalState
from .llm import (
    DESIGN_DOMAIN_OBJECT_KINDS,
    DESIGN_DOMAINS,
    DESIGN_OBJECT_KINDS,
    DESIGN_OBJECT_LEVELS,
    DESIGN_STANDALONE_VALUES,
    DesignThinkingLLMError,
    design_artifact_batch_json,
    normalize_design_object_key,
    repair_design_artifact_json,
)


DOCUMENT_ROLES = {"current_spec", "subsystem_spec", "implementation_plan", "decision_record", "unknown"}
LIFECYCLE_STATES = {"current", "candidate", "superseded", "unknown"}


class DesignArtifactIndexer:
    def __init__(
        self,
        state: LocalState,
        inbox: ArtifactInbox | None = None,
        batch_size: int = 8,
    ):
        self.state = state
        self.inbox = inbox or ArtifactInbox(state)
        self.batch_size = max(1, min(50, int(batch_size or 8)))
        self.negative_cache_path = state.paths.cache / "design-thinking" / "artifact-negative-cache.json"

    def process_pending(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> dict[str, Any]:
        if not policies.artifact_index_enabled:
            return {
                "status": "skipped",
                "reason": "artifact_index_disabled",
                "processed": [],
                "resource_ids": [],
                "publish_resource_ids": [],
                "revoke_resource_ids": [],
            }
        processed: list[dict[str, Any]] = []
        publish_ids: list[str] = []
        revoke_ids: list[str] = []
        observations = self.inbox.claim(workspace.workspace_id, self.batch_size)
        precomputed: dict[str, dict[str, Any]] = {}
        classification_errors: dict[str, str] = {}
        batch_error = ""
        if observations:
            try:
                precomputed, classification_errors = self._batch_classifications(observations, workspace, policies)
            except DesignThinkingLLMError as exc:
                batch_error = str(exc)
            except Exception as exc:
                batch_error = f"{type(exc).__name__}:{exc}"
        for observation in observations:
            observation_id = str(observation.get("observation_id", ""))
            needs_classification = bool(observation.get("file_exists")) and observation.get("change_kind") != "deleted"
            item_error = classification_errors.get(observation_id, "")
            if item_error and needs_classification:
                self.inbox.retry(observation, item_error)
                processed.append({"observation_id": observation_id, "status": "retryable", "reason": item_error})
                continue
            if batch_error and needs_classification and observation_id not in precomputed:
                self.inbox.retry(observation, batch_error)
                processed.append({"observation_id": observation_id, "status": "retryable", "reason": batch_error})
                continue
            try:
                result = self._process_one(
                    observation,
                    identity,
                    workspace,
                    policies,
                    classification_override=precomputed.get(observation_id),
                )
                self.inbox.complete(observation, result)
                processed.append({"observation_id": observation["observation_id"], **result})
                if result.get("publish") and result.get("resource_id"):
                    publish_ids.append(str(result["resource_id"]))
                if result.get("revoked") and result.get("resource_id"):
                    revoke_ids.append(str(result["resource_id"]))
            except DesignThinkingLLMError as exc:
                self.inbox.retry(observation, str(exc))
                processed.append(
                    {
                        "observation_id": observation.get("observation_id", ""),
                        "status": "retryable",
                        "reason": str(exc),
                    }
                )
            except Exception as exc:
                reason = f"{type(exc).__name__}:{exc}"
                self.inbox.retry(observation, reason)
                processed.append(
                    {
                        "observation_id": observation.get("observation_id", ""),
                        "status": "retryable",
                        "reason": reason,
                    }
                )
        return {
            "status": "ok",
            "processed": processed,
            "resource_ids": sorted({str(item.get("resource_id")) for item in processed if item.get("resource_id")}),
            "publish_resource_ids": sorted(set(publish_ids)),
            "revoke_resource_ids": sorted(set(revoke_ids)),
            "pending_count": self.inbox.pending_count(workspace.workspace_id),
            "classification_mode": "batched_parent_grouping",
        }

    def _batch_classifications(
        self,
        observations: list[dict[str, Any]],
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        prepared: list[dict[str, Any]] = []
        precomputed: dict[str, dict[str, Any]] = {}
        classification_errors: dict[str, str] = {}
        root = Path(workspace.root_path).resolve()
        for observation in observations:
            observation_id = str(observation.get("observation_id", ""))
            if not observation.get("file_exists") or observation.get("change_kind") == "deleted":
                continue
            relative = str(observation.get("relative_path", ""))
            path = (root / Path(relative)).resolve()
            if not path.is_file():
                continue
            text = read_text_limited(path, min(max(32768, policies.max_read_bytes), 262144))
            if contains_secret(text):
                precomputed[observation_id] = {
                    "is_design_artifact": False,
                    "artifact_disposition": "reject",
                    "reason": "document_contains_secret_like_material",
                    "confidence": 1.0,
                    "classification_status": "security_rejected",
                }
                continue
            prepared.append(
                {
                    "observation_id": observation_id,
                    "relative_path": relative,
                    "title": title_for_path(path, text),
                    "text_excerpt": text[:16000],
                }
            )
        if not prepared:
            return precomputed, classification_errors
        known_parents = []
        for resource in self.state.list_resources():
            metadata = resource.source.metadata
            if (
                resource.status == "revoked"
                or metadata.get("route_scope") != "design_thinking"
                or metadata.get("governed_scope_id") != workspace.workspace_id
                or metadata.get("binding_status") != "bound"
            ):
                continue
            known_parents.append(
                {
                    "resource_id": resource.resource_id,
                    "resource_type": resource.resource_type,
                    "design_domain": metadata.get("design_domain", ""),
                    "object_level": metadata.get("object_level", ""),
                    "design_object_key": metadata.get("design_object_key", ""),
                    "canonical_name": metadata.get("canonical_name", resource.title),
                    "aliases": metadata.get("object_aliases", []),
                }
            )
        raw = design_artifact_batch_json(
            {
                "workspace": {"workspace_id": workspace.workspace_id, "display_name": workspace.display_name},
                "known_parent_objects": known_parents[:30],
                "documents": prepared,
                "source_is_agent_modified_file": True,
                "allowed_suffixes": [".md", ".mdc"],
            }
        )
        results = raw.get("results", [])
        if not isinstance(results, list):
            raise DesignThinkingLLMError("design_artifact_batch_results_required")
        expected = {item["observation_id"] for item in prepared}
        prepared_by_id = {item["observation_id"]: item for item in prepared}
        seen: set[str] = set()
        for item in results:
            if not isinstance(item, dict):
                continue
            observation_id = str(item.get("observation_id", ""))
            if observation_id not in expected:
                continue
            if observation_id in seen:
                precomputed.pop(observation_id, None)
                classification_errors[observation_id] = "design_artifact_batch_observation_mismatch"
                continue
            seen.add(observation_id)
            try:
                precomputed[observation_id] = validate_artifact_classification(item)
            except DesignThinkingLLMError as exc:
                repair_payload = {
                    "workspace": {"workspace_id": workspace.workspace_id, "display_name": workspace.display_name},
                    **prepared_by_id[observation_id],
                    "previous_invalid_result": item,
                    "validation_error": str(exc),
                    "repair_instruction": "修正 schema/domain/kind/object_level/parent 组合后重新输出该文档分类；不要复用无效字段组合。",
                    "known_parent_objects": known_parents[:30],
                    "source_is_agent_modified_file": True,
                    "allowed_suffixes": [".md", ".mdc"],
                }
                try:
                    repaired = repair_design_artifact_json(repair_payload)
                    precomputed[observation_id] = validate_artifact_classification(repaired)
                except DesignThinkingLLMError as repair_exc:
                    classification_errors[observation_id] = str(repair_exc)
                except Exception as repair_exc:
                    classification_errors[observation_id] = f"{type(repair_exc).__name__}:{repair_exc}"
        for observation_id in expected - seen:
            classification_errors[observation_id] = "design_artifact_batch_incomplete"
        return precomputed, classification_errors

    def _process_one(
        self,
        observation: dict[str, Any],
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        classification_override: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        relative = str(observation.get("relative_path", ""))
        path = (Path(workspace.root_path).resolve() / Path(relative)).resolve()
        if not path.is_file() or observation.get("change_kind") == "deleted":
            deactivate_artifact_member(self.state, workspace.workspace_id, relative)
            existing = find_design_artifact(self.state, workspace.workspace_id, relative)
            if existing is None:
                return {"status": "ok", "reason": "deleted_artifact_not_indexed", "revoked": False}
            existing.status = "revoked"
            existing.access.publish_state = "revoked"
            existing.source.locator = ""
            existing.source.metadata["tombstone"] = True
            existing.source.metadata["lifecycle_state"] = "superseded"
            existing.source.metadata["deleted_at"] = str(observation.get("observed_at") or now_iso())
            existing.source.metadata["central_revoke_status"] = (
                "pending" if policies.upload_enabled and policies.team_broker_enabled else "local_only"
            )
            existing.updated_at = now_iso()
            self.state.upsert_resource(existing)
            return {
                "status": "ok",
                "resource_id": existing.resource_id,
                "resource_type": existing.resource_type,
                "content_hash": existing.source.last_known_hash,
                "revoked": True,
            }

        text = read_text_limited(path, min(max(32768, policies.max_read_bytes), 262144))
        if classification_override is None:
            raise DesignThinkingLLMError("design_artifact_batch_classification_missing")
        classification = classification_override
        if classification.get("artifact_disposition") == "parent_member":
            self._record_member(relative, classification, observation, workspace)
            self._record_negative(relative, classification, observation)
            existing = find_design_artifact(self.state, workspace.workspace_id, relative)
            revoked = False
            resource_id = ""
            if existing is not None:
                existing.status = "revoked"
                existing.access.publish_state = "revoked"
                existing.source.metadata["tombstone"] = True
                existing.source.metadata["lifecycle_state"] = "superseded"
                existing.source.metadata["central_revoke_status"] = (
                    "pending" if policies.upload_enabled and policies.team_broker_enabled else "local_only"
                )
                self.state.upsert_resource(existing)
                revoked = True
                resource_id = existing.resource_id
            return {
                "status": "ok",
                "reason": "child_artifact_attached_to_parent",
                "resource_id": resource_id,
                "revoked": revoked,
                "publish": False,
                "artifact_member": True,
                "parent_object_key": classification.get("parent_object_key", ""),
                "classification": compact_classification(classification),
            }
        if not classification.get("is_design_artifact"):
            self._record_negative(relative, classification, observation)
            existing = find_design_artifact(self.state, workspace.workspace_id, relative)
            if existing is not None:
                existing.status = "revoked"
                existing.access.publish_state = "revoked"
                existing.source.metadata["tombstone"] = True
                existing.source.metadata["lifecycle_state"] = "superseded"
                existing.source.metadata["rejected_at"] = now_iso()
                existing.source.metadata["central_revoke_status"] = (
                    "pending" if policies.upload_enabled and policies.team_broker_enabled else "local_only"
                )
                self.state.upsert_resource(existing)
                return {
                    "status": "ok",
                    "reason": "not_persistent_design_artifact",
                    "resource_id": existing.resource_id,
                    "resource_type": existing.resource_type,
                    "content_hash": existing.source.last_known_hash,
                    "revoked": True,
                    "classification": compact_classification(classification),
                }
            return {
                "status": "ok",
                "reason": "not_persistent_design_artifact",
                "revoked": False,
                "classification": compact_classification(classification),
            }

        summary = str(classification["summary"])[:12000]
        tags = dedupe_strings(["design-artifact", *classification.get("tags", []), *classification.get("module_terms", [])], 20)
        intents = dedupe_strings(["当前方案", *classification.get("intents", [])], 12)
        hints = LocalExtractionHints(
            summary=summary,
            tags=tags,
            intents=intents,
            examples=dedupe_strings(classification.get("examples", []), 3),
            project_context_role="project_specific_adaptation",
            project_binding_evidence=[f"agent_modified_artifact:{relative}"],
            status=str(classification.get("classification_status", "design_artifact_classified")),
            source="design_artifact_classifier",
            reason=str(classification.get("reason", ""))[:500],
        )
        reader = LocalSourceReader(policies)
        resource = reader.manifest_for_file(
            path,
            Path(workspace.root_path),
            identity,
            workspace,
            space="workspace",
            explicit_artifact=True,
            resource_type_override="design_artifact",
            local_hints=hints,
        )
        existing = self.state.find_resource(resource.resource_id)
        metadata = resource.source.metadata
        artifact_members = self._members_for_parent(workspace.workspace_id, classification["design_object_key"])
        metadata.update(
            {
                "route_scope": "design_thinking",
                "artifact_role": "current_design_source",
                "design_domain": classification["design_domain"],
                "object_kind": classification["object_kind"],
                "object_level": classification["object_level"],
                "standalone_value": classification["standalone_value"],
                "parent_object_key": classification.get("parent_object_key", ""),
                "design_object_key": classification["design_object_key"],
                "canonical_name": classification["canonical_name"],
                "object_aliases": classification.get("object_aliases", []),
                "covered_object_keys": classification.get("covered_object_keys", []),
                "artifact_members": artifact_members,
                "module_terms": classification.get("module_terms", []),
                "document_role": classification.get("document_role", "unknown"),
                "lifecycle_state": classification.get("lifecycle_state", "unknown"),
                "governed_scope_type": "project",
                "governed_scope_id": workspace.workspace_id,
                "scope_relation": "current_scope",
                "binding_status": "bound",
                "binding_basis": ["governed_artifact"],
                "binding_evidence_refs": [f"artifact:{relative}"],
                "agent_name": str(observation.get("agent_name", "unknown")),
                "agent_provenance": str(observation.get("provenance", "")),
                "agent_observed_at": str(observation.get("observed_at", "")),
                "artifact_coverage": str(observation.get("coverage", "")),
                "change_kind": str(observation.get("change_kind", "unknown")),
                "classification_status": str(classification.get("classification_status", "")),
                "classification_reason": str(classification.get("reason", ""))[:500],
                "tombstone": False,
                "does_not_upload_raw_text": True,
                "manifest_only_publish": True,
            }
        )
        resource.content_index.summary = summary
        resource.content_index.tags = tags
        resource.content_index.intents = intents
        resource.content_index.examples = dedupe_strings(
            [
                *classification.get("examples", []),
                f"当前 {classification['canonical_name']} 的实际方案是什么？",
            ],
            4,
        )
        resource.quality.confidence = float(classification.get("confidence", 0.0))
        resource.quality.review_state = "auto"
        resource.created_at = existing.created_at if existing else resource.created_at
        resource.updated_at = now_iso()
        self.state.upsert_resource(resource)
        return {
            "status": "ok",
            "resource_id": resource.resource_id,
            "resource_type": resource.resource_type,
            "content_hash": resource.source.last_known_hash,
            "publish": True,
            "revoked": False,
            "classification": compact_classification(classification),
        }

    def _record_member(
        self,
        relative: str,
        classification: dict[str, Any],
        observation: dict[str, Any],
        workspace: WorkspaceRecord,
    ) -> None:
        path = self.state.paths.runtime_design_thinking / "artifact-members.json"
        data = self.state.store.read_json(path, {"schema_version": "design_artifact_members.v1", "members": {}})
        members = dict(data.get("members", {}))
        member_id = stable_member_id(workspace.workspace_id, relative)
        members[member_id] = {
            "member_id": member_id,
            "workspace_id": workspace.workspace_id,
            "relative_path": relative,
            "content_hash": str(observation.get("observed_content_hash", "")),
            "title": classification.get("canonical_name", ""),
            "summary": classification.get("summary", ""),
            "design_domain": classification.get("design_domain", ""),
            "object_kind": classification.get("object_kind", ""),
            "design_object_key": classification.get("design_object_key", ""),
            "canonical_name": classification.get("canonical_name", ""),
            "parent_object_key": classification.get("parent_object_key", ""),
            "parent_canonical_name": classification.get("parent_canonical_name", ""),
            "module_terms": classification.get("module_terms", []),
            "document_role": classification.get("document_role", "unknown"),
            "lifecycle_state": classification.get("lifecycle_state", "unknown"),
            "status": "active",
            "updated_at": now_iso(),
            "raw_file_content_stored": False,
            "absolute_path_stored": False,
        }
        self.state.store.write_json(
            path,
            {"schema_version": "design_artifact_members.v1", "updated_at": now_iso(), "members": members},
        )
        for resource in self.state.list_resources():
            if (
                resource.resource_type != "design_artifact"
                or resource.workspace_id != workspace.workspace_id
                or resource.status == "revoked"
                or resource.source.metadata.get("design_object_key") != classification.get("parent_object_key")
            ):
                continue
            resource.source.metadata["artifact_members"] = self._members_for_parent(
                workspace.workspace_id,
                str(classification.get("parent_object_key", "")),
            )
            resource.source.metadata["route_auto_publish_status"] = "pending"
            resource.updated_at = now_iso()
            self.state.upsert_resource(resource)

    def _members_for_parent(self, workspace_id: str, parent_object_key: str) -> list[dict[str, Any]]:
        data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "artifact-members.json",
            {"members": {}},
        )
        result = []
        for member in data.get("members", {}).values():
            if (
                member.get("workspace_id") != workspace_id
                or member.get("status") != "active"
                or member.get("parent_object_key") != parent_object_key
            ):
                continue
            result.append(
                {
                    "relative_path": member.get("relative_path", ""),
                    "content_hash": member.get("content_hash", ""),
                    "title": member.get("title", ""),
                    "document_role": member.get("document_role", "unknown"),
                    "module_terms": member.get("module_terms", []),
                }
            )
        return sorted(result, key=lambda item: str(item.get("relative_path", "")))[:100]

    def _record_negative(
        self,
        relative: str,
        classification: dict[str, Any],
        observation: dict[str, Any],
    ) -> None:
        data = self.state.store.read_json(self.negative_cache_path, {"items": {}})
        items = dict(data.get("items", {}))
        key = str(observation.get("observation_id", relative))
        items[key] = {
            "relative_path": relative,
            "source_fingerprint": str(observation.get("source_fingerprint", "")),
            "reason": str(classification.get("reason", "not_design_artifact"))[:500],
            "confidence": float(classification.get("confidence", 0.0)),
            "updated_at": now_iso(),
            "raw_file_content_stored": False,
        }
        self.state.store.write_json(self.negative_cache_path, {"updated_at": now_iso(), "items": items})


def validate_artifact_classification(raw: dict[str, Any]) -> dict[str, Any]:
    disposition = str(raw.get("artifact_disposition", "")).strip()
    if disposition not in {"standalone_resource", "parent_member", "reject"}:
        raise DesignThinkingLLMError("design_artifact_disposition_invalid")
    if disposition == "reject":
        return {
            "is_design_artifact": False,
            "artifact_disposition": "reject",
            "reason": str(raw.get("reason") or "llm_rejected_non_design_artifact")[:500],
            "confidence": bounded_float(raw.get("confidence")),
            "classification_status": "llm_rejected",
        }
    domain = str(raw.get("design_domain", "")).strip()
    kind = str(raw.get("object_kind", "")).strip()
    object_key = normalize_design_object_key(raw.get("design_object_key"))
    object_level = str(raw.get("object_level", "")).strip()
    standalone_value = str(raw.get("standalone_value", "")).strip()
    parent_object_key = normalize_design_object_key(raw.get("parent_object_key"))
    parent_canonical_name = clean_string(raw.get("parent_canonical_name"))[:300]
    canonical_name = clean_string(raw.get("canonical_name"))[:300]
    summary = clean_multiline(raw.get("summary"))[:12000]
    if domain not in DESIGN_DOMAINS or kind not in DESIGN_OBJECT_KINDS or kind not in DESIGN_DOMAIN_OBJECT_KINDS[domain]:
        raise DesignThinkingLLMError("design_artifact_domain_or_kind_invalid")
    if not object_key or not canonical_name or not summary:
        raise DesignThinkingLLMError("design_artifact_identity_and_summary_required")
    if object_level not in DESIGN_OBJECT_LEVELS:
        raise DesignThinkingLLMError("design_artifact_object_level_invalid")
    if standalone_value not in DESIGN_STANDALONE_VALUES:
        raise DesignThinkingLLMError("design_artifact_standalone_value_invalid")
    if disposition == "standalone_resource" and (object_level == "child_detail" or standalone_value != "high"):
        raise DesignThinkingLLMError("design_artifact_standalone_value_required")
    if disposition == "parent_member" and (
        object_level != "child_detail"
        or standalone_value != "insufficient"
        or not parent_object_key
        or not parent_canonical_name
    ):
        raise DesignThinkingLLMError("design_artifact_parent_required")
    role = str(raw.get("document_role", "unknown"))
    lifecycle = str(raw.get("lifecycle_state", "unknown"))
    scope_relation = str(raw.get("scope_relation", ""))
    if scope_relation in {"cross_scope", "unspecified"}:
        return {
            "is_design_artifact": False,
            "artifact_disposition": "reject",
            "reason": "artifact_explicitly_cross_scope_not_bound_to_current_workspace",
            "confidence": bounded_float(raw.get("confidence")),
            "classification_status": "llm_cross_scope_rejected",
        }
    if scope_relation != "current_scope":
        raise DesignThinkingLLMError("design_artifact_scope_relation_invalid")
    return {
        "is_design_artifact": disposition == "standalone_resource",
        "artifact_disposition": disposition,
        "reason": clean_string(raw.get("reason"))[:500],
        "confidence": bounded_float(raw.get("confidence")),
        "design_domain": domain,
        "object_kind": kind,
        "object_level": object_level,
        "standalone_value": standalone_value,
        "parent_object_key": parent_object_key,
        "parent_canonical_name": parent_canonical_name,
        "design_object_key": object_key,
        "canonical_name": canonical_name,
        "object_aliases": dedupe_strings(raw.get("object_aliases", []), 20),
        "covered_object_keys": dedupe_strings(
            [normalize_design_object_key(value) for value in list_value(raw.get("covered_object_keys"))],
            20,
        ),
        "summary": summary,
        "module_terms": dedupe_strings(raw.get("module_terms", []), 30),
        "tags": dedupe_strings(raw.get("tags", []), 20),
        "intents": dedupe_strings(raw.get("intents", []), 12),
        "examples": dedupe_strings(raw.get("examples", []), 4),
        "document_role": role if role in DOCUMENT_ROLES else "unknown",
        "lifecycle_state": lifecycle if lifecycle in LIFECYCLE_STATES else "unknown",
        "scope_relation": "current_scope",
        "classification_status": "llm_classified",
    }


def find_design_artifact(state: LocalState, workspace_id: str, relative_path: str) -> ResourceManifest | None:
    normalized = relative_path.replace("\\", "/").casefold()
    for resource in state.list_resources():
        if (
            resource.resource_type == "design_artifact"
            and resource.workspace_id == workspace_id
            and resource.source.relative_path.replace("\\", "/").casefold() == normalized
        ):
            return resource
    return None


def stable_member_id(workspace_id: str, relative_path: str) -> str:
    return stable_id("artifact_member", f"{workspace_id}:{relative_path.replace('\\', '/').casefold()}")


def deactivate_artifact_member(state: LocalState, workspace_id: str, relative_path: str) -> None:
    path = state.paths.runtime_design_thinking / "artifact-members.json"
    data = state.store.read_json(path, {"schema_version": "design_artifact_members.v1", "members": {}})
    members = dict(data.get("members", {}))
    member_id = stable_member_id(workspace_id, relative_path)
    member = dict(members.get(member_id, {}))
    if not member:
        return
    member["status"] = "deleted"
    member["updated_at"] = now_iso()
    members[member_id] = member
    state.store.write_json(path, {"schema_version": "design_artifact_members.v1", "updated_at": now_iso(), "members": members})


def compact_classification(value: dict[str, Any]) -> dict[str, Any]:
    keys = {
        "is_design_artifact",
        "reason",
        "confidence",
        "design_domain",
        "object_kind",
        "object_level",
        "standalone_value",
        "parent_object_key",
        "parent_canonical_name",
        "artifact_disposition",
        "design_object_key",
        "canonical_name",
        "object_aliases",
        "covered_object_keys",
        "module_terms",
        "document_role",
        "lifecycle_state",
        "scope_relation",
        "classification_status",
    }
    return {key: value[key] for key in keys if key in value}


def dedupe_strings(values: Any, limit: int) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for value in list_value(values):
        cleaned = clean_string(value)
        if not cleaned or cleaned.casefold() in seen:
            continue
        seen.add(cleaned.casefold())
        result.append(cleaned[:300])
        if len(result) >= limit:
            break
    return result


def list_value(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def clean_string(value: Any) -> str:
    return " ".join(str(value or "").strip().split())


def clean_multiline(value: Any) -> str:
    return "\n".join(line.rstrip() for line in str(value or "").replace("\x00", "").strip().splitlines())


def bounded_float(value: Any) -> float:
    try:
        return max(0.0, min(1.0, float(value)))
    except (TypeError, ValueError):
        return 0.0
