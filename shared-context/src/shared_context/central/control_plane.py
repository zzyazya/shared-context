from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any, Iterable, Mapping

from ..contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialError,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from ..contracts.models import ProjectRecord
from ..contracts.paths import ContextPaths
from .artifact_registry import (
    COMMAND_OPERATIONS,
    AuthenticatedArtifactPrincipal,
    CentralArtifactPermissionDenied,
    CentralArtifactRegistry,
    artifact_command_scope_operations,
)
from .artifact_owner_control import CentralArtifactOwnerControl
from .broker import TeamBroker
from .design_canonical import CentralDesignCanonicalDecider
from .design_member_resolver import CentralDesignMemberResolver
from .design_strategy import DesignGeneratedRouteStrategy
from .generated_assets import CentralGeneratedAssetRepository, GeneratedProposalEngine
from .user_handbook import UserCollaborationHandbook
from .user_control import UserKnowledgeControlPlane
from .user_knowledge import (
    CentralUserQuotaExceeded,
    UserKnowledgeGeneratedStrategy,
    central_user_budget_limits,
)
from .method_component_resolver import CentralMethodComponentResolver
from .steward_llm import central_handbook_rerank


class CentralGovernanceControlPlane:
    """Single composition root for final Generated, Artifact and User control paths."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        endpoint_credentials: EndpointCredentialRegistry | None = None,
        project_records: Iterable[ProjectRecord] = (),
        broker: TeamBroker | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.broker = broker
        self.endpoint_credentials = endpoint_credentials or EndpointCredentialRegistry(self.paths)
        if broker is not None:
            self.scope_directory = broker.scope_directory
            self.scope_projector = broker.project_service.scope_projector
            self.project_service = broker.project_service
        else:
            self.scope_directory = GovernedScopeDirectory(self.paths)
            self.scope_projector = GovernedScopeProjector(self.scope_directory)
            self.project_service = None
            self.scope_projector.rebuild_projects(project_records)
        self.artifact_registry = CentralArtifactRegistry(
            self.paths.team_root / "artifact-registry"
        )
        self.generated_repository = CentralGeneratedAssetRepository(
            self.paths,
            scope_directory=self.scope_directory,
        )
        self.proposal_engine = GeneratedProposalEngine(self.generated_repository)
        self.design_canonical_decider = CentralDesignCanonicalDecider(
            self.generated_repository
        )
        self.proposal_engine.register_strategy(
            DesignGeneratedRouteStrategy(
                self.design_canonical_decider,
                artifact_member_resolver=(
                    self._resolve_design_artifact_members
                ),
            )
        )
        self.user_knowledge_strategy = UserKnowledgeGeneratedStrategy(
            self.generated_repository,
            scope_directory=self.scope_directory,
        )
        self.proposal_engine.register_strategy(self.user_knowledge_strategy)
        self.artifact_owner_control = CentralArtifactOwnerControl(
            artifacts=self.artifact_registry,
            generated=self.generated_repository,
            scopes=self.scope_directory,
            artifact_principal=self.artifact_principal,
        )
        self.component_resolver = (
            CentralMethodComponentResolver(
                self.artifact_registry,
                broker,
                self.artifact_principal,
            )
            if broker is not None
            else None
        )
        self.design_member_resolver = (
            CentralDesignMemberResolver(
                self.generated_repository,
                self.artifact_registry,
                broker,
                self.artifact_principal,
            )
            if broker is not None
            else None
        )
        self.user_control = UserKnowledgeControlPlane(
            self.paths,
            generated_repository=self.generated_repository,
            scope_directory=self.scope_directory,
            endpoint_credentials=self.endpoint_credentials,
            artifact_control=self.artifact_owner_control,
            budget=self.user_knowledge_strategy.budget,
        )
        self.user_handbook = UserCollaborationHandbook(
            self.paths,
            generated_repository=self.generated_repository,
            scope_directory=self.scope_directory,
            reranker=central_handbook_rerank,
            component_resolver=self.component_resolver,
        )

    def _resolve_design_artifact_members(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> list[dict[str, Any]]:
        route_payload = dict(proposal.get("route_payload", {}))
        manifest = dict(route_payload.get("manifest", {}))
        governed_scope_ref = str(
            manifest.get("governed_scope_ref", "")
        )
        artifact_principal = self.artifact_principal(principal)
        resolved: list[dict[str, Any]] = []
        for member in manifest.get("artifact_members", []):
            artifact_ref = dict(member.get("artifact_ref", {}))
            if str(member.get("governed_scope_ref", "")) != governed_scope_ref:
                raise ValueError(
                    "design_artifact_member_governed_scope_mismatch"
                )
            resolved.append(
                self.artifact_registry.resolve_generated_design_member(
                    artifact_principal,
                    origin_endpoint_id=str(
                        proposal.get("origin_endpoint_id", "")
                    ),
                    local_artifact_id=str(
                        artifact_ref.get("artifact_id", "")
                    ),
                    artifact_view_id=str(
                        artifact_ref.get("artifact_view_id", "")
                    ),
                    full_version_digest=str(
                        member.get("full_version_digest", "")
                    ),
                    governed_scope_ref=governed_scope_ref,
                )
            )
        return resolved

    def artifact_principal(
        self,
        principal: AuthenticatedPrincipal,
        operation: str | Iterable[str] = "read",
    ) -> AuthenticatedArtifactPrincipal:
        operations = (
            (operation,)
            if isinstance(operation, str)
            else tuple(dict.fromkeys(str(item) for item in operation))
        )
        if not operations or any(not item for item in operations):
            raise ValueError("artifact_scope_operation_required")
        snapshots = [
            self.scope_directory.collect_authorized_governed_scopes(
                principal,
                item,
            )
            for item in operations
        ]
        scopes_by_ref = [
            {
                str(item.get("scope_ref", "")): dict(item)
                for item in snapshot.get("items", [])
                if str(item.get("scope_ref", "")).strip()
            }
            for snapshot in snapshots
        ]
        authorized_refs = set(scopes_by_ref[0])
        for values in scopes_by_ref[1:]:
            authorized_refs.intersection_update(values)
        scope_items = [
            scopes_by_ref[0][scope_ref]
            for scope_ref in sorted(authorized_refs)
        ]
        scope_refs = frozenset(
            str(item.get("scope_ref", ""))
            for item in scope_items
            if item.get("scope_ref")
        )
        maintainer_refs = frozenset(
            str(item.get("scope_ref", ""))
            for item in scope_items
            if principal.user_id in set(item.get("owner_user_ids", []))
        )
        scope_acl_versions = {
            str(item.get("scope_ref", "")): int(item.get("acl_version", 0) or 0)
            for item in scope_items
            if item.get("scope_ref") and int(item.get("acl_version", 0) or 0) > 0
        }
        scope_lifecycle_epochs = {
            str(item.get("scope_ref", "")): int(
                item.get("lifecycle_epoch", 0) or 0
            )
            for item in scope_items
            if item.get("scope_ref")
            and int(item.get("lifecycle_epoch", 0) or 0) > 0
        }
        return AuthenticatedArtifactPrincipal(
            user_id=principal.user_id,
            endpoint_id=principal.endpoint_id,
            scope_grants=scope_refs,
            maintainer_scopes=maintainer_refs,
            is_admin="admin" in set(principal.roles),
            scope_acl_versions=scope_acl_versions,
            scope_lifecycle_epochs=scope_lifecycle_epochs,
        )

    def artifact_command_principal(
        self,
        principal: AuthenticatedPrincipal,
        command_operation: str,
    ) -> AuthenticatedArtifactPrincipal:
        return self.artifact_principal(
            principal,
            artifact_command_scope_operations(command_operation),
        )

    def _current_artifact_command_submitter(
        self,
        command_id: str,
    ) -> tuple[dict[str, str], AuthenticatedArtifactPrincipal]:
        descriptor = self.artifact_registry.command_execution_descriptor(
            command_id
        )
        try:
            endpoint_principal = (
                self.endpoint_credentials.principal_for_registered_endpoint(
                    descriptor["principal_endpoint_id"]
                )
            )
        except EndpointCredentialError as exc:
            raise CentralArtifactPermissionDenied(
                f"artifact_command_current_authority_denied:{exc}"
            ) from exc
        if endpoint_principal.user_id != descriptor["principal_user_id"]:
            raise CentralArtifactPermissionDenied(
                "artifact_command_endpoint_owner_changed"
            )
        return descriptor, self.artifact_command_principal(
            endpoint_principal,
            descriptor["operation"],
        )

    def list_pending_artifact_commands(
        self,
        principal: AuthenticatedPrincipal,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        return self.artifact_registry.list_pending_commands(
            self.artifact_principal(principal),
            after_sequence=cursor,
            limit=limit,
        )

    def list_artifact_reviews(
        self,
        principal: AuthenticatedPrincipal,
        *,
        cursor: int = 0,
        limit: int = 100,
    ) -> dict[str, Any]:
        projections = {
            operation: self.artifact_command_principal(
                principal,
                operation,
            )
            for operation in COMMAND_OPERATIONS
        }
        return self.artifact_registry.list_reviews(
            projections,
            after_sequence=cursor,
            limit=limit,
        )

    def resolve_artifact_review(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
        decision: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        descriptor = self.artifact_registry.command_execution_descriptor(
            command_id
        )
        reviewer = self.artifact_command_principal(
            principal,
            descriptor["operation"],
        )
        current_submitter = None
        if decision == "accept":
            _, current_submitter = self._current_artifact_command_submitter(
                command_id
            )
        return self.artifact_registry.resolve_review(
            command_id,
            decision,
            expected_status_cursor,
            reviewer,
            current_submitter,
        )

    def withdraw_artifact_command(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        descriptor = self.artifact_registry.command_execution_descriptor(
            command_id
        )
        return self.artifact_registry.withdraw_command(
            command_id,
            expected_status_cursor,
            self.artifact_command_principal(
                principal,
                descriptor["operation"],
            ),
        )

    def cancel_artifact_command(
        self,
        principal: AuthenticatedPrincipal,
        command_id: str,
        expected_status_cursor: int,
    ) -> dict[str, Any]:
        descriptor = self.artifact_registry.command_execution_descriptor(
            command_id
        )
        return self.artifact_registry.cancel_command(
            command_id,
            expected_status_cursor,
            self.artifact_command_principal(
                principal,
                descriptor["operation"],
            ),
        )

    def process_once(self, *, limit_per_route: int = 8) -> dict[str, Any]:
        worker_id = f"central_{uuid.uuid4().hex}"
        generic = (
            self.broker.process_internal_maintenance_jobs(
                limit=max(1, min(int(limit_per_route), 100))
            )
            if self.broker is not None
            else {
                "status": "not_configured",
                "processed": [],
                "remaining_queued": 0,
            }
        )
        replay_retention = self.user_knowledge_strategy.budget.prune_replay_results()
        generated: dict[str, Any] = {}
        for route_scope in sorted(self.proposal_engine.strategies):
            completed = 0
            quota_deferred = 0
            retryable = 0
            quota_released = 0
            if (
                route_scope == "user_distillation"
                and not bool(
                    central_user_budget_limits(self.paths)[
                        "budget_enabled"
                    ]
                )
            ):
                quota_released = self.proposal_engine.release_quota_deferred(
                    route_scope
                )
            claimed = self.proposal_engine.claim(
                route_scope,
                worker_id,
                limit=limit_per_route,
            )
            for item in claimed:
                proposal = dict(item["proposal"])
                status = dict(item["status"])
                try:
                    principal = self.endpoint_credentials.principal_for_registered_endpoint(
                        str(proposal.get("origin_endpoint_id", ""))
                    )
                    if principal.user_id != proposal.get("owner_user_id"):
                        raise PermissionError("proposal_owner_endpoint_mismatch")
                    self.proposal_engine.process(
                        principal,
                        str(proposal["proposal_id"]),
                        route_scope=route_scope,
                        lease_token=str(status.get("lease_token", "")),
                    )
                    completed += 1
                except CentralUserQuotaExceeded as exc:
                    self.proposal_engine.mark_retryable(
                        route_scope,
                        str(proposal["proposal_id"]),
                        lease_token=str(status.get("lease_token", "")),
                        error=f"quota_deferred:{exc}",
                        retry_after_epoch=int(time.time()) + 3600,
                    )
                    quota_deferred += 1
                except Exception as exc:
                    self.proposal_engine.mark_retryable(
                        route_scope,
                        str(proposal["proposal_id"]),
                        lease_token=str(status.get("lease_token", "")),
                        error=f"{type(exc).__name__}:{exc}",
                        retry_after_epoch=int(time.time()) + 60,
                    )
                    retryable += 1
            generated[route_scope] = {
                "claimed": len(claimed),
                "completed": completed,
                "quota_deferred": quota_deferred,
                "quota_released": quota_released,
                "retryable": retryable,
            }

        try:
            handbook_index = self.user_handbook.maintenance_rebuild_if_needed()
        except Exception as exc:
            handbook_index = {
                "status": "error",
                "error_type": type(exc).__name__,
                "reason": str(exc),
            }

        artifact_claimed = self.artifact_registry.claim_commands(
            worker_id,
            limit=max(1, min(int(limit_per_route), 100)),
        )
        artifact_completed = 0
        for command in artifact_claimed:
            command_id = str(command["command_id"])
            try:
                endpoint_principal = (
                    self.endpoint_credentials.principal_for_registered_endpoint(
                        str(command["principal_endpoint_id"])
                    )
                )
                if endpoint_principal.user_id != str(
                    command["principal_user_id"]
                ):
                    raise EndpointCredentialError(
                        "artifact_command_endpoint_owner_changed"
                    )
                current_artifact_principal = self.artifact_command_principal(
                    endpoint_principal,
                    str(command["operation"]),
                )
                self.artifact_registry.process_command(
                    command_id,
                    worker_id,
                    current_artifact_principal,
                )
                artifact_completed += 1
            except (EndpointCredentialError, CentralArtifactPermissionDenied) as exc:
                # Authentication/scope denial is not retryable: the durable
                # submit-time snapshot is never a capability to outlive the
                # current endpoint or GovernedScope authority.
                self.artifact_registry.reject_claimed_command(
                    command_id,
                    worker_id,
                    f"artifact_current_authority_denied:{exc}",
                )
                artifact_completed += 1
            except Exception as exc:
                self.artifact_registry.retry_claimed_command(
                    command_id,
                    worker_id,
                    f"{type(exc).__name__}:{exc}",
                )
        steward_claimed = self.artifact_registry.claim_steward_jobs(
            worker_id,
            limit=max(1, min(int(limit_per_route), 100)),
        )
        steward_completed = 0
        steward_retryable = 0
        steward_superseded = 0
        for job in steward_claimed:
            try:
                result = self.artifact_registry.process_steward_job(
                    str(job["job_id"]),
                    worker_id,
                )
            except Exception:
                steward_retryable += 1
                continue
            if result.get("state") == "completed":
                if result.get("result_reason") == "superseded":
                    steward_superseded += 1
                else:
                    steward_completed += 1
            elif result.get("state") == "retryable":
                steward_retryable += 1
        artifact_retryable = len(artifact_claimed) - artifact_completed
        partial_reasons: list[str] = []
        if generic.get("status") in {"partial", "error"} or int(
            generic.get("remaining_retryable", 0) or 0
        ) > 0:
            partial_reasons.append("generic_retryable")
        if any(
            int(item.get("quota_deferred", 0) or 0) > 0
            or int(item.get("retryable", 0) or 0) > 0
            for item in generated.values()
        ):
            partial_reasons.append("generated_retryable")
        if artifact_retryable > 0:
            partial_reasons.append("artifact_retryable")
        if steward_retryable > 0:
            partial_reasons.append("artifact_steward_retryable")
        if handbook_index.get("status") == "error":
            partial_reasons.append("user_handbook_index_retryable")
        return {
            "status": "partial" if partial_reasons else "ok",
            "partial_reasons": partial_reasons,
            "generic": generic,
            "generated": generated,
            "user_handbook_index": handbook_index,
            "replay_retention": replay_retention,
            "artifact": {
                "claimed": len(artifact_claimed),
                "completed": artifact_completed,
                "retryable": artifact_retryable,
                "steward": {
                    "claimed": len(steward_claimed),
                    "completed": steward_completed,
                    "retryable": steward_retryable,
                    "superseded": steward_superseded,
                },
            },
        }
