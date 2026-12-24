from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import math
import threading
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
    artifact_steward_batching_enabled,
)
from .artifact_owner_control import CentralArtifactOwnerControl
from .broker import TeamBroker
from .design_canonical import CentralDesignCanonicalDecider
from .design_member_resolver import CentralDesignMemberResolver
from .design_strategy import DesignGeneratedRouteStrategy
from .generated_assets import (
    CentralGeneratedAssetRepository,
    GeneratedDecisionStaleError,
    GeneratedAssetTextQualityError,
    GeneratedProposalEngine,
)
from .user_handbook import UserCollaborationHandbook
from .user_control import UserKnowledgeControlPlane
from .user_knowledge import (
    CentralUserQuotaExceeded,
    UserKnowledgeGeneratedStrategy,
    central_user_budget_limits,
)
from .user_route_permissions import UserDistillationRoutePermissionStore
from .method_component_resolver import CentralMethodComponentResolver
from .public_project_work import PublicProjectWorkService
from datetime import datetime, timezone
from ..contracts.llm_transport import int_env
from .registry import central_steward_batch_size
from .steward_llm import (
    DEFAULT_CANONICAL_LLM_TIMEOUT_SECONDS,
    CentralStewardLLMInvalidResponse,
    CentralStewardLLMUnavailable,
    central_background_timeout,
    central_cli_concurrency,
    central_cli_queue_seconds,
    central_handbook_rerank,
    central_llm_timeout_seconds,
    load_llm_config,
)


CENTRAL_GENERATED_COMMIT_ALLOWANCE_SECONDS = 10


def generated_proposal_lease_seconds(slot_count: int, *, cli_budget: int = 0) -> int:
    """Cover worst-case serialized partition waits plus one commit allowance."""

    if cli_budget:
        return max(300, (2 * cli_budget + CENTRAL_GENERATED_COMMIT_ALLOWANCE_SECONDS) * max(1, slot_count))
    per_slot = (
        math.ceil(
            central_llm_timeout_seconds(
                DEFAULT_CANONICAL_LLM_TIMEOUT_SECONDS
            )
        )
        + CENTRAL_GENERATED_COMMIT_ALLOWANCE_SECONDS
    )
    return max(300, per_slot * max(1, int(slot_count)))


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
        self._cli_source_offset = 0
        supplied_projects = tuple(project_records)
        self.endpoint_credentials = endpoint_credentials or EndpointCredentialRegistry(self.paths)
        if broker is not None:
            self.scope_directory = broker.scope_directory
            self.scope_projector = broker.project_service.scope_projector
            self.project_service = broker.project_service
        else:
            self.scope_directory = GovernedScopeDirectory(self.paths)
            self.scope_projector = GovernedScopeProjector(self.scope_directory)
            self.project_service = None
            self.scope_projector.rebuild_projects(supplied_projects)
        self.artifact_registry = CentralArtifactRegistry(
            self.paths.team_root / "artifact-registry"
        )
        self.generated_repository = CentralGeneratedAssetRepository(
            self.paths,
            scope_directory=self.scope_directory,
        )
        standalone_projects = {
            item.project_id: item for item in supplied_projects
        }
        self.public_project_work = PublicProjectWorkService(
            self.paths,
            scope_directory=self.scope_directory,
            project_provider=(
                self.project_service.registry.find_project
                if self.project_service is not None
                else standalone_projects.get
            ),
            generated_repository=self.generated_repository,
        )
        self.user_route_permissions = UserDistillationRoutePermissionStore(
            self.paths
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
            route_permissions=self.user_route_permissions,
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
            route_permissions=self.user_route_permissions,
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

    def process_fast_once(self, *, limit: int = 100) -> dict[str, Any]:
        """Drain non-LLM Artifact commands without waiting for governance.

        Durable command application, canonical view creation, terminal
        receipts, initial deterministic search documents, and Steward job
        enqueueing all belong to this latency-sensitive plane.  No Central
        Steward request is made here.
        """

        worker_id = f"central_{uuid.uuid4().hex}"
        artifact = self._process_artifact_commands(
            worker_id,
            limit=max(1, min(int(limit), 100)),
        )
        progress = self.public_project_work.process_pending(
            limit=max(1, min(int(limit), 100))
        )
        partial_reasons: list[str] = []
        if int(artifact.get("retryable", 0) or 0) > 0:
            partial_reasons.append("artifact_retryable")
        if progress.get("status") == "partial":
            partial_reasons.append("public_project_work_retryable")
        return {
            "status": "partial" if partial_reasons else "ok",
            "partial_reasons": partial_reasons,
            "artifact": artifact,
            "public_project_work": progress,
        }

    def process_llm_once(
        self,
        *,
        limit_per_route: int = 20,
        max_concurrency: int = 8,
    ) -> dict[str, Any]:
        """Run all Central LLM governance in one bounded concurrency pool.

        Generic Steward, Generated Proposal, and Artifact Steward work are
        independent. They can run at the same time, but the pool is the global
        concurrency limit for this worker pass. Generated and Artifact leases
        are claimed only when an executor slot can start them immediately.
        """

        worker_id = f"central_llm_{uuid.uuid4().hex}"
        limit = max(1, min(int(limit_per_route), 100))
        concurrency = max(1, min(int(max_concurrency), 32, limit))
        config = load_llm_config()
        cli_budget = 0
        batch_size = central_steward_batch_size()
        if config.api_protocol == "codex_cli":
            concurrency = min(concurrency, central_cli_concurrency())
            cli_budget = math.ceil(central_background_timeout(config, DEFAULT_CANONICAL_LLM_TIMEOUT_SECONDS)) + central_cli_queue_seconds()
            batch_size = min(batch_size, int_env(
                "SHARED_CONTEXT_CENTRAL_CLI_BATCH_SIZE", default=3, minimum=1, maximum=8,
            ))
        replay_retention = (
            self.user_knowledge_strategy.budget.prune_replay_results()
        )
        route_scopes = sorted(self.proposal_engine.strategies)
        generated_claimed: dict[str, list[Mapping[str, Any]]] = {
            route_scope: [] for route_scope in route_scopes
        }
        generated: dict[str, Any] = {}
        for route_scope in route_scopes:
            quota_released = 0
            if (
                route_scope == "user_distillation"
                and not bool(
                    central_user_budget_limits(self.paths)[
                        "budget_enabled"
                    ]
                )
            ):
                quota_released = (
                    self.proposal_engine.release_quota_deferred(route_scope)
                )
            generated[route_scope] = {
                "claimed": 0,
                "completed": 0,
                "quota_deferred": 0,
                "quota_released": quota_released,
                "retryable": 0,
                "failed": 0,
            }

        generic = {
            "status": "not_configured",
            "processed": [],
            "remaining_retryable": 0,
        }
        steward_claimed: list[Mapping[str, Any]] = []
        generated_futures: dict[str, list[Any]] = {
            route_scope: [] for route_scope in route_scopes
        }
        generated_partition_locks: dict[
            tuple[str, str], threading.Lock
        ] = {}
        steward_futures: list[Any] = []
        with ThreadPoolExecutor(
            max_workers=concurrency,
            thread_name_prefix="central-llm",
        ) as executor:
            generic_future = None
            if self.broker is not None:
                # Process one configured Generic Steward batch per pass. This
                # prevents a long Generic backlog from serially blocking the
                # Generated and Artifact planes.
                generic_future = executor.submit(
                    self._process_generic_maintenance,
                    min(limit, batch_size),
                )

            immediately_available = concurrency - (
                1 if generic_future is not None else 0
            )
            if immediately_available == 0 and generic_future is not None:
                generic = self._future_mapping_result(
                    generic_future,
                    failure_reason="generic_maintenance_exception",
                )
                generic_future = None
                immediately_available = 1

            remaining_slots = min(limit, immediately_available)
            generated_lease_seconds = generated_proposal_lease_seconds(
                remaining_slots, cli_budget=cli_budget,
            )
            source_order = [
                *(
                    ("generated", route_scope)
                    for route_scope in route_scopes
                ),
                ("artifact", "artifact_steward"),
            ]
            if cli_budget:
                offset = self._cli_source_offset % len(source_order)
                source_order = source_order[offset:] + source_order[:offset]
                self._cli_source_offset = (offset + 1) % len(source_order)
            while remaining_slots > 0:
                claimed_in_round = 0
                for source_kind, source_name in source_order:
                    if remaining_slots <= 0:
                        break
                    if source_kind == "generated":
                        claimed = self.proposal_engine.claim(
                            source_name,
                            worker_id,
                            limit=1,
                            lease_seconds=generated_lease_seconds,
                        )
                        if not claimed:
                            continue
                        item = claimed[0]
                        generated_claimed[source_name].append(item)
                        partition_key = self._generated_partition_key(
                            source_name,
                            item,
                        )
                        partition_lock = generated_partition_locks.setdefault(
                            (source_name, partition_key),
                            threading.Lock(),
                        )
                        generated_futures[source_name].append(
                            executor.submit(
                                self._process_generated_proposal_in_partition,
                                source_name,
                                item,
                                partition_lock,
                            )
                        )
                    else:
                        use_batch = artifact_steward_batching_enabled()
                        steward_batch_limit = (
                            min(limit, batch_size)
                            if use_batch
                            else 1
                        )
                        claimed = self.artifact_registry.claim_steward_jobs(
                            worker_id,
                            limit=steward_batch_limit,
                            fill_remote_batch=use_batch,
                            lease_seconds=max(120, cli_budget + 30),
                        )
                        if not claimed:
                            continue
                        steward_claimed.extend(claimed)
                        if use_batch and len(claimed) > 1:
                            steward_futures.append(
                                executor.submit(
                                    self._process_artifact_steward_job_batch,
                                    claimed,
                                    worker_id,
                                    not cli_budget,
                                )
                            )
                        else:
                            steward_futures.append(
                                executor.submit(
                                    self._process_artifact_steward_job,
                                    claimed[0],
                                    worker_id,
                                )
                            )
                    remaining_slots -= 1
                    claimed_in_round += 1
                if claimed_in_round == 0:
                    break

            if generic_future is not None:
                generic = self._future_mapping_result(
                    generic_future,
                    failure_reason="generic_maintenance_exception",
                )
            for route_scope in route_scopes:
                outcomes = [
                    self._future_string_result(future)
                    for future in generated_futures[route_scope]
                ]
                generated[route_scope].update(
                    {
                        "claimed": len(generated_claimed[route_scope]),
                        "completed": outcomes.count("completed"),
                        "quota_deferred": outcomes.count("quota_deferred"),
                        "retryable": outcomes.count("retryable"),
                        "failed": outcomes.count("failed"),
                    }
                )
            steward_outcomes: list[str] = []
            for future in steward_futures:
                try:
                    batch_outcomes = future.result()
                except Exception:
                    batch_outcomes = ["retryable"]
                if isinstance(batch_outcomes, list):
                    steward_outcomes.extend(str(item) for item in batch_outcomes)
                else:
                    steward_outcomes.append(str(batch_outcomes))

        try:
            handbook_index = self.user_handbook.maintenance_rebuild_if_needed()
        except Exception as exc:
            handbook_index = {
                "status": "error",
                "error_type": type(exc).__name__,
                "reason": str(exc),
            }

        steward = {
            "claimed": len(steward_claimed),
            "completed": steward_outcomes.count("completed"),
            "retryable": steward_outcomes.count("retryable"),
            "superseded": steward_outcomes.count("superseded"),
        }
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
        if any(
            int(item.get("failed", 0) or 0) > 0
            for item in generated.values()
        ):
            partial_reasons.append("generated_failed")
        if int(steward.get("retryable", 0) or 0) > 0:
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
            "artifact_steward": steward,
            "max_concurrency": concurrency,
        }

    def process_once(
        self,
        *,
        limit_per_route: int = 8,
        max_concurrency: int = 8,
    ) -> dict[str, Any]:
        """One explicit full maintenance pass used by tests and CLI flows."""

        fast = self.process_fast_once(limit=limit_per_route)
        llm = self.process_llm_once(
            limit_per_route=limit_per_route,
            max_concurrency=max_concurrency,
        )
        partial_reasons = list(
            dict.fromkeys(
                [
                    *fast.get("partial_reasons", []),
                    *llm.get("partial_reasons", []),
                ]
            )
        )
        return {
            "status": "partial" if partial_reasons else "ok",
            "partial_reasons": partial_reasons,
            "generic": llm["generic"],
            "generated": llm["generated"],
            "user_handbook_index": llm["user_handbook_index"],
            "replay_retention": llm["replay_retention"],
            "artifact": {
                **dict(fast["artifact"]),
                "steward": dict(llm["artifact_steward"]),
            },
            "public_project_work": dict(fast["public_project_work"]),
            "max_concurrency": llm["max_concurrency"],
        }

    def _process_artifact_commands(
        self,
        worker_id: str,
        *,
        limit: int,
    ) -> dict[str, Any]:
        artifact_claimed = self.artifact_registry.claim_commands(
            worker_id,
            limit=limit,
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
        return {
            "claimed": len(artifact_claimed),
            "completed": artifact_completed,
            "retryable": len(artifact_claimed) - artifact_completed,
        }

    def _process_artifact_steward_job_batch(
        self,
        jobs: Sequence[Mapping[str, Any]],
        worker_id: str,
        allow_split: bool = True,
    ) -> list[str]:
        job_ids = [str(job["job_id"]) for job in jobs]
        if not job_ids:
            return []
        if len(job_ids) == 1:
            return [self._process_artifact_steward_job(jobs[0], worker_id)]
        try:
            results = self.artifact_registry.process_steward_job_batch(
                job_ids,
                worker_id,
                batch_limit=central_steward_batch_size(),
                allow_split=allow_split,
            )
        except Exception:
            return ["retryable" for _ in job_ids]
        by_id = {str(item.get("job_id", "")): item for item in results}
        outcomes: list[str] = []
        for job_id in job_ids:
            result = by_id.get(job_id)
            if result is None:
                outcomes.append("retryable")
            elif result.get("state") == "completed":
                outcomes.append(
                    "superseded"
                    if result.get("result_reason") == "superseded"
                    else "completed"
                )
            else:
                outcomes.append("retryable")
        return outcomes

    def _process_artifact_steward_job(
        self,
        job: Mapping[str, Any],
        worker_id: str,
    ) -> str:
        try:
            result = self.artifact_registry.process_steward_job(
                str(job["job_id"]),
                worker_id,
            )
        except Exception:
            return "retryable"
        if result.get("state") == "completed":
            return (
                "superseded"
                if result.get("result_reason") == "superseded"
                else "completed"
            )
        return "retryable"

    def _process_generated_proposal(
        self,
        route_scope: str,
        item: Mapping[str, Any],
    ) -> str:
        proposal = dict(item["proposal"])
        status = dict(item["status"])
        proposal_id = str(proposal["proposal_id"])
        lease_token = str(status.get("lease_token", ""))
        coalesce_seconds = int_env(
            "SHARED_CONTEXT_CENTRAL_PROPOSAL_COALESCE_SECONDS",
            default=0,
            minimum=0,
            maximum=1800,
        )
        if coalesce_seconds > 0 and int(status.get("attempts", 0) or 0) <= 1:
            submitted_raw = str(proposal.get("submitted_at", "")).strip()
            if submitted_raw:
                try:
                    submitted_dt = datetime.fromisoformat(
                        submitted_raw.replace("Z", "+00:00")
                    )
                    if submitted_dt.tzinfo is None:
                        submitted_dt = submitted_dt.replace(tzinfo=timezone.utc)
                    ready_epoch = int(submitted_dt.timestamp()) + coalesce_seconds
                    if ready_epoch > int(time.time()):
                        self.proposal_engine.mark_retryable(
                            route_scope,
                            proposal_id,
                            lease_token=lease_token,
                            error="proposal_coalesce_window",
                            retry_after_epoch=ready_epoch,
                        )
                        return "retryable"
                except ValueError:
                    pass
        try:
            principal = (
                self.endpoint_credentials.principal_for_registered_endpoint(
                    str(proposal.get("origin_endpoint_id", ""))
                )
            )
            if principal.user_id != proposal.get("owner_user_id"):
                raise PermissionError("proposal_owner_endpoint_mismatch")
            self.proposal_engine.process(
                principal,
                proposal_id,
                route_scope=route_scope,
                lease_token=lease_token,
            )
            return "completed"
        except CentralUserQuotaExceeded as exc:
            self.proposal_engine.mark_retryable(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                error=f"quota_deferred:{exc}",
                retry_after_epoch=int(time.time()) + 3600,
            )
            return "quota_deferred"
        except CentralStewardLLMUnavailable as exc:
            return self._retry_generated_transient(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                error=exc,
                status=status,
            )
        except CentralStewardLLMInvalidResponse as exc:
            return self._retry_generated_transient(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                error=exc,
                status=status,
            )
        except GeneratedDecisionStaleError as exc:
            return self._retry_generated_transient(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                error=exc,
                status=status,
            )
        except (TimeoutError, OSError, GeneratedAssetTextQualityError) as exc:
            return self._retry_generated_transient(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                error=exc,
                status=status,
            )
        except Exception as exc:
            self.proposal_engine.mark_failed(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                error=f"{type(exc).__name__}:{exc}",
            )
            return "failed"

    @staticmethod
    def _generated_retry_after_epoch(status: Mapping[str, Any]) -> int:
        attempts = max(1, int(status.get("attempts", 1) or 1))
        delay = min(3600, 60 * (2 ** min(6, attempts - 1)))
        return int(time.time()) + delay

    def _retry_generated_transient(
        self,
        route_scope: str,
        proposal_id: str,
        *,
        lease_token: str,
        error: BaseException,
        status: Mapping[str, Any],
    ) -> str:
        error_text = f"{type(error).__name__}:{error}"
        self.proposal_engine.mark_retryable(
            route_scope,
            proposal_id,
            lease_token=lease_token,
            error=error_text,
            retry_after_epoch=self._generated_retry_after_epoch(status),
        )
        return "retryable"

    def _generated_partition_key(
        self,
        route_scope: str,
        item: Mapping[str, Any],
    ) -> str:
        proposal = dict(item.get("proposal", {}))
        proposal_id = str(proposal.get("proposal_id", ""))
        try:
            principal = (
                self.endpoint_credentials.principal_for_registered_endpoint(
                    str(proposal.get("origin_endpoint_id", ""))
                )
            )
            if principal.user_id != proposal.get("owner_user_id"):
                raise PermissionError("proposal_owner_endpoint_mismatch")
            strategy = self.proposal_engine.strategies[route_scope]
            partition_key = str(
                strategy.partition_key(proposal, principal)
            )
            if not partition_key:
                raise ValueError("generated_strategy_partition_key_required")
            return partition_key
        except Exception:
            # Invalid proposals still need the normal processor to persist a
            # retryable error. Isolating them by proposal id prevents an
            # invalid partition hint from blocking unrelated valid work.
            return f"invalid:{proposal_id}"

    def _process_generated_proposal_in_partition(
        self,
        route_scope: str,
        item: Mapping[str, Any],
        partition_lock: threading.Lock,
    ) -> str:
        with partition_lock:
            return self._process_generated_proposal(route_scope, item)

    def _process_generic_maintenance(self, limit: int) -> dict[str, Any]:
        if self.broker is None:
            return {
                "status": "not_configured",
                "processed": [],
                "remaining_retryable": 0,
            }
        return self.broker.process_internal_maintenance_jobs(limit=limit)

    @staticmethod
    def _future_string_result(future: Any) -> str:
        try:
            return str(future.result())
        except Exception:
            return "retryable"

    @staticmethod
    def _future_mapping_result(
        future: Any,
        *,
        failure_reason: str,
    ) -> dict[str, Any]:
        try:
            return dict(future.result())
        except Exception as exc:
            return {
                "status": "error",
                "reason": failure_reason,
                "error_type": type(exc).__name__,
                "error": str(exc),
                "processed": [],
                "remaining_retryable": 1,
            }
