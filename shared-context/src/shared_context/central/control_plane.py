from __future__ import annotations

import time
import uuid
from pathlib import Path
from typing import Any, Iterable

from ..contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialRegistry,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from ..contracts.models import ProjectRecord
from ..contracts.paths import ContextPaths
from ..plugin.design_thinking.generated_strategy import DesignGeneratedRouteStrategy
from .artifact_registry import AuthenticatedArtifactPrincipal, CentralArtifactRegistry
from .artifact_owner_control import CentralArtifactOwnerControl
from .broker import TeamBroker
from .generated_assets import CentralGeneratedAssetRepository, GeneratedProposalEngine
from .user_handbook import UserCollaborationHandbook
from .user_control import UserKnowledgeControlPlane
from .user_knowledge import CentralUserBudgetExceeded, UserKnowledgeGeneratedStrategy
from .method_component_resolver import CentralMethodComponentResolver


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
        self.endpoint_credentials = endpoint_credentials or EndpointCredentialRegistry(self.paths)
        self.scope_directory = GovernedScopeDirectory(self.paths)
        self.scope_projector = GovernedScopeProjector(self.scope_directory)
        self.scope_projector.rebuild_projects(project_records)
        self.generated_repository = CentralGeneratedAssetRepository(
            self.paths,
            scope_directory=self.scope_directory,
        )
        self.proposal_engine = GeneratedProposalEngine(self.generated_repository)
        self.proposal_engine.register_strategy(DesignGeneratedRouteStrategy())
        self.user_knowledge_strategy = UserKnowledgeGeneratedStrategy(
            self.generated_repository,
            scope_directory=self.scope_directory,
        )
        self.proposal_engine.register_strategy(self.user_knowledge_strategy)
        self.artifact_registry = CentralArtifactRegistry(
            self.paths.team_root / "artifact-registry"
        )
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
            component_resolver=self.component_resolver,
        )

    def artifact_principal(
        self,
        principal: AuthenticatedPrincipal,
    ) -> AuthenticatedArtifactPrincipal:
        scopes = self.scope_directory.list_authorized_governed_scopes(
            principal,
            "read",
            limit=500,
        )
        scope_refs = frozenset(
            str(item.get("scope_ref", ""))
            for item in scopes.get("items", [])
            if item.get("scope_ref")
        )
        maintainer_refs = frozenset(
            str(item.get("scope_ref", ""))
            for item in scopes.get("items", [])
            if principal.user_id in set(item.get("owner_user_ids", []))
        )
        scope_acl_versions = {
            str(item.get("scope_ref", "")): int(item.get("acl_version", 0) or 0)
            for item in scopes.get("items", [])
            if item.get("scope_ref") and int(item.get("acl_version", 0) or 0) > 0
        }
        scope_lifecycle_epochs = {
            str(item.get("scope_ref", "")): int(
                item.get("lifecycle_epoch", 0) or 0
            )
            for item in scopes.get("items", [])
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

    def process_once(self, *, limit_per_route: int = 8) -> dict[str, Any]:
        worker_id = f"central_{uuid.uuid4().hex}"
        replay_retention = self.user_knowledge_strategy.budget.prune_replay_results()
        generated: dict[str, Any] = {}
        for route_scope in sorted(self.proposal_engine.strategies):
            completed = 0
            deferred = 0
            retryable = 0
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
                except CentralUserBudgetExceeded as exc:
                    self.proposal_engine.mark_retryable(
                        route_scope,
                        str(proposal["proposal_id"]),
                        lease_token=str(status.get("lease_token", "")),
                        error=f"budget_deferred:{exc}",
                        retry_after_epoch=int(time.time()) + 3600,
                    )
                    deferred += 1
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
                "budget_deferred": deferred,
                "retryable": retryable,
            }

        artifact_claimed = self.artifact_registry.claim_commands(
            worker_id,
            limit=max(1, min(int(limit_per_route), 100)),
        )
        artifact_completed = 0
        for command in artifact_claimed:
            try:
                self.artifact_registry.process_command(
                    str(command["command_id"]),
                    worker_id,
                )
                artifact_completed += 1
            except Exception:
                # The registry owns the durable lease/recovery state. Recovery
                # reclaims the command without inventing a second command.
                continue
        return {
            "status": "ok",
            "generated": generated,
            "replay_retention": replay_retention,
            "artifact": {
                "claimed": len(artifact_claimed),
                "completed": artifact_completed,
            },
        }
