from __future__ import annotations

from pathlib import Path
from typing import Any, Callable

from ...contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    LocalPolicies,
    ResourceManifest,
    ResourceQuality,
    ResourceSource,
    WorkspaceRecord,
)
from ...contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from ...contracts.utils import now_iso, stable_id
from ..artifact_registry import (
    ArtifactCommandHandle,
    ArtifactHandle,
    ArtifactObservation,
    ArtifactPrincipal,
    ArtifactRouteClaim,
    ArtifactVersion,
    LocalArtifactRegistry,
    artifact_route_view_id,
    stable_full_file_snapshot,
    workspace_file_observation,
    workspace_file_canonical_key,
)
from ..artifact_inbox import ArtifactInbox
from ..execution_fence import ExecutionFence
from ..plugin_llm import LocalExtractionHints
from ..lease_heartbeat import LeaseLostError
from ..llm_budget import LLMStartWindowInsufficient
from ..source_reader import contains_secret, read_text_limited, title_for_path
from ..state import repo_fingerprint_for_path
from ..state import LocalState
from .llm import (
    DESIGN_DOMAIN_OBJECT_KINDS,
    DESIGN_DOMAINS,
    DESIGN_OBJECT_KINDS,
    DESIGN_OBJECT_LEVELS,
    DESIGN_STANDALONE_VALUES,
    DesignThinkingLLMError,
    design_identity_units,
    design_artifact_batch_json,
    design_llm_defer_reason,
    normalize_design_domain_and_kind,
    normalize_design_identity_text,
    normalize_design_object_key,
)


DOCUMENT_ROLES = {"current_spec", "subsystem_spec", "implementation_plan", "decision_record", "unknown"}
LIFECYCLE_STATES = {"current", "candidate", "superseded", "unknown"}
DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION = "design_artifact_members.v2"


def require_design_artifact_members_schema(
    value: dict[str, Any],
) -> dict[str, Any]:
    if value.get("schema_version") != DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION:
        raise RuntimeError("design_artifact_members_schema_reset_required")
    if not isinstance(value.get("members"), dict):
        raise RuntimeError("design_artifact_members_index_invalid")
    return value


class DesignArtifactInboxObserver:
    """Admits document changes found in governed conversation history.

    The observer deliberately returns only opaque inbox references. File paths
    stay in the local Artifact Inbox and are never copied into conversation
    projections or the conversation governance control plane.
    """

    route_scope = "design_thinking"

    def __init__(self, state: LocalState, inbox: ArtifactInbox) -> None:
        self.state = state
        self.inbox = inbox

    def observe_document_changes(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        source_ref_id: str,
        observations: list[dict[str, Any]],
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> list[dict[str, Any]]:
        fence = ExecutionFence.coerce(execution_guard)
        fence.force()
        current_identity = self.state.require_identity()
        if (
            not source_ref_id
            or identity.user_id != current_identity.user_id
            or identity.local_device_id != current_identity.local_device_id
        ):
            return []
        policies = self.state.get_policies()
        fence.force()
        if (
            not policies.route_enabled
            or not policies.workspace_index_enabled
            or not policies.artifact_index_enabled
        ):
            return []

        safe_observations: list[dict[str, Any]] = []
        for value in observations:
            fence.checkpoint()
            if isinstance(value, dict):
                safe_observations.append(value)
        capture = self.inbox.capture_observations(
            workspace,
            safe_observations,
            default_agent_name="unknown",
            default_provenance="governed_conversation_history",
            coverage="history_backfill",
        )
        fence.force()

        candidate_refs: list[dict[str, str]] = []
        seen: set[str] = set()
        for result in capture.get("results", []):
            fence.checkpoint()
            if result.get("status") not in {"captured", "duplicate"}:
                continue
            observation_id = str(result.get("observation_id", ""))
            if not observation_id or observation_id in seen:
                continue
            seen.add(observation_id)
            candidate_refs.append(
                {
                    "artifact_candidate_ref": observation_id,
                    "display_role": "design_document_candidate",
                }
            )
        fence.force()
        return candidate_refs


class DesignArtifactIndexer:
    def __init__(
        self,
        state: LocalState,
        *,
        artifact_registry: LocalArtifactRegistry,
        scope_directory: GovernedScopeDirectory,
        inbox: ArtifactInbox | None = None,
        batch_size: int = 8,
    ):
        self.state = state
        self.inbox = inbox or ArtifactInbox(state)
        self.artifacts = artifact_registry
        self.scope_directory = scope_directory
        self.batch_size = max(1, min(50, int(batch_size or 8)))
        self.negative_cache_path = state.paths.cache / "design-thinking" / "artifact-negative-cache.json"

    def _scope_attestation(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
    ) -> dict[str, Any]:
        principal = AuthenticatedPrincipal.from_identity(identity)
        try:
            scope = self.scope_directory.resolve_workspace_project_scope(
                principal,
                workspace.workspace_id,
            )
            self.scope_directory.authorize_governed_scope(
                principal,
                scope.scope_ref,
                "propose",
                scope.acl_version,
                scope.lifecycle_epoch,
            )
            project_scope = True
        except (GovernanceAuthorizationError, GovernanceConflictError):
            scope = self.scope_directory.resolve_owner_private_scope(principal)
            project_scope = False
        return {
            "scope_type": scope.scope_type,
            "scope_id": scope.subject_id,
            "scope_ref": scope.scope_ref,
            "acl_version": scope.acl_version,
            "lifecycle_epoch": scope.lifecycle_epoch,
            "project_scope": project_scope,
        }

    def process_pending(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        if not policies.artifact_index_enabled:
            return {
                "status": "skipped",
                "reason": "artifact_index_disabled",
                "processed": [],
                "local_artifact_ids": [],
                "artifact_command_ids": [],
            }
        processed: list[dict[str, Any]] = []
        artifact_ids: list[str] = []
        command_ids: list[str] = []
        exhausted_failed_count = self.inbox.fail_exhausted_retryables(
            workspace.workspace_id,
            transient_reason=artifact_classification_failure_is_transient,
        )
        observations = self.inbox.claim(workspace.workspace_id, self.batch_size)
        guard()
        precomputed: dict[str, dict[str, Any]] = {}
        classification_errors: dict[str, str] = {}
        batch_error = ""
        if observations:
            try:
                precomputed, classification_errors = self._batch_classifications(
                    observations,
                    workspace,
                    policies,
                    execution_guard=guard,
                )
            except LeaseLostError:
                raise
            except DesignThinkingLLMError as exc:
                batch_error = str(exc)
            except Exception as exc:
                batch_error = design_llm_defer_reason(exc)
        for observation in observations:
            guard()
            observation_id = str(observation.get("observation_id", ""))
            needs_classification = bool(observation.get("file_exists")) and observation.get("change_kind") != "deleted"
            item_error = classification_errors.get(observation_id, "")
            if item_error and needs_classification:
                if item_error == "llm_start_window_insufficient":
                    self.inbox.continue_later(observation)
                    processed.append({"observation_id": observation_id, "status": "continued", "reason": item_error})
                else:
                    status = self._retry_classification_failure(
                        observation,
                        item_error,
                    )
                    processed.append({"observation_id": observation_id, "status": status, "reason": item_error})
                continue
            if batch_error and needs_classification and observation_id not in precomputed:
                if batch_error == "llm_start_window_insufficient":
                    self.inbox.continue_later(observation)
                    processed.append({"observation_id": observation_id, "status": "continued", "reason": batch_error})
                else:
                    status = self._retry_classification_failure(
                        observation,
                        batch_error,
                    )
                    processed.append({"observation_id": observation_id, "status": status, "reason": batch_error})
                continue
            try:
                result = self._process_one(
                    observation,
                    identity,
                    workspace,
                    policies,
                    classification_override=precomputed.get(observation_id),
                    execution_guard=guard,
                )
                guard()
                self.inbox.complete(observation, result)
                processed.append({"observation_id": observation["observation_id"], **result})
                if result.get("local_artifact_id"):
                    artifact_ids.append(str(result["local_artifact_id"]))
                if result.get("artifact_command_id"):
                    command_ids.append(str(result["artifact_command_id"]))
            except LeaseLostError:
                raise
            except LLMStartWindowInsufficient as exc:
                reason = design_llm_defer_reason(exc)
                self.inbox.continue_later(observation)
                processed.append(
                    {
                        "observation_id": observation.get("observation_id", ""),
                        "status": "continued",
                        "reason": reason,
                    }
                )
            except DesignThinkingLLMError as exc:
                status = self._retry_classification_failure(
                    observation,
                    str(exc),
                )
                processed.append(
                    {
                        "observation_id": observation.get("observation_id", ""),
                        "status": status,
                        "reason": str(exc),
                    }
                )
            except Exception as exc:
                reason = design_llm_defer_reason(exc)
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
            "local_artifact_ids": sorted(set(artifact_ids)),
            "artifact_command_ids": sorted(set(command_ids)),
            "pending_count": self.inbox.pending_count(workspace.workspace_id),
            "failed_count": self.inbox.failed_count(workspace.workspace_id),
            "exhausted_failed_count": exhausted_failed_count,
            "classification_mode": "batched_parent_grouping",
        }

    def _retry_classification_failure(
        self,
        observation: dict[str, Any],
        reason: str,
    ) -> str:
        if artifact_classification_failure_is_transient(reason):
            self.inbox.retry(observation, reason)
            return "retryable"
        return self.inbox.retry_contract_or_fail(observation, reason)

    def _batch_classifications(
        self,
        observations: list[dict[str, Any]],
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        *,
        execution_guard: Callable[[], None] | None = None,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
        guard = execution_guard or (lambda: None)
        guard()
        prepared: list[dict[str, Any]] = []
        precomputed: dict[str, dict[str, Any]] = {}
        classification_errors: dict[str, str] = {}
        root = Path(workspace.root_path).resolve()
        for observation in observations:
            guard()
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
            draft_reason = is_draft_or_temp_design_document(relative, text)
            if draft_reason:
                precomputed[observation_id] = {
                    "is_design_artifact": False,
                    "artifact_disposition": "reject",
                    "reason": draft_reason,
                    "confidence": 1.0,
                    "classification_status": "draft_skipped",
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
        for resource in self.state.list_artifact_views(
            route_scope="design_thinking"
        ):
            guard()
            metadata = resource.source.metadata
            if (
                resource.resource_type != "design_artifact"
                or resource.status == "revoked"
                or metadata.get("route_scope") != "design_thinking"
                or resource.workspace_id != workspace.workspace_id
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
        known_evolutions: list[dict[str, Any]] = []
        for resource in self.state.list_resources():
            guard()
            metadata = resource.source.metadata
            if (
                resource.resource_type != "design_evolution"
                or resource.status == "revoked"
                or metadata.get("manifest_kind")
                != "generated_route_asset"
                or metadata.get("identity_kind")
                != "local_generated_asset"
                or (
                    resource.workspace_id != workspace.workspace_id
                    and workspace.workspace_id
                    not in metadata.get("source_workspace_ids", [])
                )
            ):
                continue
            known_evolutions.append(
                {
                    "resource_id": resource.resource_id,
                    "title": resource.title,
                    "summary": resource.content_index.summary[:1500],
                    "design_domain": metadata.get("design_domain", ""),
                    "object_kind": metadata.get("object_kind", ""),
                    "object_level": metadata.get("object_level", ""),
                    "standalone_value": metadata.get(
                        "standalone_value", ""
                    ),
                    "parent_object_key": metadata.get(
                        "parent_object_key", ""
                    ),
                    "design_object_key": metadata.get(
                        "design_object_key", ""
                    ),
                    "canonical_name": metadata.get(
                        "canonical_name", resource.title
                    ),
                    "aliases": metadata.get("object_aliases", []),
                }
            )
        known_evolutions = rank_evolution_identity_candidates(
            prepared,
            known_evolutions,
            limit=30,
        )
        known_evolution_ids = {
            str(item["resource_id"]) for item in known_evolutions
        }
        guard()
        raw = design_artifact_batch_json(
            {
                "workspace": {"workspace_id": workspace.workspace_id, "display_name": workspace.display_name},
                "known_parent_objects": known_parents[:30],
                "known_evolution_objects": known_evolutions,
                "documents": prepared,
                "source_is_agent_modified_file": True,
                "allowed_suffixes": [".md", ".mdc"],
            }
        )
        guard()
        results = raw.get("results", [])
        if not isinstance(results, list):
            raise DesignThinkingLLMError("design_artifact_batch_results_required")
        expected = {item["observation_id"] for item in prepared}
        seen: set[str] = set()
        for item in results:
            guard()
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
                classification = validate_artifact_classification(item)
                matched_evolution_id = str(
                    classification.get(
                        "matched_evolution_resource_id", ""
                    )
                )
                if (
                    matched_evolution_id
                    and matched_evolution_id not in known_evolution_ids
                ):
                    raise DesignThinkingLLMError(
                        "design_artifact_evolution_match_outside_candidates"
                    )
                if (
                    matched_evolution_id
                    and classification.get("artifact_disposition")
                    != "standalone_resource"
                ):
                    raise DesignThinkingLLMError(
                        "design_artifact_evolution_match_requires_standalone"
                    )
                precomputed[observation_id] = classification
            except DesignThinkingLLMError as exc:
                classification_errors[observation_id] = str(exc)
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
        execution_guard: Callable[[], None] | None = None,
    ) -> dict[str, Any]:
        guard = execution_guard or (lambda: None)
        guard()
        relative = str(observation.get("relative_path", ""))
        path = (Path(workspace.root_path).resolve() / Path(relative)).resolve()
        artifact_observation = self._artifact_observation(identity, workspace, path, relative)
        existing_handle = self.artifacts.find_by_observation(artifact_observation)
        if not path.is_file() or observation.get("change_kind") == "deleted":
            if existing_handle is None:
                return {"status": "ok", "reason": "deleted_artifact_not_indexed", "missing": False}
            guard()
            missing_handle, command = self.artifacts.ensure_missing_with_unregister(
                existing_handle,
                ArtifactPrincipal(identity.user_id, identity.local_device_id),
                {
                    "operation": "unregister_binding",
                    "binding_display": relative,
                    "reason": "artifact_file_deleted",
                    "does_not_include_raw_text": True,
                },
            )
            guard()
            deactivate_artifact_member(
                self.state,
                missing_handle.local_artifact_id,
            )
            self._deprecate_projection(missing_handle.local_artifact_id, "artifact_file_deleted")
            return {
                "status": "ok",
                "local_artifact_id": missing_handle.local_artifact_id,
                **artifact_command_reference(command),
                "content_hash": missing_handle.full_content_digest,
                "missing": True,
                "canonical_revoke_requested": False,
            }

        source_version, excerpt = stable_full_file_snapshot(
            path,
            min(max(32768, policies.max_read_bytes), 262144),
            cancel_check=guard,
        )
        guard()
        text = excerpt.decode("utf-8", errors="replace")
        if classification_override is None:
            raise DesignThinkingLLMError("design_artifact_batch_classification_missing")
        classification = classification_override
        guard()
        if classification.get("artifact_disposition") == "parent_member":
            handle = self._register_artifact(
                artifact_observation,
                source_version,
                workspace,
                classification,
                claim_type="artifact_member",
            )
            scope = self._scope_attestation(identity, workspace)
            summary = str(classification["summary"])[:12000]
            hints = LocalExtractionHints(
                summary=summary,
                tags=dedupe_strings(
                    [
                        "design-artifact-member",
                        *classification.get("tags", []),
                        *classification.get("module_terms", []),
                    ],
                    20,
                ),
                intents=dedupe_strings(
                    ["当前方案", *classification.get("intents", [])],
                    12,
                ),
                examples=dedupe_strings(
                    classification.get("examples", []), 3
                ),
                project_context_role="project_specific_adaptation",
                project_binding_evidence=[
                    f"agent_modified_artifact:{relative}"
                ],
                status=str(
                    classification.get(
                        "classification_status",
                        "design_artifact_member_classified",
                    )
                ),
                source="design_artifact_classifier",
                reason=str(classification.get("reason", ""))[:500],
            )
            existing = self.state.find_artifact_view(
                handle.local_artifact_id,
                "design_thinking",
                str(scope["scope_ref"]),
            )
            resource = self._project_design_manifest(
                handle,
                source_version,
                identity,
                workspace,
                policies,
                relative,
                path,
                hints,
                classification,
                existing,
            )
            resource.resource_type = "design_artifact_member"
            resource.source.metadata.update(
                {
                    "route_scope": "design_thinking",
                    "artifact_role": "design_artifact_member",
                    "artifact_member_only": True,
                    "design_domain": classification["design_domain"],
                    "object_kind": classification["object_kind"],
                    "object_level": classification["object_level"],
                    "standalone_value": classification[
                        "standalone_value"
                    ],
                    "parent_object_key": classification.get(
                        "parent_object_key", ""
                    ),
                    "design_object_key": classification[
                        "design_object_key"
                    ],
                    "canonical_name": classification["canonical_name"],
                    "module_terms": classification.get(
                        "module_terms", []
                    ),
                    "document_role": classification.get(
                        "document_role", "unknown"
                    ),
                    "lifecycle_state": classification.get(
                        "lifecycle_state", "unknown"
                    ),
                    "governed_scope_type": scope["scope_type"],
                    "governed_scope_id": scope["scope_id"],
                    "governed_scope_ref": scope["scope_ref"],
                    "scope_acl_version": scope["acl_version"],
                    "scope_lifecycle_epoch": scope["lifecycle_epoch"],
                    "binding_status": "bound",
                    "binding_basis": ["governed_artifact"],
                    "does_not_upload_raw_text": True,
                }
            )
            self.state.upsert_artifact_view(
                handle,
                route_scope="design_thinking",
                scope_ref=str(scope["scope_ref"]),
                resource=resource,
            )
            self._record_member(
                handle,
                source_version,
                relative,
                classification,
                observation,
                workspace,
                governed_scope_ref=str(scope["scope_ref"]),
            )
            command = self._enqueue_publish(
                handle,
                identity,
                workspace,
                policies,
                relative,
                classification,
                source_version,
                source_observed_at=str(observation.get("observed_at", "")),
                artifact_role="design_artifact_member",
            )
            self._record_negative(relative, classification, observation)
            return {
                "status": "ok",
                "reason": "child_artifact_attached_to_parent",
                "local_artifact_id": handle.local_artifact_id,
                **artifact_command_reference(command),
                "artifact_member": True,
                "parent_object_key": classification.get("parent_object_key", ""),
                "classification": compact_classification(classification),
            }
        if not classification.get("is_design_artifact"):
            self._record_negative(relative, classification, observation)
            if existing_handle is not None:
                guard()
                detached = self.artifacts.detach_route_claim(
                    existing_handle,
                    "design_thinking",
                )
                guard()
                deactivate_artifact_member(
                    self.state,
                    detached.local_artifact_id,
                )
                self._deprecate_projection(
                    detached.local_artifact_id,
                    "artifact_reclassified_as_non_design",
                )
                return {
                    "status": "ok",
                    "reason": "not_persistent_design_artifact",
                    "local_artifact_id": detached.local_artifact_id,
                    "content_hash": detached.full_content_digest,
                    "missing": False,
                    "canonical_revoke_requested": False,
                    "classification": compact_classification(classification),
                }
            return {
                "status": "ok",
                "reason": "not_persistent_design_artifact",
                "missing": False,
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
        handle = self._register_artifact(
            artifact_observation,
            source_version,
            workspace,
            classification,
            claim_type="design_artifact",
        )
        scope = self._scope_attestation(identity, workspace)
        existing = self.state.find_artifact_view(
            handle.local_artifact_id,
            "design_thinking",
            str(scope["scope_ref"]),
        )
        resource = self._project_design_manifest(
            handle,
            source_version,
            identity,
            workspace,
            policies,
            relative,
            path,
            hints,
            classification,
            existing,
        )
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
                "governed_scope_type": scope["scope_type"],
                "governed_scope_id": scope["scope_id"],
                "governed_scope_ref": scope["scope_ref"],
                "scope_acl_version": scope["acl_version"],
                "scope_lifecycle_epoch": scope["lifecycle_epoch"],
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
        self.state.upsert_artifact_view(
            handle,
            route_scope="design_thinking",
            scope_ref=str(scope["scope_ref"]),
            resource=resource,
        )
        command = self._enqueue_publish(
            handle,
            identity,
            workspace,
            policies,
            relative,
            classification,
            source_version,
            source_observed_at=str(observation.get("observed_at", "")),
            artifact_role="design_artifact",
        )
        return {
            "status": "ok",
            "local_artifact_id": handle.local_artifact_id,
            **artifact_command_reference(command),
            "resource_type": resource.resource_type,
            "content_hash": resource.source.last_known_hash,
            "classification": compact_classification(classification),
        }

    def _artifact_observation(
        self,
        identity: Identity,
        workspace: WorkspaceRecord,
        path: Path,
        relative: str,
    ) -> ArtifactObservation:
        root = Path(workspace.root_path).resolve()
        return workspace_file_observation(
            principal=ArtifactPrincipal(
                identity.user_id,
                identity.local_device_id,
            ),
            workspace_root=root,
            path=path,
            binding_display=relative,
        )

    def _register_artifact(
        self,
        observation: ArtifactObservation,
        source_version: ArtifactVersion,
        workspace: WorkspaceRecord,
        classification: dict[str, Any],
        *,
        claim_type: str,
    ) -> ArtifactHandle:
        identity = self.state.require_identity()
        if (
            identity.user_id != observation.principal.user_id
            or identity.local_device_id != observation.principal.endpoint_id
        ):
            raise GovernanceAuthorizationError("artifact_observation_principal_mismatch")
        scope = self._scope_attestation(identity, workspace)
        return self.artifacts.resolve_or_register(
            observation,
            source_version,
            ArtifactRouteClaim(
                route_scope="design_thinking",
                claim_type=claim_type,
                metadata={
                    "governed_scope_type": scope["scope_type"],
                    "governed_scope_id": scope["scope_id"],
                    "governed_scope_ref": scope["scope_ref"],
                    "scope_acl_version": scope["acl_version"],
                    "scope_lifecycle_epoch": scope["lifecycle_epoch"],
                    "design_domain": classification.get("design_domain", ""),
                    "object_kind": classification.get("object_kind", ""),
                    "object_level": classification.get("object_level", ""),
                    "standalone_value": classification.get(
                        "standalone_value", ""
                    ),
                    "design_object_key": classification.get("design_object_key", ""),
                    "parent_object_key": classification.get("parent_object_key", ""),
                    "object_aliases": classification.get(
                        "object_aliases", []
                    ),
                    "covered_object_keys": classification.get(
                        "covered_object_keys", []
                    ),
                    "document_role": classification.get("document_role", "unknown"),
                    "lifecycle_state": classification.get("lifecycle_state", "unknown"),
                    "module_terms": classification.get("module_terms", []),
                },
            ),
        )

    def _enqueue_publish(
        self,
        handle: ArtifactHandle,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        relative: str,
        classification: dict[str, Any],
        source_version: ArtifactVersion,
        *,
        source_observed_at: str,
        artifact_role: str,
    ) -> ArtifactCommandHandle | None:
        if not (policies.upload_enabled and policies.team_broker_enabled):
            return None
        scope = self._scope_attestation(identity, workspace)
        visibility = "project" if policies.share_enabled and scope["project_scope"] else "private"
        scope_ref = str(scope["scope_ref"]) if visibility == "project" else ""
        root = Path(workspace.root_path).resolve()
        repo_fingerprint = repo_fingerprint_for_path(root)
        compact_manifest = {
            "schema_version": "artifact_manifest.v1",
            "resource_type": (
                "design_artifact_member"
                if artifact_role == "design_artifact_member"
                else "design_artifact"
            ),
            "route_scope": "design_thinking",
            "title": str(
                classification.get("canonical_name")
                or Path(relative).stem
            )[:120],
            "description": str(classification.get("summary", ""))[:12000],
            "artifact_role": artifact_role,
            "binding_display": relative,
            "repo_fingerprint": repo_fingerprint,
            "governed_scope_type": scope["scope_type"],
            "governed_scope_id": scope["scope_id"],
            "governed_scope_ref": scope["scope_ref"],
            "scope_acl_version": scope["acl_version"],
            "scope_lifecycle_epoch": scope["lifecycle_epoch"],
            "design_domain": classification.get("design_domain", ""),
            "object_kind": classification.get("object_kind", ""),
            "object_level": classification.get("object_level", ""),
            "standalone_value": classification.get("standalone_value", ""),
            "design_object_key": classification.get("design_object_key", ""),
            "parent_object_key": classification.get("parent_object_key", ""),
            "canonical_name": classification.get("canonical_name", ""),
            "object_aliases": classification.get("object_aliases", []),
            "covered_object_keys": classification.get(
                "covered_object_keys", []
            ),
            "summary": str(classification.get("summary", ""))[:12000],
            "module_terms": classification.get("module_terms", []),
            "document_role": classification.get("document_role", "unknown"),
            "lifecycle_state": classification.get("lifecycle_state", "unknown"),
            "full_version_digest": source_version.full_content_digest,
            "source_observed_at": source_observed_at,
            "does_not_include_raw_text": True,
        }
        payload = {
            "operation": "publish_manifest",
            "bytes_hashed": source_version.bytes_hashed,
            "file_size": source_version.file_size,
            "visibility": visibility,
            "scope_ref": scope_ref,
            "canonical_key": workspace_file_canonical_key(
                repo_fingerprint,
                relative,
            ),
            "manifest": compact_manifest,
            "read_operations": ["summary", "search", "line_range", "full_text"],
            "read_principals": [identity.user_id],
            # Canonical private partitioning keeps record.scope_ref empty, but
            # read-through still requires the independently governed owner
            # scope carried by the exact source binding grant.
            "read_scopes": [str(scope["scope_ref"])],
            "acl_version": int(scope["acl_version"]),
            "scope_lifecycle_epoch": int(scope["lifecycle_epoch"]),
            "does_not_include_raw_text": True,
            "artifact_view_id": artifact_route_view_id(
                handle.local_artifact_id,
                "design_thinking",
                str(scope["scope_ref"]),
            ),
            "route_scope": "design_thinking",
            "view_scope_ref": str(scope["scope_ref"]),
        }
        return self.artifacts.enqueue_command(
            handle,
            "publish_manifest",
            ArtifactPrincipal(identity.user_id, identity.local_device_id),
            payload,
        )

    def _project_design_manifest(
        self,
        handle: ArtifactHandle,
        source_version: ArtifactVersion,
        identity: Identity,
        workspace: WorkspaceRecord,
        policies: LocalPolicies,
        relative: str,
        path: Path,
        hints: LocalExtractionHints,
        classification: dict[str, Any],
        existing: ResourceManifest | None,
    ) -> ResourceManifest:
        scope = self._scope_attestation(identity, workspace)
        shared = bool(policies.share_enabled and scope["project_scope"])
        publish_state = "shared" if shared else "private"
        principals = [f"user:{identity.user_id}"]
        if shared:
            principals.append(f"scope:{scope['scope_ref']}")
        resource = ResourceManifest(
            resource_id=handle.local_artifact_id,
            resource_type="design_artifact",
            title=str(classification.get("canonical_name") or path.stem),
            description=hints.summary,
            owner_user_id=identity.user_id,
            space="workspace" if shared else "personal",
            workspace_id=workspace.workspace_id,
            visibility="workspace" if shared else "private",
            source=ResourceSource(
                source_type="local_artifact",
                locator="",
                path_display=relative,
                repo_fingerprint=repo_fingerprint_for_path(Path(workspace.root_path)),
                relative_path=relative,
                owner_endpoint_id=identity.local_device_id,
                last_known_hash=source_version.full_content_digest,
                metadata={
                    "identity_kind": "local_artifact",
                    "local_artifact_id": handle.local_artifact_id,
                    "artifact_record_revision": handle.record_revision,
                    "binding_id": handle.binding_id,
                    "full_version_digest": source_version.full_content_digest,
                    "bytes_hashed": source_version.bytes_hashed,
                    "file_size": source_version.file_size,
                    "stable_read_proof": source_version.stable_read_proof,
                    "local_preprocess": hints.metadata(),
                    "grant_scope_ref": scope["scope_ref"],
                    "grant_acl_version": int(scope["acl_version"]),
                    "grant_scope_lifecycle_epoch": int(scope["lifecycle_epoch"]),
                },
            ),
            content_strategy=ContentStrategy(
                mode="source_read",
                max_bytes=policies.max_read_bytes,
                allowed_load_modes=["summary", "search", "line_range", "full_text"],
            ),
            access=AccessPolicy(
                discover=principals[:],
                read=principals[:],
                publish_state=publish_state,
                permission_hint="artifact_registry_grant_required",
            ),
            content_index=ContentIndex(
                summary=hints.summary,
                tags=hints.tags,
                intents=hints.intents,
                examples=dedupe_strings(
                    [*classification.get("examples", []), f"当前 {classification['canonical_name']} 的实际方案是什么？"],
                    4,
                ),
            ),
            quality=ResourceQuality(
                confidence=float(classification.get("confidence", 0.0)),
                review_state="auto",
            ),
            status=publish_state,
            created_at=existing.created_at if existing else now_iso(),
            updated_at=now_iso(),
        )
        return resource

    def _deprecate_projection(self, local_artifact_id: str, reason: str) -> None:
        del reason
        self.state.remove_artifact_route_views(
            local_artifact_id,
            "design_thinking",
        )

    def _record_member(
        self,
        handle: ArtifactHandle,
        source_version: ArtifactVersion,
        relative: str,
        classification: dict[str, Any],
        observation: dict[str, Any],
        workspace: WorkspaceRecord,
        *,
        governed_scope_ref: str,
    ) -> None:
        path = self.state.paths.runtime_design_thinking / "artifact-members.json"
        member_id = stable_member_id(handle.local_artifact_id)
        with self.state.store.lock():
            data = self.state.store.read_json(
                path,
                {
                    "schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
                    "members": {},
                },
            )
            require_design_artifact_members_schema(data)
            members = dict(data.get("members", {}))
            members[member_id] = {
                "member_id": member_id,
                "workspace_id": workspace.workspace_id,
                "artifact_ref": {
                    "identity_kind": "local_artifact",
                    "artifact_id": handle.local_artifact_id,
                    "artifact_view_id": artifact_route_view_id(
                        handle.local_artifact_id,
                        "design_thinking",
                        governed_scope_ref,
                    ),
                },
                "governed_scope_ref": governed_scope_ref,
                "full_version_digest": source_version.full_content_digest,
                "binding_display": relative,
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
                {"schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION, "updated_at": now_iso(), "members": members},
            )

    def _members_for_parent(self, workspace_id: str, parent_object_key: str) -> list[dict[str, Any]]:
        data = self.state.store.read_json(
            self.state.paths.runtime_design_thinking / "artifact-members.json",
            {
                "schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
                "members": {},
            },
        )
        require_design_artifact_members_schema(data)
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
                    "artifact_ref": member.get("artifact_ref", {}),
                    "full_version_digest": member.get("full_version_digest", ""),
                    "governed_scope_ref": member.get(
                        "governed_scope_ref", ""
                    ),
                    "binding_display": member.get("binding_display", ""),
                    "title": member.get("title", ""),
                    "document_role": member.get("document_role", "unknown"),
                    "module_terms": member.get("module_terms", []),
                }
            )
        return sorted(
            result,
            key=lambda item: str(dict(item.get("artifact_ref", {})).get("artifact_id", "")),
        )[:100]

    def _record_negative(
        self,
        relative: str,
        classification: dict[str, Any],
        observation: dict[str, Any],
    ) -> None:
        key = str(observation.get("observation_id", relative))
        with self.state.store.lock():
            data = self.state.store.read_json(self.negative_cache_path, {"items": {}})
            items = dict(data.get("items", {}))
            items[key] = {
                "relative_path": relative,
                "source_fingerprint": str(observation.get("source_fingerprint", "")),
                "reason": str(classification.get("reason", "not_design_artifact"))[:500],
                "confidence": float(classification.get("confidence", 0.0)),
                "updated_at": now_iso(),
                "raw_file_content_stored": False,
            }
            self.state.store.write_json(self.negative_cache_path, {"updated_at": now_iso(), "items": items})


def is_draft_or_temp_design_document(relative_path: str, text: str) -> str:
    """Return a skip reason if a Markdown document is explicitly marked draft/WIP/temp."""

    rel_norm = str(relative_path or "").replace("\\", "/").strip().casefold()
    parts = [p for p in rel_norm.split("/") if p]
    if any(p in {"tmp", "temp", "draft", "drafts", "wip", "临时", "草稿"} for p in parts[:-1]):
        return "document_in_temp_or_draft_directory"
    filename = parts[-1] if parts else ""
    if any(
        token in filename
        for token in ("[wip]", "[临时]", "[草稿]", "[draft]", "_wip.", "wip_", "_draft.", "draft_", "_temp.", "temp_")
    ):
        return "document_filename_marked_draft_or_wip"

    header_lines = str(text or "").splitlines()[:20]
    header_block = "\n".join(header_lines).casefold()
    if any(
        marker in header_block
        for marker in (
            "shared-context: ignore",
            "shared-context: skip",
            "shared_context: ignore",
            "shared_context: skip",
        )
    ):
        return "document_explicitly_ignored_by_marker"

    # Check YAML frontmatter status: draft / wip / temp
    if header_lines and header_lines[0].strip() == "---":
        for line in header_lines[1:]:
            stripped = line.strip()
            if stripped == "---":
                break
            low = stripped.casefold()
            if low.startswith("status:"):
                val = low.split(":", 1)[1].strip().strip("\"'")
                if val in {"draft", "wip", "temp", "temporary", "scratch", "临时", "草稿"}:
                    return "document_frontmatter_status_draft"

    # Check first H1 heading for explicit [WIP] / [临时] / [草稿] / [DRAFT]
    for line in header_lines:
        stripped = line.strip()
        if stripped.startswith("#"):
            low_h1 = stripped.casefold()
            if any(tag in low_h1 for tag in ("[wip]", "【wip】", "[临时]", "【临时】", "[草稿]", "【草稿】", "[draft]", "【draft】")):
                return "document_heading_marked_draft_or_wip"
            break
    return ""


def artifact_classification_failure_is_transient(reason: str) -> bool:
    value = str(reason or "")
    return value.startswith(
        (
            "plugin_llm_disabled_or_missing_api_key",
            "plugin_llm_unavailable",
            "design_llm_request_failed:",
            "llm_quota_exceeded",
            "llm_deadline_exceeded",
        )
    )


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
    if domain not in DESIGN_DOMAINS or kind not in DESIGN_OBJECT_KINDS:
        raise DesignThinkingLLMError("design_artifact_domain_or_kind_invalid")
    if object_level not in DESIGN_OBJECT_LEVELS:
        raise DesignThinkingLLMError("design_artifact_object_level_invalid")
    domain, kind = normalize_design_domain_and_kind(
        domain,
        kind,
        object_level=object_level,
    )
    if kind not in DESIGN_DOMAIN_OBJECT_KINDS[domain]:
        raise DesignThinkingLLMError("design_artifact_domain_or_kind_invalid")
    if not object_key or not canonical_name or not summary:
        raise DesignThinkingLLMError("design_artifact_identity_and_summary_required")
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
    matched_evolution_resource_id = clean_string(
        raw.get("matched_evolution_resource_id")
    )[:200]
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
        "matched_evolution_resource_id": (
            matched_evolution_resource_id
            if disposition == "standalone_resource"
            else ""
        ),
    }


def stable_member_id(local_artifact_id: str) -> str:
    return stable_id("artifact_member", local_artifact_id)


def artifact_command_reference(command: ArtifactCommandHandle | None) -> dict[str, str]:
    if command is None:
        return {"artifact_command_id": ""}
    return {
        "artifact_command_id": command.command_id,
        "artifact_command_payload_hash": command.command_payload_hash,
        "artifact_command_status": command.status,
    }


def deactivate_artifact_member(state: LocalState, local_artifact_id: str) -> None:
    path = state.paths.runtime_design_thinking / "artifact-members.json"
    member_id = stable_member_id(local_artifact_id)
    with state.store.lock():
        data = state.store.read_json(
            path,
            {
                "schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION,
                "members": {},
            },
        )
        require_design_artifact_members_schema(data)
        members = dict(data.get("members", {}))
        member = dict(members.get(member_id, {}))
        if not member:
            return
        member["status"] = "deleted"
        member["updated_at"] = now_iso()
        members[member_id] = member
        state.store.write_json(
            path,
            {"schema_version": DESIGN_ARTIFACT_MEMBERS_SCHEMA_VERSION, "updated_at": now_iso(), "members": members},
        )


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
        "matched_evolution_resource_id",
    }
    return {key: value[key] for key in keys if key in value}


def rank_evolution_identity_candidates(
    documents: list[dict[str, Any]],
    candidates: list[dict[str, Any]],
    *,
    limit: int,
) -> list[dict[str, Any]]:
    """Select the bounded Evolution identity set by document relevance."""

    query_text = "\n".join(
        " ".join(
            (
                str(item.get("relative_path", "")),
                str(item.get("title", "")),
                str(item.get("text_excerpt", "")),
            )
        )
        for item in documents
    )
    normalized_query = normalize_design_identity_text(query_text)
    query_units = design_identity_units(query_text)
    ranked: list[
        tuple[tuple[int, int, float], str, dict[str, Any]]
    ] = []
    for candidate in candidates:
        identity_text = " ".join(
            (
                str(candidate.get("design_object_key", "")),
                str(candidate.get("canonical_name", "")),
                str(candidate.get("title", "")),
                str(candidate.get("summary", "")),
                *[
                    str(item)
                    for item in candidate.get("aliases", [])
                    if str(item)
                ],
            )
        )
        normalized_identities = [
            normalize_design_identity_text(item)
            for item in (
                candidate.get("design_object_key", ""),
                candidate.get("canonical_name", ""),
                candidate.get("title", ""),
                *candidate.get("aliases", []),
            )
            if normalize_design_identity_text(item)
        ]
        exact = sum(
            1
            for item in normalized_identities
            if len(item) >= 4 and item in normalized_query
        )
        candidate_units = design_identity_units(identity_text)
        shared = len(query_units & candidate_units)
        overlap = shared / max(1, len(candidate_units))
        ranked.append(
            (
                (exact, shared, overlap),
                str(candidate.get("resource_id", "")),
                candidate,
            )
        )
    ranked.sort(
        key=lambda item: (item[0], item[1]),
        reverse=True,
    )
    return [
        item[2] for item in ranked[: max(0, int(limit))]
    ]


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
