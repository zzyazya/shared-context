from __future__ import annotations

from concurrent.futures import (
    CancelledError,
    Future,
    ThreadPoolExecutor,
    TimeoutError as FutureTimeout,
)
from dataclasses import dataclass, replace
import json
import math
from threading import BoundedSemaphore, Lock
import time
from typing import Any, Callable, Iterable, Mapping

from shared_context.contracts.http_client import (
    RequestBudget,
    RequestBudgetExceeded,
    request_budget_scope,
)
from shared_context.contracts.design_subject_resolution import (
    normalize_design_subject_identity,
)
from shared_context.contracts.utils import sha256_text

from ..application.contracts import CheckpointDeclaration
from ..domain.application_cursor import (
    ApplicationCursor,
    PublicWorkPulseCursorPayload,
    VerificationPolicyProof,
    VerificationSweepCursorPayload,
)
from ..domain.consumption_envelope import ConsumptionEnvelope
from ..domain.evidence_binding import ContextLease, EvidenceBinding
from ..domain.mode_instance import (
    ModeInstance,
    ProfessionalLensModePayload,
    normalize_professional_lens_focus_identity as _focus_key,
)
from ..domain.notification_decision import NotificationOpportunity
from ..domain.task_aggregate import ADAPTER_FAILURE_INVALIDATION_PREFIX
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..ports.consumption import (
    DesignSubjectResolutionRequest,
    RecallRequest,
    UsagePorts,
)
from ..profiles.consumption_profiles import ConsumptionProfileRegistry
from ..route_adapters.base import (
    AdapterInput,
    AdapterResult,
    MatchResult,
    QueryPlan,
    RouteConsumptionAdapter,
)
from ..route_adapters.design_decision import DesignDecisionAdapter
from ..route_adapters.professional_lens import UserProfessionalLensAdapter
from ..route_adapters.project_context import ProjectContextAdapter
from ..route_adapters.public_work import PublicWorkAdapter
from ..route_adapters.shared import source_applicability_candidate_fields
from .intervention_policy import InterventionDecision, InterventionPolicy
from .recall_query import compose_declaration_search_query
from .completion_verification import evaluate_completion_verification
from .delivery_policy import envelope_is_agent_deliverable
from .evidence_composer import CrossRouteComposition, EvidenceComposer
from .task_scope import declaration_applicability_scope
from .verification_sweep import (
    VERIFICATION_SWEEP_ROUTES,
    VerificationPolicyProofBindingError,
    VerificationSweepTarget,
    advance_verification_sweep,
    ordered_pending_sweep_targets,
    prepare_verification_sweep,
    rotate_verification_sweep,
    verification_completion_conflicts,
    verification_lens_conflict_target_keys,
    verification_official_conflict_target_keys,
    verification_policy_proof,
    verification_target_key,
)

class ExecutorCapacityExceeded(RuntimeError):
    """The bounded authority-read executor has no running/queue capacity."""


class BoundedExecutor:
    """Thread executor with a hard bound across running and queued work."""

    def __init__(
        self,
        *,
        max_workers: int,
        max_pending: int,
        thread_name_prefix: str = "assist-authority-read",
    ) -> None:
        workers = int(max_workers)
        pending = int(max_pending)
        if workers < 1 or pending < 0:
            raise ValueError("bounded_executor_capacity_invalid")
        self.max_workers = workers
        self.max_pending = pending
        self.capacity = workers + pending
        self._permits = BoundedSemaphore(self.capacity)
        self._executor = ThreadPoolExecutor(
            max_workers=workers,
            thread_name_prefix=thread_name_prefix,
        )
        self._state_lock = Lock()
        self._in_flight = 0
        self._peak_in_flight = 0

    def submit(
        self,
        function: Callable[..., Any],
        /,
        *args: Any,
        **kwargs: Any,
    ) -> Future[Any]:
        if not self._permits.acquire(blocking=False):
            raise ExecutorCapacityExceeded(
                "assist_authority_read_capacity_exhausted"
            )
        with self._state_lock:
            self._in_flight += 1
            self._peak_in_flight = max(
                self._peak_in_flight,
                self._in_flight,
            )
        try:
            future = self._executor.submit(function, *args, **kwargs)
        except BaseException:
            self._release_permit()
            raise
        future.add_done_callback(lambda _future: self._release_permit())
        return future

    def _release_permit(self) -> None:
        with self._state_lock:
            self._in_flight -= 1
        self._permits.release()

    def snapshot(self) -> dict[str, int]:
        with self._state_lock:
            return {
                "capacity": self.capacity,
                "in_flight": self._in_flight,
                "peak_in_flight": self._peak_in_flight,
            }

    def shutdown(
        self,
        *,
        wait: bool = True,
        cancel_futures: bool = False,
    ) -> None:
        self._executor.shutdown(
            wait=wait,
            cancel_futures=cancel_futures,
        )


# Every production authority read is budget-aware.  The global pool is bounded
# across both active and queued jobs, so repeated timed-out checkpoints cannot
# build an unbounded queue or permanently starve later agent turns.
_READ_EXECUTOR = BoundedExecutor(max_workers=12, max_pending=12)

_ACTION_LIKE_DESIGN_CAPABILITIES = frozenset(
    {"apply", "review_against", "watch_delta", "verify_against"}
)


def _route_dependency_coverage(
    adapter: RouteConsumptionAdapter,
    plan: QueryPlan,
    result: AdapterResult,
    *,
    bindings: tuple[EvidenceBinding, ...],
    envelopes: tuple[ConsumptionEnvelope, ...],
    declaration: CheckpointDeclaration,
) -> str:
    if not plan.required or result.dependency_requirement == "not_required":
        return "not_required"
    if result.query_status in {"partial", "pending"}:
        return "unresolved"
    if adapter.profile.authority_domain == "design_decision":
        required_subject_refs = {
            item.subject_ref
            for item in declaration.consumption_request.required_subjects
            if item.authority_domain == "design_decision"
        }
        if required_subject_refs:
            covered_subject_refs = {
                coverage.subject_ref
                for binding in bindings
                if binding.route_scope == adapter.profile.route_scope
                and binding.state == "valid"
                for coverage in binding.subject_coverage
            }
            if not required_subject_refs.issubset(covered_subject_refs):
                return "unresolved"
    if any(
        envelope.profile_id == adapter.profile.profile_id
        for envelope in envelopes
    ):
        return "satisfied_by_delivery"
    if any(
        binding.route_scope == adapter.profile.route_scope
        and binding.state == "valid"
        for binding in bindings
    ):
        return "satisfied_by_valid_binding"
    if result.query_status in {"changed", "not_modified", "verified"}:
        return "satisfied_by_query"
    return "unresolved"


@dataclass(frozen=True)
class KernelDecision:
    lease: ContextLease
    new_bindings: tuple[EvidenceBinding, ...]
    modes: tuple[ModeInstance, ...]
    cursors: tuple[ApplicationCursor, ...]
    envelopes: tuple[ConsumptionEnvelope, ...]
    skipped: tuple[dict[str, Any], ...]
    conflicts: tuple[dict[str, Any], ...]
    recheck_conditions: tuple[dict[str, Any], ...]
    lease_status: str
    intervention: InterventionDecision
    query_statuses: tuple[dict[str, str], ...]
    verification_outcome: VerificationOutcome
    policy_signals: tuple[NotificationOpportunity, ...]


class RouteAdapterRegistry:
    def __init__(
        self,
        adapters: Iterable[RouteConsumptionAdapter],
        profiles: ConsumptionProfileRegistry,
    ) -> None:
        values = tuple(adapters)
        by_profile = {item.profile.profile_id: item for item in values}
        if len(by_profile) != len(values):
            raise ValueError("route_adapter_profile_duplicate")
        missing = [
            profile.profile_id
            for profile in profiles.all()
            if profile.profile_id not in by_profile
        ]
        if missing:
            raise ValueError("route_adapter_missing:" + ",".join(missing))
        for adapter in values:
            for method in ("match", "plan_query", "consume", "invalidate", "compose"):
                if not callable(getattr(adapter, method, None)):
                    raise ValueError(
                        f"route_adapter_spi_incomplete:{adapter.profile.profile_id}:{method}"
                    )
        self._values = values

    def all(self) -> tuple[RouteConsumptionAdapter, ...]:
        return self._values


class ConsumptionKernel:
    def __init__(
        self,
        ports: UsagePorts,
        *,
        profiles: ConsumptionProfileRegistry | None = None,
        adapters: tuple[RouteConsumptionAdapter, ...] | None = None,
        intervention_policy: InterventionPolicy | None = None,
        evidence_composer: EvidenceComposer | None = None,
        soft_timeout_seconds: float = 1.5,
        hard_timeout_seconds: float = 4.0,
        explanation_soft_timeout_seconds: float | None = None,
        explanation_hard_timeout_seconds: float | None = None,
        monotonic: Any = time.monotonic,
        read_executor: BoundedExecutor | None = None,
    ) -> None:
        if not 0 < float(soft_timeout_seconds) <= float(hard_timeout_seconds):
            raise ValueError("assist_checkpoint_timeout_budget_invalid")
        self.ports = ports
        self.profiles = profiles or ConsumptionProfileRegistry()
        actual = adapters or (
            ProjectContextAdapter(ports.exact_read),
            DesignDecisionAdapter(ports.exact_read),
            UserProfessionalLensAdapter(ports.handbook),
            PublicWorkAdapter(ports.progress),
        )
        self.adapters = RouteAdapterRegistry(actual, self.profiles)
        self.intervention_policy = intervention_policy or InterventionPolicy()
        self.evidence_composer = evidence_composer or EvidenceComposer()
        self.soft_timeout_seconds = float(soft_timeout_seconds)
        self.hard_timeout_seconds = float(hard_timeout_seconds)
        self.explanation_soft_timeout_seconds = float(
            soft_timeout_seconds
            if explanation_soft_timeout_seconds is None
            else explanation_soft_timeout_seconds
        )
        self.explanation_hard_timeout_seconds = float(
            hard_timeout_seconds
            if explanation_hard_timeout_seconds is None
            else explanation_hard_timeout_seconds
        )
        if not (
            math.isfinite(self.explanation_soft_timeout_seconds)
            and math.isfinite(self.explanation_hard_timeout_seconds)
            and 0 < self.explanation_soft_timeout_seconds <= self.explanation_hard_timeout_seconds
        ):
            raise ValueError("assist_explanation_timeout_budget_invalid")
        self.monotonic = monotonic
        self.read_executor = read_executor or _READ_EXECUTOR

    @staticmethod
    def _recall_query(
        declaration: CheckpointDeclaration,
        semantic_dependencies: Iterable[str] | None = None,
    ) -> str:
        return compose_declaration_search_query(
            declaration,
            reason_prefix="assist_recall_query",
            semantic_dependencies=semantic_dependencies,
        ).value

    @staticmethod
    def _matched_semantic_dependencies(
        declaration: CheckpointDeclaration,
        matched: Iterable[
            tuple[RouteConsumptionAdapter, MatchResult, QueryPlan]
        ],
    ) -> tuple[str, ...]:
        offered = {
            dependency
            for adapter, _match, _plan in matched
            for dependency in adapter.profile.semantic_dependencies
        }
        return tuple(
            item
            for item in dict.fromkeys(
                (
                    *declaration.semantic_admission.context_dependencies,
                    *declaration.context_needs,
                )
            )
            if item in offered
        )

    @staticmethod
    def _binding_candidates(aggregate: Any) -> tuple[dict[str, Any], ...]:
        result: list[dict[str, Any]] = []
        for item in aggregate.context_lease.bindings:
            if item.state not in {"valid", "dirty"}:
                continue
            result.append(ConsumptionKernel._binding_candidate(item))
        return tuple(result)

    @staticmethod
    def _binding_candidate(
        binding: EvidenceBinding,
        *,
        verification_target_key: str = "",
    ) -> dict[str, Any]:
        candidate = {
            "resource_id": binding.resource_id,
            "resource_type": binding.resource_kind,
            "route_scope": binding.route_scope,
            "exact_selector": dict(binding.exact_selector),
            "summary": "已加载证据需要在完成声明前重新复核。",
            "covered_context_types": list(binding.covered_context_types),
            **source_applicability_candidate_fields(
                binding.source_applicability
            ),
            "_assist_binding_id": binding.binding_id,
            "_assist_revalidation": True,
            "_assist_coverage_key": binding.coverage_key,
            "_assist_usage_role": binding.usage_role,
        }
        if verification_target_key:
            candidate["_assist_verification_target_key"] = (
                verification_target_key
            )
        return candidate

    @staticmethod
    def _design_reference_selectors(
        declaration: CheckpointDeclaration, aggregate: Any
    ) -> tuple[dict[str, Any], ...]:
        """Carry prior source hints; the reader must recheck their authority."""

        if (
            declaration.checkpoint_type == "verify"
            or not declaration.consumption_request.is_explanation_only
        ):
            return ()
        subjects = {
            normalize_design_subject_identity(item.identity_value)
            for item in declaration.consumption_request.required_subjects
            if item.authority_domain == "design_decision"
        }
        result: dict[str, dict[str, Any]] = {}
        for binding in aggregate.context_lease.bindings:
            if (
                binding.route_scope != "design_thinking"
                or binding.state not in {"valid", "dirty", "invalid"}
                or not any(
                    normalize_design_subject_identity(item.canonical_name) in subjects
                    or normalize_design_subject_identity(item.identity_value) in subjects
                    for item in binding.subject_coverage
                )
            ):
                continue
            selector = dict(binding.exact_selector)
            result[json.dumps(selector, sort_keys=True)] = selector
        return tuple(result.values())[:32]

    @staticmethod
    def _verification_candidates(
        aggregate: Any,
        targets: tuple[VerificationSweepTarget, ...],
    ) -> tuple[dict[str, Any], ...]:
        bindings = {
            item.binding_id: item for item in aggregate.context_lease.bindings
        }
        return tuple(
            ConsumptionKernel._binding_candidate(
                bindings[item.binding_id],
                verification_target_key=item.target_key,
            )
            for item in targets
            if item.binding_id in bindings
        )

    @staticmethod
    def _fence_binding_applicability(
        declaration: CheckpointDeclaration,
        aggregate: Any,
    ) -> tuple[Any, tuple[str, ...]]:
        """Remove coverage before any read when declaration scope changed.

        Mismatched evidence becomes dirty rather than immediately invalid so
        an exact selector can still be revalidated under the new scope in the
        same checkpoint.  The refreshed Binding receives a new immutable
        identity; if revalidation does not succeed, dirty evidence contributes
        no coverage and Completion remains fail-closed.
        """

        scope = declaration_applicability_scope(declaration)
        # A Professional Lens is explicitly scoped to the current Assist task,
        # not to one turn's goal wording, action list, or output label.  A real
        # task boundary is represented by a new task generation; selector and
        # permission invalidations independently dirty both its Mode and
        # Binding.  Keep a clean active Lens across an ordinary replan so that
        # persistent use does not become a Handbook search on every turn.
        transition_focus = _focus_key(
            declaration.consumption_request.team_method_focus.identity_value
        )
        transitioning_lenses = {
            (command.subject_user_id, transition_focus)
            for command in declaration.consumption_request.mode_commands
            if command.operation in {"pause", "close"}
        }
        bindings_by_id = {
            item.binding_id: item
            for item in aggregate.context_lease.bindings
        }
        current_modules = {
            item.casefold()
            for item in declaration.task_understanding.modules
        }
        current_users = {
            item.casefold()
            for item in declaration.task_understanding.users
        }
        task_persistent_binding_ids: set[str] = set()
        if declaration.checkpoint_type == "replan":
            for mode in aggregate.mode_instances:
                subject_user_id = str(
                    getattr(mode.payload, "subject_user_id", "")
                )
                focus_identity = (
                    _focus_key(mode.payload.focus_identity)
                    if isinstance(mode.payload, ProfessionalLensModePayload)
                    else ""
                )
                target_modules = {
                    item.casefold() for item in mode.targets.modules
                }
                target_members = {
                    item.casefold() for item in mode.targets.member_ids
                }
                if (
                    mode.state in {
                        "pending_delivery",
                        "active",
                        "paused",
                    }
                    and mode.mode_kind == "professional_lens"
                    and set(mode.expires_on).issubset(
                        {
                            "task_changed",
                            "user_disabled",
                            "permission_changed",
                            "selector_stale",
                        }
                    )
                    and (subject_user_id, focus_identity)
                    not in transitioning_lenses
                    and not (
                        target_modules
                        and current_modules
                        and target_modules.isdisjoint(current_modules)
                    )
                    and not (
                        target_members
                        and current_users
                        and target_members.isdisjoint(current_users)
                    )
                ):
                    for binding_id in mode.evidence_binding_ids:
                        binding = bindings_by_id.get(binding_id)
                        if binding is None:
                            continue
                        if (
                            binding.applicability_scope.workspace_id
                            != scope.workspace_id
                            or binding.applicability_scope.project_id
                            != scope.project_id
                        ):
                            continue
                        task_persistent_binding_ids.add(binding_id)
            public_work_cursor = next(
                (
                    item
                    for item in aggregate.application_cursors
                    if item.cursor_kind == "public_work_pulse"
                    and item.state in {"active", "dirty", "paused"}
                    and isinstance(
                        item.payload, PublicWorkPulseCursorPayload
                    )
                    and item.payload.known_work_view_token is not None
                ),
                None,
            )
            public_work_recheck = bool(
                public_work_cursor is not None
                and (
                    "watch_delta"
                    in declaration.consumption_request.capabilities
                    or public_work_cursor.state in {"dirty", "paused"}
                )
            )
            if public_work_cursor is not None and public_work_recheck:
                payload = public_work_cursor.payload
                baseline = payload.query_baseline
                declared_focus = {
                    kind: tuple(
                        dict.fromkeys(
                            selector.object_id
                            for selector in declaration.consumption_request.work_focus_selectors
                            if selector.object_kind == kind
                        )
                    )
                    for kind in (
                        "workstream",
                        "feature",
                        "work_package",
                    )
                }
                baseline_focus = (
                    baseline.focus_workstream_ids,
                    baseline.focus_feature_ids,
                    baseline.focus_work_package_ids,
                )
                explicit_focus = bool(
                    declaration.consumption_request.work_focus_selectors
                )
                explicit_watch = bool(
                    "watch_delta"
                    in declaration.consumption_request.capabilities
                )
                scope_assertion_matches = bool(
                    declaration.consumption_request.result_extent
                    == baseline.result_extent
                    and (
                        not explicit_focus
                        or (
                            declared_focus["workstream"],
                            declared_focus["feature"],
                            declared_focus["work_package"],
                        )
                        == baseline_focus
                    )
                )
                if (
                    payload.project_id == scope.project_id
                    and (explicit_watch or scope_assertion_matches)
                ):
                    task_persistent_binding_ids.update(
                        binding_id
                        for binding_id in payload.work_item_binding_ids
                        if (
                            binding_id in bindings_by_id
                            and bindings_by_id[binding_id].route_scope
                            == "public_project_work_progress"
                        )
                    )
        mismatched_ids = tuple(
            item.binding_id
            for item in aggregate.context_lease.bindings
            if item.state in {"valid", "dirty"}
            and item.applicability_scope != scope
            and item.binding_id not in task_persistent_binding_ids
        )
        if not mismatched_ids:
            return aggregate, ()
        mismatched = set(mismatched_ids)
        bindings = tuple(
            item.transition("dirty")
            if item.binding_id in mismatched and item.state == "valid"
            else item
            for item in aggregate.context_lease.bindings
        )
        modes = tuple(
            item.transition("dirty")
            if item.state == "active"
            and mismatched.intersection(item.evidence_binding_ids)
            else item
            for item in aggregate.mode_instances
        )
        cursors: list[ApplicationCursor] = []
        sweep_scope_changed = any(
            item.binding_id in mismatched
            and item.route_scope in VERIFICATION_SWEEP_ROUTES
            for item in aggregate.context_lease.bindings
        )
        for item in aggregate.application_cursors:
            referenced = mismatched.intersection(
                getattr(item.payload, "work_item_binding_ids", ())
            )
            if (
                item.cursor_kind == "verification_sweep"
                and sweep_scope_changed
                and item.state != "closed"
            ):
                cursors.append(
                    item.transition("dirty")
                    if item.state in {"active", "paused"}
                    else item
                )
                continue
            if not referenced or item.state == "closed":
                cursors.append(item)
                continue
            updated = (
                item.transition("dirty")
                if item.state in {"active", "paused"}
                else item
            )
            if isinstance(updated.payload, PublicWorkPulseCursorPayload):
                updated = replace(
                    updated,
                    payload=replace(
                        updated.payload,
                        known_work_view_token=None,
                        work_item_binding_ids=(),
                        traversal=None,
                    ),
                )
            cursors.append(updated)
        return (
            replace(
                aggregate,
                context_lease=aggregate.context_lease.replace_bindings(bindings),
                mode_instances=modes,
                application_cursors=tuple(cursors),
            ),
            mismatched_ids,
        )

    @staticmethod
    def _merge_candidates(
        existing_candidates: tuple[dict[str, Any], ...],
        recalled_candidates: tuple[dict[str, Any], ...],
    ) -> tuple[dict[str, Any], ...]:
        values: list[dict[str, Any]] = []
        seen: dict[str, int] = {}
        recalled = tuple(
            {
                **{
                    name: value
                    for name, value in item.items()
                    if not str(name).startswith("_assist_")
                },
                "_assist_recalled_current": True,
            }
            for item in recalled_candidates
        )
        for group in (existing_candidates, recalled):
            for item in group:
                selector = item.get("exact_selector", {})
                key = repr(
                    (
                        item.get("route_scope", ""),
                        sorted(selector.items())
                        if isinstance(selector, Mapping)
                        else selector,
                    )
                )
                if key in seen:
                    index = seen[key]
                    current = values[index]
                    if (
                        current.get("_assist_revalidation") is True
                        and item.get("_assist_recalled_current") is True
                    ):
                        assist_metadata = {
                            name: value
                            for name, value in current.items()
                            if str(name).startswith("_assist_")
                        }
                        values[index] = {
                            **current,
                            **item,
                            **assist_metadata,
                            "_assist_recalled_current": True,
                        }
                    continue
                seen[key] = len(values)
                values.append(item)
        return tuple(values)

    @staticmethod
    def _merge_bindings(
        current: tuple[EvidenceBinding, ...],
        new: tuple[EvidenceBinding, ...],
    ) -> tuple[EvidenceBinding, ...]:
        if not new:
            return current
        replacement_coverage = {
            (item.route_scope, item.coverage_key, item.fragment_locator)
            for item in new
        }
        replacement_lineage = {
            (
                item.route_scope,
                item.resource_kind,
                item.resource_id,
                item.fragment_locator,
            )
            for item in new
        }
        replacement_ids = {item.binding_id for item in new}
        values: list[EvidenceBinding] = []
        for item in current:
            if item.binding_id in replacement_ids:
                continue
            if (
                (
                    item.route_scope,
                    item.coverage_key,
                    item.fragment_locator,
                )
                in replacement_coverage
                or (
                    item.route_scope,
                    item.resource_kind,
                    item.resource_id,
                    item.fragment_locator,
                )
                in replacement_lineage
            ):
                # Evidence identity and fences are immutable.  A newer exact
                # selector retires the previous Binding in place so Ledger
                # references remain traceable; it never deletes history from
                # the Aggregate or silently advances the old selector.
                values.append(
                    item.transition("invalid")
                    if item.state in {"valid", "dirty"}
                    else item
                )
                continue
            values.append(item)
        values.extend(new)
        return tuple(values)

    @staticmethod
    def _mode_key(item: ModeInstance) -> tuple[str, str, str]:
        subject = (
            item.payload.subject_user_id
            if isinstance(item.payload, ProfessionalLensModePayload)
            else ""
        )
        focus_identity = (
            _focus_key(item.payload.focus_identity)
            if isinstance(item.payload, ProfessionalLensModePayload)
            else ""
        )
        return item.mode_kind, subject, focus_identity

    @classmethod
    def _merge_modes(
        cls,
        current: tuple[ModeInstance, ...],
        new: tuple[ModeInstance, ...],
    ) -> tuple[ModeInstance, ...]:
        if not new:
            return current
        keys = {cls._mode_key(item) for item in new}
        replacement_ids = {item.mode_instance_id for item in new}
        values: list[ModeInstance] = []
        for item in current:
            if item.mode_instance_id in replacement_ids:
                continue
            if cls._mode_key(item) in keys and item.state != "closed":
                # Re-activating the same semantic mode with a new selector or
                # activation boundary closes the old instance atomically.  It
                # must remain in the Aggregate for receipts and auditability.
                values.append(item.transition("closed"))
            else:
                values.append(item)
        values.extend(new)
        return tuple(values)

    @staticmethod
    def _cursor_key(item: ApplicationCursor) -> tuple[str, str]:
        project_id = (
            item.payload.project_id
            if isinstance(item.payload, PublicWorkPulseCursorPayload)
            else ""
        )
        semantic_key = (
            str(item.payload.task_generation)
            if isinstance(item.payload, VerificationSweepCursorPayload)
            else project_id
        )
        return item.cursor_kind, semantic_key

    @classmethod
    def _merge_cursors(
        cls,
        current: tuple[ApplicationCursor, ...],
        new: tuple[ApplicationCursor, ...],
    ) -> tuple[ApplicationCursor, ...]:
        if not new:
            return current
        keys = {cls._cursor_key(item) for item in new}
        return tuple(item for item in current if cls._cursor_key(item) not in keys) + new

    @staticmethod
    def _finalize_scope_mismatch_bindings(
        aggregate: Any,
        merged: tuple[EvidenceBinding, ...],
        accepted_new: tuple[EvidenceBinding, ...],
        reset_binding_ids: tuple[str, ...],
    ) -> tuple[tuple[EvidenceBinding, ...], tuple[EvidenceBinding, ...]]:
        """Retire old-scope evidence after its one atomic replacement chance.

        A scope-fenced Binding may be used as the Exact selector during this
        checkpoint, but it must never remain dirty forever.  A valid immutable
        replacement keeps the lineage alive; otherwise the old incarnation is
        made invalid while the Sweep retains only its selector-based target.
        """

        reset = set(reset_binding_ids)
        if not reset:
            return merged, ()
        old_by_id = {
            item.binding_id: item for item in aggregate.context_lease.bindings
            if item.binding_id in reset
        }
        replacements: set[str] = set()
        for binding_id, old in old_by_id.items():
            if any(
                item.state == "valid"
                and item.binding_id != binding_id
                and item.route_scope == old.route_scope
                and item.resource_kind == old.resource_kind
                and item.resource_id == old.resource_id
                and item.fragment_locator == old.fragment_locator
                for item in accepted_new
            ):
                replacements.add(binding_id)
        invalidated: list[EvidenceBinding] = []
        finalized: list[EvidenceBinding] = []
        for item in merged:
            if (
                item.binding_id in reset
                and item.binding_id not in replacements
                and item.state in {"valid", "dirty"}
            ):
                item = item.transition("invalid")
                invalidated.append(item)
            finalized.append(item)
        return tuple(finalized), tuple(invalidated)

    @staticmethod
    def _advance_sweep_after_delivery(
        cursor: ApplicationCursor,
        declaration: CheckpointDeclaration,
        results: tuple[tuple[RouteConsumptionAdapter, AdapterResult], ...],
        delivered_envelopes: tuple[ConsumptionEnvelope, ...],
        rejected_envelope_ids: frozenset[str],
        dispatched_by_route: dict[str, tuple[str, ...]],
        dispatched_targets: tuple[VerificationSweepTarget, ...],
        accepted_bindings: tuple[EvidenceBinding, ...],
    ) -> tuple[
        ApplicationCursor,
        tuple[dict[str, Any], ...],
        tuple[dict[str, Any], ...],
        tuple[VerificationOutcome, ...],
        bool,
    ]:
        if not isinstance(cursor.payload, VerificationSweepCursorPayload):
            raise ValueError("verification_sweep_cursor_payload_required")
        delivered = {
            item.envelope_id: item for item in delivered_envelopes
        }
        allowed = set(cursor.payload.pending_target_keys)
        target_by_key = {
            item.target_key: item for item in dispatched_targets
        }
        accepted_binding_by_id = {
            item.binding_id: item for item in accepted_bindings
        }
        proof_by_key: dict[str, VerificationPolicyProof] = {}
        invalid_target_keys: set[str] = set()
        seen_advancement_keys: set[str] = set()
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        outcomes: list[VerificationOutcome] = []
        budget_rejected = False
        malformed = False
        proof_too_large = False
        envelope_not_delivered = False
        for adapter, result in results:
            result_binding_ids = {
                item.binding_id for item in result.bindings
            }
            result_envelope_ids = {
                item.envelope_id for item in result.envelopes
            }
            for advancement in result.verification_advancements:
                if advancement.target_key in seen_advancement_keys:
                    malformed = True
                    invalid_target_keys.add(advancement.target_key)
                    proof_by_key.pop(advancement.target_key, None)
                    skipped.append(
                        {
                            "route_scope": "verification_sweep",
                            "reason": "verification_advancement_duplicate",
                            "target_key": advancement.target_key,
                        }
                    )
                    continue
                seen_advancement_keys.add(advancement.target_key)
                target = target_by_key.get(advancement.target_key)
                expected_route = (
                    target.route_scope if target is not None else ""
                )
                if (
                    advancement.target_key not in allowed
                    or target is None
                    or advancement.target_key
                    not in dispatched_by_route.get(expected_route, ())
                    or adapter.profile.route_scope != expected_route
                ):
                    malformed = True
                    invalid_target_keys.add(advancement.target_key)
                    skipped.append(
                        {
                            "route_scope": "verification_sweep",
                            "reason": "verification_advancement_not_dispatched",
                            "target_key": advancement.target_key,
                        }
                    )
                    continue
                envelope = delivered.get(advancement.envelope_id)
                if envelope is None:
                    if advancement.envelope_id in rejected_envelope_ids:
                        budget_rejected = True
                    else:
                        envelope_not_delivered = True
                        skipped.append(
                            {
                                "route_scope": "verification_sweep",
                                "reason": (
                                    "verification_advancement_envelope_not_delivered"
                                ),
                                "target_key": advancement.target_key,
                                "envelope_id": advancement.envelope_id,
                            }
                        )
                    continue
                binding = accepted_binding_by_id.get(
                    advancement.binding_id
                )
                profile_matches = (
                    envelope.profile_id == adapter.profile.profile_id
                    and envelope.payload_type == adapter.profile.payload_type
                    and envelope.authority_domain
                    == adapter.profile.authority_domain
                )
                binding_matches = bool(
                    binding is not None
                    and advancement.binding_id in result_binding_ids
                    and advancement.envelope_id in result_envelope_ids
                    and binding.route_scope == expected_route
                    and binding.resource_kind
                    in adapter.profile.resource_kinds
                    and verification_target_key(
                        binding,
                        route_semantic_key=target.route_semantic_key,
                    )
                    == advancement.target_key
                )
                if (
                    advancement.binding_id
                    not in envelope.evidence_binding_ids
                    or not profile_matches
                    or not binding_matches
                ):
                    malformed = True
                    invalid_target_keys.add(advancement.target_key)
                    skipped.append(
                        {
                            "route_scope": "verification_sweep",
                            "reason": "verification_advancement_binding_mismatch",
                            "target_key": advancement.target_key,
                            "envelope_id": advancement.envelope_id,
                        }
                    )
                    continue
                try:
                    proof_by_key[advancement.target_key] = (
                        verification_policy_proof(
                            advancement.target_key,
                            envelope,
                            binding,
                        )
                    )
                except VerificationPolicyProofBindingError as exc:
                    malformed = True
                    invalid_target_keys.add(advancement.target_key)
                    skipped.append(
                        {
                            "route_scope": "verification_sweep",
                            "reason": str(exc),
                            "target_key": advancement.target_key,
                        }
                    )
                except (TypeError, ValueError):
                    proof_too_large = True
                    invalid_target_keys.add(advancement.target_key)
                    skipped.append(
                        {
                            "route_scope": "verification_sweep",
                            "reason": "verification_policy_proof_unbounded",
                            "target_key": advancement.target_key,
                        }
                    )

        observed_candidate_proofs = tuple(
            proof_by_key[key]
            for key in sorted(proof_by_key)
            if key not in invalid_target_keys
        )
        dispatched = {
            target_key
            for values in dispatched_by_route.values()
            for target_key in values
        }
        missing_advancement_keys = dispatched - seen_advancement_keys
        if missing_advancement_keys:
            skipped.extend(
                {
                    "route_scope": "verification_sweep",
                    "reason": "verification_advancement_missing",
                    "target_key": target_key,
                }
                for target_key in sorted(missing_advancement_keys)
            )
        batch_accepted = not (
            malformed
            or proof_too_large
            or budget_rejected
            or envelope_not_delivered
            or missing_advancement_keys
        )
        candidate_proofs = (
            observed_candidate_proofs if batch_accepted else ()
        )
        combined_by_key = {
            item.target_key: item
            for item in (
                *cursor.payload.verified_policy_proofs,
                *candidate_proofs,
            )
        }
        combined = tuple(combined_by_key.values())
        drop_keys: set[str] = set()

        official_conflicts = verification_official_conflict_target_keys(
            combined
        )
        if official_conflicts:
            drop_keys.update(official_conflicts)
            digest = sha256_text("|".join(sorted(official_conflicts)))
            conflicts.append(
                {
                    "route_scope": "verification_sweep",
                    "conflict_key": f"cross_batch_authority:{digest}",
                    "conflict_type": "cross_batch_authority_conflict",
                    "resolution_required": "user_direction",
                    "message": (
                        "跨批次复核发现相互冲突的正式事实；"
                        "相关目标均未被记为已验证。"
                    ),
                }
            )
            outcomes.append(
                VerificationOutcome(
                    "blocked",
                    ("checkpoint.verification_policy_conflict",),
                )
            )

        lens_conflicts = verification_lens_conflict_target_keys(combined)
        if lens_conflicts:
            drop_keys.update(lens_conflicts)
            skipped.extend(
                {
                    "route_scope": "user_distillation",
                    "reason": "professional_lens_suppressed_by_official_fact",
                    "target_key": target_key,
                }
                for target_key in sorted(lens_conflicts)
            )
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("checkpoint.professional_lens_precedence_suppressed",),
                )
            )

        completion_status, completion_conflicts = (
            verification_completion_conflicts(
                combined,
                declaration.completion_claims,
            )
        )
        if completion_conflicts:
            drop_keys.update(completion_conflicts)
            outcomes.append(
                VerificationOutcome(
                    completion_status or "incomplete",
                    ("checkpoint.completion_claim_forbidden",),
                )
            )
            skipped.extend(
                {
                    "route_scope": "verification_sweep",
                    "reason": "completion_claim_crosses_persisted_boundary",
                    "target_key": target_key,
                }
                for target_key in sorted(completion_conflicts)
            )

        advanced = advance_verification_sweep(
            cursor,
            candidate_proofs,
            drop_target_keys=frozenset(drop_keys),
        )
        advanced = rotate_verification_sweep(
            advanced,
            dispatched_by_route,
        )
        if budget_rejected:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("checkpoint.verification_context_budget_exceeded",),
                )
            )
        if malformed:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("checkpoint.verification_advancement_invalid",),
                )
            )
        if proof_too_large:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("checkpoint.verification_policy_proof_unbounded",),
                )
            )
        if envelope_not_delivered:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    (
                        "checkpoint.verification_envelope_not_delivered",
                    ),
                )
            )
        if missing_advancement_keys:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("checkpoint.verification_advancement_missing",),
                )
            )
        if advanced.payload.pending_target_keys:
            outcomes.append(
                VerificationOutcome(
                    "incomplete",
                    ("checkpoint.verification_continuation_pending",),
                )
            )
        else:
            outcomes.append(
                VerificationOutcome(
                    "passed",
                    ("checkpoint.verification_sweep_passed",),
                )
            )
        return (
            advanced,
            tuple(skipped),
            tuple(conflicts),
            tuple(outcomes),
            batch_accepted,
        )

    @staticmethod
    def _dedupe_dicts(values: Iterable[dict[str, Any]]) -> tuple[dict[str, Any], ...]:
        result: list[dict[str, Any]] = []
        seen: set[str] = set()
        for item in values:
            key = repr(sorted(item.items()))
            if key in seen:
                continue
            seen.add(key)
            result.append(item)
        return tuple(result)

    def _compose_envelopes(
        self,
        adapters: Iterable[RouteConsumptionAdapter],
        values: Iterable[ConsumptionEnvelope],
        bindings: Mapping[str, EvidenceBinding],
    ) -> CrossRouteComposition:
        precedence = {
            "groups": (
                "must_follow",
                "current_decisions",
                "task_and_completion_boundaries",
                "active_professional_methods",
                "supporting_or_historical",
                "conflicts",
                "must_not_claim",
            ),
            "profile_order": {
                "project_context.v1": 10,
                "design_decision.v1": 20,
                "public_work.v1": 30,
                "user_professional_lens.v1": 40,
            },
        }
        return self.evidence_composer.compose(
            adapters=adapters,
            envelopes=values,
            bindings=bindings,
            precedence_policy=precedence,
        )

    @staticmethod
    def _validate_design_envelope_subjects(
        values: tuple[ConsumptionEnvelope, ...],
        bindings: Mapping[str, EvidenceBinding],
    ) -> tuple[
        tuple[ConsumptionEnvelope, ...],
        tuple[dict[str, Any], ...],
        frozenset[str],
    ]:
        accepted: list[ConsumptionEnvelope] = []
        rejected: list[dict[str, Any]] = []
        rejected_binding_ids: set[str] = set()
        for envelope in values:
            if envelope.authority_domain != "design_decision":
                accepted.append(envelope)
                continue
            referenced = tuple(
                bindings.get(binding_id)
                for binding_id in envelope.evidence_binding_ids
            )
            allowed_refs = {
                coverage.semantic_ref
                for binding in referenced
                if binding is not None
                and binding.state == "valid"
                and binding.route_scope == "design_thinking"
                for coverage in binding.subject_coverage
            }
            valid_references = bool(referenced) and all(
                binding is not None
                and binding.state == "valid"
                and binding.route_scope == "design_thinking"
                for binding in referenced
            )
            if (
                valid_references
                and allowed_refs
                and bool(envelope.applies_to)
                and set(envelope.applies_to).issubset(allowed_refs)
            ):
                accepted.append(envelope)
                continue
            rejected_binding_ids.update(envelope.evidence_binding_ids)
            rejected.append(
                {
                    "route_scope": "consumption_kernel",
                    "reason": "design_envelope_subject_coverage_mismatch",
                    "envelope_id": envelope.envelope_id,
                }
            )
        return (
            tuple(accepted),
            tuple(rejected),
            frozenset(rejected_binding_ids),
        )

    @staticmethod
    def _design_action_subject_batch_coverage(
        declaration: CheckpointDeclaration,
        *,
        resolution_status: str,
        frontiers: tuple[dict[str, Any], ...],
        bindings: tuple[EvidenceBinding, ...],
    ) -> tuple[bool, frozenset[str]]:
        """Verify an action batch against this turn's named identity frontier.

        The Route adapter normally enforces this contract first.  The Kernel
        repeats the check because a malformed, stale, or replacement adapter
        must not be able to turn a partial named-object lookup into an action.
        Only valid Design Bindings returned by this evaluation count; an older
        Lease Binding is not proof that the current frontier is still closed.
        """

        required = tuple(
            item
            for item in declaration.consumption_request.required_subjects
            if item.authority_domain == "design_decision"
        )
        if not required or not _ACTION_LIKE_DESIGN_CAPABILITIES.intersection(
            declaration.consumption_request.capabilities
        ):
            return True, frozenset()
        required_refs = frozenset(item.subject_ref for item in required)
        if resolution_status != "ok" or len(frontiers) != len(required):
            return False, required_refs

        valid_bindings = tuple(
            binding
            for binding in bindings
            if binding.route_scope == "design_thinking"
            and binding.state == "valid"
        )
        covered: set[str] = set()
        for requirement, frontier in zip(required, frontiers):
            try:
                identity_matches = (
                    normalize_design_subject_identity(
                        frontier.get("identity_value", "")
                    )
                    == normalize_design_subject_identity(
                        requirement.identity_value
                    )
                )
            except (TypeError, ValueError):
                identity_matches = False
            canonical = frontier.get("canonical_object")
            candidates = frontier.get("candidates")
            if (
                not identity_matches
                or frontier.get("status") != "unique"
                or frontier.get("coverage_complete") is not True
                or not isinstance(canonical, Mapping)
                or not isinstance(candidates, (list, tuple))
                or not candidates
            ):
                continue
            snapshot_fence = str(
                frontier.get("snapshot_fence_digest", "")
            )
            frontier_fence = str(frontier.get("frontier_digest", ""))
            candidate_proofs = {
                (
                    str(candidate.get("resource_id", "")),
                    str(
                        candidate.get("identity_projection", {}).get(
                            "exact_selector_digest", ""
                        )
                    ),
                    str(
                        candidate.get("identity_projection", {}).get(
                            "identity_digest", ""
                        )
                    ),
                    str(
                        candidate.get("identity_projection", {}).get(
                            "canonical_object_key", ""
                        )
                    ),
                    str(
                        candidate.get("identity_projection", {}).get(
                            "canonical_name", ""
                        )
                    ),
                )
                for candidate in candidates
                if isinstance(candidate, Mapping)
                and isinstance(
                    candidate.get("identity_projection"), Mapping
                )
            }
            for binding in valid_bindings:
                if any(
                    coverage.subject_ref == requirement.subject_ref
                    and coverage.identity_snapshot_fence_digest
                    == snapshot_fence
                    and coverage.identity_frontier_digest == frontier_fence
                    and (
                        coverage.resource_id,
                        coverage.exact_selector_digest,
                        coverage.identity_digest,
                        coverage.canonical_object_key,
                        coverage.canonical_name,
                    )
                    in candidate_proofs
                    for coverage in binding.subject_coverage
                ):
                    covered.add(requirement.subject_ref)
                    break
        return required_refs.issubset(covered), frozenset(
            required_refs.difference(covered)
        )

    @staticmethod
    def _estimated_tokens(item: ConsumptionEnvelope) -> int:
        encoded = json.dumps(
            item.to_dict(),
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return max(1, math.ceil(len(encoded) / 4))

    @classmethod
    def _fit_context_budget(
        cls,
        values: tuple[ConsumptionEnvelope, ...],
        maximum_tokens: int,
    ) -> tuple[
        tuple[ConsumptionEnvelope, ...],
        tuple[dict[str, Any], ...],
        int,
    ]:
        # Reserve a small deterministic allowance for the surrounding array
        # and field names in the checkpoint response.
        used = 24
        accepted: list[ConsumptionEnvelope] = []
        rejected: list[dict[str, Any]] = []
        for item in values:
            cost = cls._estimated_tokens(item)
            if used + cost <= maximum_tokens:
                accepted.append(item)
                used += cost
                continue
            rejected.append(
                {
                    "route_scope": item.profile_id,
                    "reason": "context_token_budget_exceeded",
                    "envelope_id": item.envelope_id,
                    "estimated_tokens": cost,
                    "max_context_tokens": maximum_tokens,
                }
            )
        return tuple(accepted), tuple(rejected), min(used, maximum_tokens)

    def invalidate(self, event: Mapping[str, Any], aggregate: Any) -> tuple[str, ...]:
        """Compile a bounded Hook observation through every Route Adapter."""

        dirty: list[str] = []
        for adapter in self.adapters.all():
            try:
                dirty.extend(
                    adapter.invalidate(
                        event,
                        aggregate.context_lease.bindings,
                        aggregate.mode_instances,
                    )
                )
            except Exception:
                # Hook ingress remains fail-open for the Agent process, while
                # this Route fails closed: its cached authority cannot remain
                # valid merely because its invalidation logic is unavailable.
                # The Route-scoped key avoids reusing shared invalidation keys
                # (for example permission_changed) that could dirty healthy
                # evidence owned by an independent Adapter.
                dirty.append(
                    ADAPTER_FAILURE_INVALIDATION_PREFIX
                    + adapter.profile.route_scope
                )
        return tuple(dict.fromkeys(dirty))

    def _await(
        self,
        future: Future[Any],
        *,
        budget: RequestBudget,
    ) -> Any:
        remaining = budget.remaining_seconds()
        if remaining <= 0 and not future.done():
            raise FutureTimeout()
        return future.result(timeout=remaining)

    @staticmethod
    def _run_with_budget(
        budget: RequestBudget,
        function: Callable[..., Any],
        *args: Any,
    ) -> Any:
        with request_budget_scope(budget):
            return function(*args)

    @staticmethod
    def _cancel_unfinished(futures: Iterable[Future[Any]]) -> None:
        for future in futures:
            if not future.done():
                future.cancel()

    @staticmethod
    def _timeout_result(
        adapter: RouteConsumptionAdapter,
        *,
        checkpoint_type: str,
        reason: str = "checkpoint_hard_timeout",
    ) -> AdapterResult:
        return AdapterResult(
            skipped=(
                {
                    "route_scope": adapter.profile.route_scope,
                    "reason": reason,
                },
            ),
            query_status="partial",
            verification_outcome=(
                VerificationOutcome(
                    "unavailable",
                    (f"{adapter.profile.profile_id}.{reason}",),
                )
                if checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
        )

    @staticmethod
    def _adapter_failure(
        adapter: RouteConsumptionAdapter,
        *,
        stage: str,
        error: Exception,
        checkpoint_type: str,
    ) -> AdapterResult:
        reason = f"{adapter.profile.profile_id}.{stage}_unavailable"
        return AdapterResult(
            skipped=(
                {
                    "route_scope": adapter.profile.route_scope,
                    "reason": reason,
                    "error_type": type(error).__name__,
                },
            ),
            query_status="partial",
            verification_outcome=(
                VerificationOutcome("incomplete", (reason,))
                if checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
        )

    def evaluate(
        self, declaration: CheckpointDeclaration, aggregate: Any
    ) -> KernelDecision:
        aggregate, applicability_reset_binding_ids = (
            self._fence_binding_applicability(declaration, aggregate)
        )
        sweep_cursor, sweep_targets, _sweep_pending = (
            prepare_verification_sweep(declaration, aggregate)
        )
        dispatched_by_route: dict[str, tuple[str, ...]] = {}
        dispatched_targets: list[VerificationSweepTarget] = []
        if sweep_cursor is not None:
            aggregate = replace(
                aggregate,
                application_cursors=self._merge_cursors(
                    aggregate.application_cursors,
                    (sweep_cursor,),
                ),
            )
            profiles_by_route = {
                item.profile.route_scope: item.profile
                for item in self.adapters.all()
            }
            for route_scope in sorted(VERIFICATION_SWEEP_ROUTES):
                ordered = ordered_pending_sweep_targets(
                    sweep_cursor,
                    sweep_targets,
                    route_scope,
                )
                profile = profiles_by_route[route_scope]
                selected = ordered[: profile.max_verification_exact_reads]
                dispatched_by_route[route_scope] = tuple(
                    item.target_key for item in selected
                )
                dispatched_targets.extend(selected)
        started = float(self.monotonic())
        explanation_only = declaration.consumption_request.is_explanation_only
        soft_deadline = started + (
            self.explanation_soft_timeout_seconds
            if explanation_only
            else self.soft_timeout_seconds
        )
        outer_deadline = started + (
            self.explanation_hard_timeout_seconds
            if explanation_only
            else self.hard_timeout_seconds
        )
        matched: list[
            tuple[RouteConsumptionAdapter, MatchResult, QueryPlan]
        ] = []
        for adapter in self.adapters.all():
            try:
                if (
                    sweep_cursor is not None
                    and adapter.profile.route_scope
                    in VERIFICATION_SWEEP_ROUTES
                    and any(
                        item.route_scope == adapter.profile.route_scope
                        for item in sweep_targets
                    )
                ):
                    selected_keys = dispatched_by_route.get(
                        adapter.profile.route_scope, ()
                    )
                    if selected_keys:
                        match = MatchResult(
                            True,
                            ("verification_sweep_pending",),
                        )
                        matched.append(
                            (adapter, match, adapter.plan_query(match))
                        )
                    else:
                        matched.append(
                            (
                                adapter,
                                MatchResult(
                                    True,
                                    ("verification_sweep_cached",),
                                ),
                                QueryPlan(
                                    "verification_sweep_cached",
                                    True,
                                    "verification_sweep_cached",
                                ),
                            )
                        )
                    continue
                match = adapter.match(declaration, aggregate)
                if match.matched:
                    matched.append(
                        (adapter, match, adapter.plan_query(match))
                    )
            except Exception as exc:
                # A broken or temporarily unavailable Route must not erase
                # valid results from independent Routes.  Preserve a closed
                # partial status; never expose the exception message as user
                # context or treat failed verification as passed.
                matched.append(
                    (
                        adapter,
                        MatchResult(True, ("adapter_planning_failed",)),
                        QueryPlan(
                            "adapter_failure",
                            True,
                            type(exc).__name__,
                        ),
                    )
                )

        required_design_subjects = tuple(
            item
            for item in declaration.consumption_request.required_subjects
            if item.authority_domain == "design_decision"
        )
        if required_design_subjects:
            design_plans = tuple(
                plan
                for adapter, _match, plan in matched
                if adapter.profile.authority_domain == "design_decision"
            )
            if len(design_plans) != 1 or not design_plans[0].required:
                raise RuntimeError("required_design_subject_query_plan_missing")

        declared_dependencies = frozenset(
            declaration.semantic_admission.context_dependencies
        )
        direct_dependencies = frozenset(
            dependency
            for profile in self.profiles.all()
            for dependency in profile.semantic_dependencies
        )
        semantic_domain_unspecified = bool(declared_dependencies) and not bool(
            declared_dependencies.intersection(direct_dependencies)
        ) and not matched

        candidates: tuple[dict[str, Any], ...] = ()
        recall_status = "not_needed"
        recall_reason = ""
        design_subject_frontiers: tuple[dict[str, Any], ...] = ()
        design_subject_snapshot: dict[str, str] | None = None
        design_subject_resolution_status = "not_needed"
        design_subject_resolution_reason = ""
        needs_recall = any(
            plan.query_kind == "resource_recall"
            and not (
                required_design_subjects
                and adapter.profile.authority_domain == "design_decision"
            )
            for adapter, _, plan in matched
        )
        immediate_results: dict[str, AdapterResult] = {}
        pending_results: dict[
            str,
            tuple[
                RouteConsumptionAdapter,
                QueryPlan,
                Future[AdapterResult],
                RequestBudget,
            ],
        ] = {}

        def submit_adapter(
            entry: tuple[RouteConsumptionAdapter, MatchResult, QueryPlan],
        ) -> None:
            adapter, _, plan = entry
            result_key = adapter.profile.profile_id
            try:
                if plan.query_kind == "adapter_failure":
                    raise RuntimeError(plan.reason)
                if plan.query_kind == "verification_sweep_cached":
                    immediate_results[result_key] = AdapterResult(
                        query_status="verified",
                        verification_outcome=VerificationOutcome(
                            "passed",
                            (
                                f"{adapter.profile.profile_id}."
                                "verification_sweep_cached",
                            ),
                        ),
                    )
                    return
                channel_budget = RequestBudget(
                    outer_deadline,
                    monotonic=self.monotonic,
                )
                adapter_candidates = (
                    candidates
                    if plan.query_kind == "resource_recall"
                    and not (
                        required_design_subjects
                        and adapter.profile.authority_domain
                        == "design_decision"
                    )
                    else ()
                )
                future = self.read_executor.submit(
                    self._run_with_budget,
                    channel_budget,
                    adapter.consume,
                    AdapterInput(
                        declaration=declaration,
                        aggregate=aggregate,
                        candidates=adapter_candidates,
                        design_subject_frontiers=(
                            design_subject_frontiers
                            if adapter.profile.authority_domain
                            == "design_decision"
                            else ()
                        ),
                        design_subject_snapshot=(
                            design_subject_snapshot
                            if adapter.profile.authority_domain
                            == "design_decision"
                            else None
                        ),
                        design_subject_resolution_status=(
                            design_subject_resolution_status
                            if adapter.profile.authority_domain
                            == "design_decision"
                            else "not_needed"
                        ),
                        verification_pending_target_keys=frozenset(
                            dispatched_by_route.get(
                                adapter.profile.route_scope,
                                (),
                            )
                        ),
                    ),
                )
                pending_results[result_key] = (
                    adapter,
                    plan,
                    future,
                    channel_budget,
                )
            except ExecutorCapacityExceeded:
                immediate_results[result_key] = self._timeout_result(
                    adapter,
                    checkpoint_type=declaration.checkpoint_type,
                    reason="authority_read_capacity_exhausted",
                )
            except Exception as exc:
                immediate_results[result_key] = self._adapter_failure(
                    adapter,
                    stage=(
                        "planning"
                        if plan.query_kind == "adapter_failure"
                        else "consume"
                    ),
                    error=exc,
                    checkpoint_type=declaration.checkpoint_type,
                )

        recall_dependent = tuple(
            entry for entry in matched if entry[2].query_kind == "resource_recall"
        )
        independent = tuple(
            entry for entry in matched if entry[2].query_kind != "resource_recall"
        )
        # Status applications must not queue behind broad resource discovery.
        # Results are still collected in registry order, so execution priority
        # never changes the deterministic authority/composition order.
        for entry in sorted(
            independent,
            key=lambda item: 0 if item[2].query_kind == "progress_delta" else 1,
        ):
            submit_adapter(entry)

        if required_design_subjects:
            resolution_budget = RequestBudget(
                min(soft_deadline, outer_deadline),
                monotonic=self.monotonic,
            )
            resolution_future: Future[Any] | None = None
            try:
                resolution_future = self.read_executor.submit(
                    self._run_with_budget,
                    resolution_budget,
                    self.ports.design_subjects.resolve,
                    DesignSubjectResolutionRequest(
                        subjects=tuple(
                            item.identity_value
                            for item in required_design_subjects
                        ),
                        workspace_path=(
                            declaration.workspace_ref.workspace_path
                        ),
                        reference_selectors=self._design_reference_selectors(
                            declaration, aggregate
                        ),
                    ),
                )
                resolution = self._await(
                    resolution_future,
                    budget=resolution_budget,
                )
                design_subject_frontiers = resolution.frontiers
                design_subject_snapshot = resolution.snapshot
                design_subject_resolution_status = resolution.status
                design_subject_resolution_reason = resolution.reason
            except (FutureTimeout, RequestBudgetExceeded, CancelledError):
                design_subject_resolution_status = "partial"
                design_subject_resolution_reason = (
                    "design_subject_resolution_timeout"
                )
                resolution_budget.cancel(
                    design_subject_resolution_reason
                )
                if resolution_future is not None:
                    resolution_future.cancel()
            except ExecutorCapacityExceeded:
                design_subject_resolution_status = "partial"
                design_subject_resolution_reason = (
                    "authority_read_capacity_exhausted"
                )
            except Exception as exc:
                design_subject_resolution_status = "partial"
                design_subject_resolution_reason = (
                    "design_subject_resolution_unavailable:"
                    + type(exc).__name__
                )

        if needs_recall and declaration.checkpoint_type != "verify":
            recall_budget = RequestBudget(
                min(soft_deadline, outer_deadline),
                monotonic=self.monotonic,
            )
            recall_future: Future[Any] | None = None
            try:
                recall_future = self.read_executor.submit(
                    self._run_with_budget,
                    recall_budget,
                    self.ports.recall.recall,
                    RecallRequest(
                        query=self._recall_query(
                            declaration,
                            self._matched_semantic_dependencies(
                                declaration,
                                matched,
                            ),
                        ),
                        workspace_path=declaration.workspace_ref.workspace_path,
                        scope=(
                            "all"
                            if explanation_only
                            else "workspace"
                        ),
                        limit=declaration.limits.max_candidates,
                    ),
                )
                recalled = self._await(recall_future, budget=recall_budget)
                candidates = self._merge_candidates(
                    (
                        self._binding_candidates(aggregate)
                        if declaration.checkpoint_type == "replan"
                        else ()
                    ),
                    recalled.candidates,
                )
                recall_status = recalled.status
                recall_reason = recalled.reason
            except (FutureTimeout, RequestBudgetExceeded, CancelledError):
                recall_reason = (
                    "checkpoint_hard_timeout"
                    if float(self.monotonic()) >= outer_deadline
                    else "resource_recall_timeout"
                )
                recall_budget.cancel(recall_reason)
                if recall_future is not None:
                    recall_future.cancel()
                candidates = (
                    self._binding_candidates(aggregate)
                    if declaration.checkpoint_type == "replan"
                    else ()
                )
                recall_status = "partial"
            except ExecutorCapacityExceeded:
                candidates = (
                    self._binding_candidates(aggregate)
                    if declaration.checkpoint_type == "replan"
                    else ()
                )
                recall_status = "partial"
                recall_reason = "authority_read_capacity_exhausted"
            except Exception as exc:
                candidates = (
                    self._binding_candidates(aggregate)
                    if declaration.checkpoint_type == "replan"
                    else ()
                )
                recall_status = "partial"
                recall_reason = (
                    "resource_recall_unavailable:" + type(exc).__name__
                )
        elif needs_recall:
            if sweep_cursor is not None:
                candidates = self._verification_candidates(
                    aggregate,
                    tuple(dispatched_targets),
                )
                recall_status = "revalidate_sweep"
            else:
                candidates = self._binding_candidates(aggregate)
                recall_status = "revalidate_existing"

        for entry in recall_dependent:
            submit_adapter(entry)

        results: list[tuple[RouteConsumptionAdapter, AdapterResult]] = []
        timed_out = False
        for adapter, _, _ in matched:
            result_key = adapter.profile.profile_id
            if result_key in immediate_results:
                results.append((adapter, immediate_results[result_key]))
                continue
            pending = pending_results.get(result_key)
            if pending is None:
                results.append(
                    (
                        adapter,
                        self._adapter_failure(
                            adapter,
                            stage="consume",
                            error=RuntimeError("adapter_result_missing"),
                            checkpoint_type=declaration.checkpoint_type,
                        ),
                    )
                )
                continue
            _, _, future, channel_budget = pending
            try:
                result = self._await(future, budget=channel_budget)
            except (FutureTimeout, RequestBudgetExceeded, CancelledError):
                timed_out = True
                channel_budget.cancel("checkpoint_hard_timeout")
                future.cancel()
                result = self._timeout_result(
                    adapter,
                    checkpoint_type=declaration.checkpoint_type,
                )
            except Exception as exc:
                result = self._adapter_failure(
                    adapter,
                    stage="consume",
                    error=exc,
                    checkpoint_type=declaration.checkpoint_type,
                )
            results.append((adapter, result))

        design_action_batch_closed, missing_design_action_subject_refs = (
            self._design_action_subject_batch_coverage(
                declaration,
                resolution_status=design_subject_resolution_status,
                frontiers=design_subject_frontiers,
                bindings=tuple(
                    binding
                    for adapter, result in results
                    if adapter.profile.authority_domain == "design_decision"
                    for binding in result.bindings
                ),
            )
        )
        design_action_guard_failed = not design_action_batch_closed
        if design_action_guard_failed:
            guarded_results: list[
                tuple[RouteConsumptionAdapter, AdapterResult]
            ] = []
            for adapter, result in results:
                if adapter.profile.authority_domain != "design_decision":
                    guarded_results.append((adapter, result))
                    continue
                verification_outcome = result.verification_outcome
                if declaration.checkpoint_type == "verify":
                    verification_outcome = merge_verification_outcomes(
                        (
                            verification_outcome,
                            VerificationOutcome(
                                "incomplete",
                                (
                                    "design_decision."
                                    "required_subject_batch_incomplete",
                                ),
                            ),
                        ),
                        default=VerificationOutcome(
                            "incomplete",
                            (
                                "design_decision."
                                "required_subject_batch_incomplete",
                            ),
                        ),
                    )
                guarded_results.append(
                    (
                        adapter,
                        replace(
                            result,
                            bindings=tuple(
                                binding
                                for binding in result.bindings
                                if binding.state != "valid"
                            ),
                            envelopes=(),
                            skipped=(
                                *result.skipped,
                                {
                                    "route_scope": "design_thinking",
                                    "reason": (
                                        "design_action_subject_batch_incomplete"
                                    ),
                                    "missing_subject_count": len(
                                        missing_design_action_subject_refs
                                    ),
                                },
                            ),
                            query_status="partial",
                            verification_outcome=verification_outcome,
                            verification_advancements=(),
                        ),
                    )
                )
            results = guarded_results

        raw_envelopes = tuple(
            item for _, result in results for item in result.envelopes
        )
        composition_bindings = {
            item.binding_id: item
            for item in (
                *aggregate.context_lease.bindings,
                *(item for _, result in results for item in result.bindings),
            )
        }
        (
            raw_envelopes,
            subject_envelope_rejections,
            subject_rejected_binding_ids,
        ) = self._validate_design_envelope_subjects(
            raw_envelopes,
            composition_bindings,
        )
        deliverable_raw_envelopes = tuple(
            item
            for item in raw_envelopes
            if envelope_is_agent_deliverable(item, declaration)
        )
        maintenance_envelopes = tuple(
            item
            for item in raw_envelopes
            if not envelope_is_agent_deliverable(item, declaration)
        )
        composition = self._compose_envelopes(
            (adapter for adapter, _ in results),
            deliverable_raw_envelopes,
            composition_bindings,
        )
        envelopes, budget_rejections, context_tokens_used = self._fit_context_budget(
            composition.envelopes,
            declaration.limits.max_context_tokens,
        )
        rejected_envelope_ids = {
            str(item.get("envelope_id", "")) for item in budget_rejections
        }
        conflict_budget_exceeded = any(
            item.payload_type == "conflict_view"
            and item.envelope_id in rejected_envelope_ids
            for item in composition.envelopes
        )
        if conflict_budget_exceeded:
            existing_rejections = {
                str(item.get("envelope_id", "")) for item in budget_rejections
            }
            budget_rejections = (
                *tuple(budget_rejections),
                {
                    "route_scope": "consumption_kernel",
                    "reason": "conflict_context_budget_fail_closed",
                    "envelope_id": next(
                        item.envelope_id
                        for item in composition.envelopes
                        if item.payload_type == "conflict_view"
                        and item.envelope_id in rejected_envelope_ids
                    ),
                    "max_context_tokens": declaration.limits.max_context_tokens,
                },
                *tuple(
                    {
                        "route_scope": item.profile_id,
                        "reason": "conflict_context_budget_fail_closed",
                        "envelope_id": item.envelope_id,
                        "max_context_tokens": declaration.limits.max_context_tokens,
                    }
                    for item in composition.envelopes
                    if item.envelope_id not in existing_rejections
                ),
            )
            envelopes = ()
            context_tokens_used = 24
        verification_rejected_envelope_ids = set(rejected_envelope_ids)
        if conflict_budget_exceeded:
            verification_rejected_envelope_ids.update(
                item.envelope_id for item in composition.envelopes
            )
        generated_binding_ids = {
            binding_id
            for envelope in deliverable_raw_envelopes
            for binding_id in envelope.evidence_binding_ids
        }
        composed_binding_ids = {
            binding_id
            for envelope in composition.envelopes
            for binding_id in envelope.evidence_binding_ids
        }
        composition_suppressed_binding_ids = (
            generated_binding_ids - composed_binding_ids
        )
        delivered_binding_ids = {
            binding_id
            for envelope in envelopes
            for binding_id in envelope.evidence_binding_ids
        }
        rejected_binding_ids = (
            generated_binding_ids - delivered_binding_ids
        ) | set(subject_rejected_binding_ids)
        # State that would suppress a later delivery cannot advance when its
        # envelope was rejected by the Context budget.  Revalidation/no-op and
        # invalidation bindings have no generated envelope and remain valid
        # state transitions.
        new_bindings = tuple(
            item
            for _, result in results
            for item in result.bindings
            if item.binding_id not in rejected_binding_ids
        )
        accepted_modes = tuple(
            item
            for _, result in results
            for item in result.modes
            if item.state == "closed"
            or not rejected_binding_ids.intersection(item.evidence_binding_ids)
        )
        existing_modes_by_id = {
            item.mode_instance_id: item for item in aggregate.mode_instances
        }
        dirty_suppressed_lenses = tuple(
            existing_modes_by_id[item.mode_instance_id].transition("dirty")
            for _, result in results
            for item in result.modes
            if item.mode_kind == "professional_lens"
            and composition_suppressed_binding_ids.intersection(
                item.evidence_binding_ids
            )
            and item.mode_instance_id in existing_modes_by_id
            and existing_modes_by_id[item.mode_instance_id].state != "closed"
        )
        new_modes = tuple(
            {
                item.mode_instance_id: item
                for item in (
                    *accepted_modes,
                    *dirty_suppressed_lenses,
                )
            }.values()
        )
        sweep_skipped: tuple[dict[str, Any], ...] = ()
        sweep_conflicts: tuple[dict[str, Any], ...] = ()
        sweep_outcomes: tuple[VerificationOutcome, ...] = ()
        advanced_sweep_cursor: ApplicationCursor | None = None
        sweep_batch_accepted = True
        if sweep_cursor is not None:
            (
                advanced_sweep_cursor,
                sweep_skipped,
                sweep_conflicts,
                sweep_outcomes,
                sweep_batch_accepted,
            ) = self._advance_sweep_after_delivery(
                sweep_cursor,
                declaration,
                tuple(results),
                (*envelopes, *maintenance_envelopes),
                frozenset(verification_rejected_envelope_ids),
                dispatched_by_route,
                tuple(dispatched_targets),
                tuple(
                    {
                        item.binding_id: item
                        for item in (
                            *aggregate.context_lease.bindings,
                            *new_bindings,
                        )
                    }.values()
                ),
            )
        if sweep_cursor is not None and not sweep_batch_accepted:
            sweep_profile_ids = {
                adapter.profile.profile_id
                for adapter in self.adapters.all()
                if adapter.profile.route_scope
                in VERIFICATION_SWEEP_ROUTES
            }
            # Retain fail-closed negative transitions, but do not let a
            # structurally rejected batch reactivate or replace authority
            # state that would suppress a later exact read.
            existing_binding_ids = {
                item.binding_id
                for item in aggregate.context_lease.bindings
            }
            rejected_batch_bindings: list[EvidenceBinding] = []
            for item in new_bindings:
                if (
                    item.route_scope not in VERIFICATION_SWEEP_ROUTES
                    or item.state != "valid"
                ):
                    rejected_batch_bindings.append(item)
                elif item.binding_id not in existing_binding_ids:
                    # Keep delivered Envelope references closed while making
                    # a would-be replacement immediately unusable.
                    rejected_batch_bindings.append(
                        item.transition("invalid")
                    )
            new_bindings = tuple(rejected_batch_bindings)
            new_modes = tuple(
                item
                for item in new_modes
                if item.profile_id not in sweep_profile_ids
                or item.state != "active"
            )
        new_cursors = tuple(
            item
            for _, result in results
            for item in result.cursors
            if not (
                isinstance(item.payload, PublicWorkPulseCursorPayload)
                and rejected_binding_ids.intersection(
                    item.payload.work_item_binding_ids
                )
            )
        ) + (
            (advanced_sweep_cursor,)
            if advanced_sweep_cursor is not None
            else ()
        )
        merged_bindings = self._merge_bindings(
            aggregate.context_lease.bindings, new_bindings
        )
        merged_bindings, scope_invalidated_bindings = (
            self._finalize_scope_mismatch_bindings(
                aggregate,
                merged_bindings,
                new_bindings,
                applicability_reset_binding_ids,
            )
        )
        if scope_invalidated_bindings:
            new_by_id = {item.binding_id: item for item in new_bindings}
            new_by_id.update(
                {item.binding_id: item for item in scope_invalidated_bindings}
            )
            new_bindings = tuple(new_by_id.values())
        modes = self._merge_modes(aggregate.mode_instances, new_modes)
        cursors = self._merge_cursors(aggregate.application_cursors, new_cursors)
        lease = aggregate.context_lease.replace_bindings(merged_bindings)
        skipped_values = [
            item for _, result in results for item in result.skipped
        ]
        if semantic_domain_unspecified:
            skipped_values.append(
                {
                    "route_scope": "semantic_admission",
                    "reason": "semantic_domain_unspecified",
                }
            )
        skipped_values.extend(
            {
                "route_scope": "consumption_kernel",
                "reason": "binding_applicability_scope_changed",
                "binding_id": binding_id,
            }
            for binding_id in applicability_reset_binding_ids
        )
        skipped_values.extend(budget_rejections)
        skipped_values.extend(subject_envelope_rejections)
        skipped_values.extend(composition.skipped)
        skipped_values.extend(sweep_skipped)
        if needs_recall and recall_status not in {
            "ok",
            "not_needed",
            "revalidate_existing",
            "revalidate_sweep",
        }:
            skipped_values.append(
                {
                    "route_scope": "resource_recall",
                    "reason": recall_reason or recall_status,
                }
            )
        if (
            required_design_subjects
            and design_subject_resolution_status != "ok"
        ):
            skipped_values.append(
                {
                    "route_scope": "design_thinking",
                    "reason": (
                        design_subject_resolution_reason
                        or design_subject_resolution_status
                    ),
                }
            )
        skipped = self._dedupe_dicts(skipped_values)
        conflicts = self._dedupe_dicts(
            (
                item
                for item in (
                    *(item for _, result in results for item in result.conflicts),
                    *composition.conflicts,
                    *sweep_conflicts,
                )
            )
        )
        if conflict_budget_exceeded:
            conflicts = self._dedupe_dicts(
                (
                    *conflicts,
                    {
                        "route_scope": "consumption_kernel",
                        "conflict_key": "context_budget:conflict_view",
                        "conflict_type": "conflict_context_budget_exceeded",
                        "resolution_required": "user_direction",
                        "message": (
                            "当前上下文预算不足以完整承载正式冲突事实；"
                            "本轮未推进任何消费状态，请提高预算后重试。"
                        ),
                    },
                )
            )
        policy_signals_by_key: dict[str, NotificationOpportunity] = {}
        for _, result in results:
            for signal in result.policy_signals:
                policy_signals_by_key.setdefault(signal.notice_key, signal)
        conflict_material = [dict(item) for item in conflicts]
        represented_conflict_keys = {
            str(item.get("conflict_key", ""))
            for item in conflict_material
            if str(item.get("conflict_key", ""))
        }
        conflict_material.extend(
            {
                "envelope_id": item.envelope_id,
                "conflict_keys": list(item.conflict_keys),
            }
            for item in envelopes
            if item.conflict_keys
            and not set(item.conflict_keys).issubset(represented_conflict_keys)
        )
        for item in conflict_material:
            signal = NotificationOpportunity(
                notice_key=sha256_text(
                    "authority_conflict:"
                    + json.dumps(
                        item,
                        ensure_ascii=False,
                        sort_keys=True,
                        separators=(",", ":"),
                    )
                ),
                notice_kind="authority_conflict",
                message=str(
                    item.get("message")
                    or "发现会影响当前动作的正式冲突，需要你确认采用哪一方向。"
                ),
            )
            policy_signals_by_key.setdefault(signal.notice_key, signal)
        policy_signals = tuple(policy_signals_by_key.values())
        recheck = self._dedupe_dicts(
            item for _, result in results for item in result.recheck_conditions
        )
        usable_new_bindings = tuple(
            item
            for item in new_bindings
            if item.state in {"valid", "dirty"}
        )
        previous_usable_coverages = {
            (item.route_scope, item.coverage_key)
            for item in aggregate.context_lease.bindings
            if item.state in {"valid", "dirty"}
        }
        new_usable_coverages = {
            (item.route_scope, item.coverage_key)
            for item in usable_new_bindings
        }
        added_coverages = new_usable_coverages - previous_usable_coverages
        if usable_new_bindings and not previous_usable_coverages:
            lease_status = "established"
        elif added_coverages:
            lease_status = "extended"
        elif usable_new_bindings:
            # A fresh immutable Binding may replace an older selector or
            # applicability fence for the same logical coverage.  That is a
            # revalidation of the existing Lease, not an expansion of what
            # the task is allowed to consume.
            lease_status = "reused"
        elif new_bindings:
            lease_status = "invalidated"
        elif lease.state == "dirty":
            lease_status = "dirty"
        elif lease.state in {"invalid", "closed"}:
            lease_status = "invalidated"
        elif aggregate.context_lease.bindings:
            lease_status = "reused"
        else:
            lease_status = "empty"
        route_query_statuses = tuple(
            {
                "channel": plan.query_kind,
                "route_scope": adapter.profile.route_scope,
                "required": "true" if plan.required else "false",
                "dependency_coverage": _route_dependency_coverage(
                    adapter,
                    plan,
                    result,
                    bindings=merged_bindings,
                    envelopes=envelopes,
                    declaration=declaration,
                ),
                "status": result.query_status,
            }
            for (adapter, _match, plan), (_result_adapter, result) in zip(
                matched,
                results,
            )
        )
        checkpoint_budget_status = (
            "hard_timeout"
            if timed_out or recall_reason == "checkpoint_hard_timeout"
            else "soft_exceeded"
            if not explanation_only and float(self.monotonic()) > soft_deadline
            else "ok"
        )
        context_budget_status = (
            f"trimmed:{context_tokens_used}:"
            f"{declaration.limits.max_context_tokens}"
            if budget_rejections
            else f"ok:{context_tokens_used}:"
            f"{declaration.limits.max_context_tokens}"
        )
        partial = (
            required_design_subjects
            and design_subject_resolution_status != "ok"
        ) or recall_status not in {
            "not_needed",
            "ok",
            "revalidate_existing",
            "revalidate_sweep",
        } or any(
            item["dependency_coverage"] == "unresolved"
            for item in route_query_statuses
        ) or checkpoint_budget_status != "ok" or bool(budget_rejections)
        intervention = self.intervention_policy.decide(
            envelopes,
            conflicts=conflicts,
            partial=partial,
        )
        query_statuses = tuple(
            [
                {
                    "channel": "resource_recall",
                    "route_scope": "",
                    "required": "true" if needs_recall else "false",
                    "dependency_coverage": (
                        "unresolved"
                        if recall_status
                        not in {
                            "not_needed",
                            "ok",
                            "revalidate_existing",
                            "revalidate_sweep",
                        }
                        else "satisfied_by_query"
                        if needs_recall
                        else "not_required"
                    ),
                    "status": recall_status,
                }
            ]
            + (
                [
                    {
                        "channel": "design_subject_resolution",
                        "route_scope": "design_thinking",
                        "required": "true",
                        "dependency_coverage": (
                            "satisfied_by_query"
                            if design_subject_resolution_status == "ok"
                            else "unresolved"
                        ),
                        "status": design_subject_resolution_status,
                    }
                ]
                if required_design_subjects
                else []
            )
            + (
                [
                    {
                        "channel": "semantic_admission",
                        "route_scope": "",
                        "required": "true",
                        "dependency_coverage": "unresolved",
                        "status": "semantic_domain_unspecified",
                    }
                ]
                if semantic_domain_unspecified
                else []
            )
            + list(route_query_statuses)
            + [
                {
                    "channel": "checkpoint_budget",
                    "route_scope": "",
                    "required": "true",
                    "dependency_coverage": (
                        "unresolved"
                        if checkpoint_budget_status != "ok"
                        else "satisfied_by_query"
                    ),
                    "status": checkpoint_budget_status,
                },
                {
                    "channel": "context_budget",
                    "route_scope": "",
                    "required": "true",
                    "dependency_coverage": (
                        "unresolved"
                        if budget_rejections
                        else "satisfied_by_query"
                    ),
                    "status": context_budget_status,
                },
            ]
        )
        if declaration.checkpoint_type == "verify":
            verification_values: list[VerificationOutcome] = list(
                sweep_outcomes
            )
            for adapter, result in results:
                outcome = result.verification_outcome
                if outcome.status == "not_applicable":
                    outcome = VerificationOutcome(
                        "incomplete",
                        (
                            f"{adapter.profile.profile_id}.verification_outcome_missing",
                        ),
                    )
                verification_values.append(outcome)
            if any(
                str(item.get("resolution_required", "user_direction"))
                == "user_direction"
                for item in conflicts
            ):
                verification_values.append(
                    VerificationOutcome(
                        "blocked", ("checkpoint.authority_conflict",)
                    )
                )
            verification_outcome = merge_verification_outcomes(
                verification_values,
                default=VerificationOutcome(
                    "incomplete", ("checkpoint.verification_evidence_missing",)
                ),
            )
        else:
            verification_outcome = VerificationOutcome.not_applicable()
        decision = KernelDecision(
            lease=lease,
            new_bindings=new_bindings,
            modes=modes,
            cursors=cursors,
            envelopes=envelopes,
            skipped=skipped,
            conflicts=conflicts,
            recheck_conditions=recheck,
            lease_status=lease_status,
            intervention=intervention,
            query_statuses=query_statuses,
            verification_outcome=verification_outcome,
            policy_signals=policy_signals,
        )
        if declaration.checkpoint_type == "verify":
            completion = evaluate_completion_verification(
                declaration,
                aggregate,
                decision,
            )
            merged_signals = {
                item.notice_key: item for item in decision.policy_signals
            }
            merged_signals.update(
                {
                    item.notice_key: item
                    for item in completion.policy_signals
                }
            )
            decision = replace(
                decision,
                verification_outcome=completion.outcome,
                policy_signals=tuple(merged_signals.values()),
            )
        return decision


__all__ = [
    "ConsumptionKernel",
    "KernelDecision",
    "RouteAdapterRegistry",
]
