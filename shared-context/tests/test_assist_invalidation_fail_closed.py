from __future__ import annotations

from typing import Any

from shared_context.contracts.utils import sha256_text
from shared_context.plugin.assist_runtime.application.consumption_kernel import (
    ConsumptionKernel,
)
from shared_context.plugin.assist_runtime.domain import (
    ApplicationCursor,
    AssistTaskAggregate,
    BindingApplicabilityScope,
    BindingSourceApplicability,
    EvidenceBinding,
    ModeInstance,
    ModeTargets,
    ProjectContextGuardModePayload,
    PublicWorkPulseCursorPayload,
    PublicWorkQueryBaseline,
)
from shared_context.plugin.assist_runtime.ports.consumption import UsagePorts
from shared_context.plugin.assist_runtime.profiles.consumption_profiles import (
    DEFAULT_PROFILES,
    ConsumptionProfile,
)
from shared_context.plugin.assist_runtime.route_adapters.base import (
    AdapterResult,
    BaseRouteAdapter,
    MatchResult,
)


NOW = "2026-07-30T10:00:00+08:00"


class PassiveAdapter(BaseRouteAdapter):
    def __init__(self, profile: ConsumptionProfile) -> None:
        self.profile = profile

    def match(self, declaration: Any, aggregate: Any) -> MatchResult:
        del declaration, aggregate
        return MatchResult(False)

    def consume(self, value: Any) -> AdapterResult:
        del value
        return AdapterResult()


class FailingInvalidationAdapter(PassiveAdapter):
    def invalidate(
        self,
        event: Any,
        evidence_bindings: Any,
        mode_instances: Any,
    ) -> Any:
        del event, evidence_bindings, mode_instances
        raise RuntimeError("route invalidation unavailable")


def _kernel(failing_route_scope: str) -> ConsumptionKernel:
    adapters = tuple(
        (
            FailingInvalidationAdapter(profile)
            if profile.route_scope == failing_route_scope
            else PassiveAdapter(profile)
        )
        for profile in DEFAULT_PROFILES
    )
    unused = object()
    return ConsumptionKernel(
        UsagePorts(
            recall=unused,  # type: ignore[arg-type]
            design_subjects=unused,  # type: ignore[arg-type]
            exact_read=unused,  # type: ignore[arg-type]
            handbook=unused,  # type: ignore[arg-type]
            progress=unused,  # type: ignore[arg-type]
        ),
        adapters=adapters,
    )


def _binding(binding_id: str, route_scope: str) -> EvidenceBinding:
    return EvidenceBinding(
        binding_id=binding_id,
        coverage_key=f"coverage:{binding_id}",
        route_scope=route_scope,
        resource_kind="context_asset",
        resource_id=binding_id,
        covered_context_types=(),
        applicability_scope=BindingApplicabilityScope(
            workspace_id="workspace_adapter_failure",
            project_id="project_adapter_failure",
            entity_fingerprint=sha256_text("entities"),
            goal_fingerprint=sha256_text("goal"),
            planned_actions_fingerprint=sha256_text("actions"),
            output_target_fingerprint=sha256_text("output"),
            required_subjects_fingerprint=sha256_text("[]"),
            task_phase="implement",
        ),
        source_applicability=BindingSourceApplicability(),
        exact_selector={"resource_id": binding_id, "revision": 1},
        fragment_locator="claim:1",
        usage_role="reference",
        content_fence=sha256_text(binding_id),
        permission_fence=f"grant:{binding_id}:revision:1",
        lifecycle_fence=f"scope:{binding_id}:epoch:1",
        # Deliberately shared.  An Adapter failure must not synthesize this
        # ordinary key and accidentally dirty every Route that uses it.
        invalidation_keys=("permission_changed",),
    )


def _aggregate() -> AssistTaskAggregate:
    project = _binding("binding_project", "project_context_assets")
    design = _binding("binding_design", "design_thinking")
    work = _binding("binding_work", "public_project_work_progress")
    base = AssistTaskAggregate.new(
        task_id="task_adapter_failure",
        agent_name="codex",
        session_ref="session_adapter_failure",
        window_ref="window_adapter_failure",
        workspace_id="workspace_adapter_failure",
        workspace_path_fingerprint=sha256_text("D:/workspace/adapter-failure"),
        project_id="project_adapter_failure",
        task_phase="implement",
        now=NOW,
        pending_checkpoint="",
    )
    guard = ModeInstance(
        mode_instance_id="mode_project_guard",
        mode_kind="project_context_guard",
        profile_id="project_context.v1",
        targets=ModeTargets(
            modules=("src/project",),
            workspace_ids=(base.workspace_id,),
        ),
        evidence_binding_ids=(project.binding_id,),
        activation_source="automatic_high_confidence",
        allowed_outputs=("plan", "implement", "review", "verify"),
        expires_on=("module_changed", "permission_changed"),
        state="active",
        payload=ProjectContextGuardModePayload(
            workspace_id=base.workspace_id,
            task_generation=base.task_generation,
            context_types=("project_rule",),
        ),
    )
    cursor = ApplicationCursor(
        cursor_id="cursor_public_work",
        cursor_kind="public_work_pulse",
        state="active",
        payload=PublicWorkPulseCursorPayload(
            project_id=base.project_id,
            role_view="member",
            query_baseline=PublicWorkQueryBaseline.create(
                query="wp_adapter_failure",
                analysis_kind="none",
                result_extent="bounded",
                max_total_items=3,
                page_size=3,
                focus_workstream_ids=(),
                focus_feature_ids=(),
                focus_work_package_ids=("wp_adapter_failure",),
            ),
            known_work_view_token=None,
            last_delivered_fingerprint="",
            work_item_binding_ids=(work.binding_id,),
        ),
    )
    return base.evolve(
        updated_at="2026-07-30T10:01:00+08:00",
        context_lease=base.context_lease.replace_bindings(
            (project, design, work)
        ),
        mode_instances=(guard,),
        application_cursors=(cursor,),
    )


def test_failed_adapter_dirties_only_its_route() -> None:
    aggregate = _aggregate()

    dirty_keys = _kernel("project_context_assets").invalidate({}, aggregate)
    updated = aggregate.mark_dirty(
        dirty_keys,
        updated_at="2026-07-30T10:02:00+08:00",
    )

    assert dirty_keys == ("adapter_failure:project_context_assets",)
    assert [item.state for item in updated.context_lease.bindings] == [
        "dirty",
        "valid",
        "valid",
    ]
    assert updated.mode_instances[0].state == "dirty"
    assert updated.application_cursors[0].state == "active"
    assert updated.pending_checkpoint == "replan"


def test_public_work_adapter_failure_dirties_only_its_cursor() -> None:
    aggregate = _aggregate()

    dirty_keys = _kernel("public_project_work_progress").invalidate({}, aggregate)
    updated = aggregate.mark_dirty(
        dirty_keys,
        updated_at="2026-07-30T10:02:00+08:00",
    )

    assert dirty_keys == ("adapter_failure:public_project_work_progress",)
    assert [item.state for item in updated.context_lease.bindings] == [
        "valid",
        "valid",
        "dirty",
    ]
    assert updated.mode_instances[0].state == "active"
    assert updated.application_cursors[0].state == "dirty"
