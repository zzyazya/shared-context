from __future__ import annotations

from dataclasses import replace
import json
from typing import Any, Mapping

from shared_context.contracts.query import compose_bounded_search_query
from shared_context.contracts.utils import sha256_text, stable_id

from ..application.contracts import CheckpointDeclaration
from ..domain.application_cursor import (
    ApplicationCursor,
    PublicWorkContinuation,
    PublicWorkPulseCursorPayload,
)
from ..domain.consumption_envelope import (
    ConsumptionEnvelope,
    WorkApplicationItem,
    WorkApplicationViewPayload,
)
from ..domain.evidence_binding import EvidenceBinding
from ..domain.verification_outcome import (
    VerificationOutcome,
    merge_verification_outcomes,
)
from ..ports.consumption import ProgressDeltaRequest, ProgressQueryPort
from ..profiles.consumption_profiles import PUBLIC_WORK_PROFILE
from .base import AdapterInput, AdapterResult, BaseRouteAdapter, MatchResult
from .shared import (
    AUTHORITATIVE_READ_STATUSES,
    applies_to,
    authority_permission_signal,
    authority_result_terminal,
    authoritative_read_outcome,
    binding_source_applicability,
    canonical_json,
    compact_claim,
    make_binding,
    selector_digest,
    source_bound_context_types,
)


PUBLIC_WORK_NEEDS = frozenset(
    {
        "work_context",
        "work_progress",
        "scope_and_assignment",
        "dependencies",
        "blockers",
        "acceptance_requirements",
        "verification_requirements",
        "completion_gate",
    }
)


def _public_work_binding_context_types(
    item: Mapping[str, Any],
    exact: Mapping[str, Any],
) -> tuple[str, ...]:
    compact_value = item.get("compact", {})
    compact = dict(compact_value) if isinstance(compact_value, Mapping) else {}
    defaults: list[str] = ["work_context"]
    if any(
        item.get(key)
        for key in (
            "assignee_user_id",
            "owner_user_id",
        )
    ):
        defaults.append("scope_and_assignment")
    if any(
        key in item or key in compact or key in exact
        for key in ("status", "progress")
    ):
        defaults.append("work_progress")
    for context_type, keys in (
        ("dependencies", ("dependencies", "dependency_ids")),
        ("blockers", ("blockers", "blocker_ids", "blocked_reason")),
        (
            "acceptance_requirements",
            ("acceptance_requirements", "acceptance_criteria"),
        ),
        (
            "verification_requirements",
            ("verification_requirements", "verification_criteria"),
        ),
    ):
        if any(key in item or key in compact or key in exact for key in keys):
            defaults.append(context_type)
    return source_bound_context_types(
        item,
        exact,
        allowed=PUBLIC_WORK_NEEDS.difference({"completion_gate"}),
        defaults=defaults,
    )


class PublicWorkAdapter(BaseRouteAdapter):
    profile = PUBLIC_WORK_PROFILE
    query_kind = "progress_delta"

    def __init__(self, progress: ProgressQueryPort) -> None:
        self._progress = progress

    @staticmethod
    def _cursor(aggregate: Any) -> ApplicationCursor | None:
        return next(
            (
                item
                for item in getattr(aggregate, "application_cursors", ())
                if item.cursor_kind == "public_work_pulse"
                and item.state in {"active", "dirty", "paused"}
            ),
            None,
        )

    def match(self, declaration: CheckpointDeclaration, aggregate: Any) -> MatchResult:
        needs = PUBLIC_WORK_NEEDS.intersection(declaration.context_needs)
        focus = declaration.consumption_request.work_focus_selectors
        existing = self._cursor(aggregate)
        existing_binding = any(
            item.route_scope == self.profile.route_scope
            and item.state in {"valid", "dirty"}
            for item in aggregate.context_lease.bindings
        )
        verify = declaration.checkpoint_type == "verify" and bool(
            existing or existing_binding
        )
        resume = (
            declaration.checkpoint_type == "replan"
            and existing is not None
            and existing.state == "paused"
        )
        return MatchResult(
            bool(
                needs
                or focus
                or verify
                or resume
                or existing and existing.state == "dirty"
            ),
            tuple(sorted(needs))
            or (("explicit_work_focus",) if focus else ())
            or (("completion_check",) if verify else ())
            or (("work_cursor_resume",) if resume else ())
            or (("work_cursor_dirty",) if existing and existing.state == "dirty" else ()),
        )

    @staticmethod
    def _failure_bindings(
        aggregate: Any, *, terminal: bool
    ) -> tuple[EvidenceBinding, ...]:
        return tuple(
            item.transition("invalid" if terminal else "dirty")
            for item in aggregate.context_lease.bindings
            if item.route_scope == PUBLIC_WORK_PROFILE.route_scope
            and item.state in {"valid", "dirty"}
        )

    @staticmethod
    def _failure_cursor(
        existing: ApplicationCursor | None,
        declaration: CheckpointDeclaration,
        *,
        focus_ids: tuple[str, ...],
        terminal: bool,
    ) -> tuple[ApplicationCursor, ...]:
        if existing is not None:
            payload = existing.payload
            if isinstance(payload, PublicWorkPulseCursorPayload):
                payload = replace(
                    payload,
                    known_work_view_token=None,
                    work_item_binding_ids=(),
                    continuation=None,
                )
            return (
                replace(
                    existing.transition("closed" if terminal else "dirty"),
                    payload=payload,
                ),
            )
        if terminal or not declaration.workspace_ref.project_id:
            return ()
        return (
            ApplicationCursor(
                cursor_id=stable_id(
                    "cursor",
                    f"{declaration.workspace_ref.project_id}:pending",
                ),
                cursor_kind="public_work_pulse",
                state="dirty",
                payload=PublicWorkPulseCursorPayload(
                    project_id=declaration.workspace_ref.project_id,
                    role_view="reader",
                    focus_workstream_ids=tuple(
                        item.object_id
                        for item in declaration.consumption_request.work_focus_selectors
                        if item.object_kind == "workstream"
                    ),
                    focus_feature_ids=tuple(
                        item.object_id
                        for item in declaration.consumption_request.work_focus_selectors
                        if item.object_kind == "feature"
                    ),
                    focus_work_package_ids=focus_ids,
                    known_work_view_token=None,
                    last_delivered_fingerprint="",
                    work_item_binding_ids=(),
                ),
            ),
        )

    @staticmethod
    def _completion_gate_outcome(
        exact: Mapping[str, Any],
    ) -> VerificationOutcome:
        """Evaluate a gate only from the post-ACL Exact Read response.

        The Delta compact is useful presentation material, but it is not the
        Completion authority.  Central exact responses expose business state
        either at the top level (for example ``work_package_status``) or in a
        structured ``content`` object.  Missing structured gate state is an
        incomplete proof even when the recalled compact claims ``done``.
        """

        content_value = exact.get("content")
        content = (
            dict(content_value) if isinstance(content_value, Mapping) else {}
        )
        work_state_value = content.get("work_package_state", {})
        work_state = (
            dict(work_state_value)
            if isinstance(work_state_value, Mapping)
            else {}
        )
        def state_token(value: Any) -> str:
            if isinstance(value, Mapping):
                for key in (
                    "verification_status",
                    "status",
                    "state",
                    "outcome",
                    "summary",
                ):
                    token = value.get(key)
                    if isinstance(token, str) and token.strip():
                        return token.strip().casefold()
                return ""
            return (
                value.strip().casefold()
                if isinstance(value, str) and value.strip()
                else ""
            )

        verification = next(
            (
                token
                for token in (
                    state_token(exact.get("verification_status")),
                    state_token(exact.get("verification_state")),
                    state_token(content.get("verification_status")),
                    state_token(content.get("verification_state")),
                    state_token(content.get("feature_verification_summary")),
                    state_token(work_state.get("verification_state")),
                )
                if token
            ),
            "",
        )
        status = next(
            (
                str(value).strip().casefold()
                for value in (
                    exact.get("work_package_status"),
                    exact.get("feature_status"),
                    exact.get("overall_status"),
                    content.get("overall_status"),
                    content.get("work_package_status"),
                    work_state.get("status"),
                )
                if isinstance(value, str) and value.strip()
            ),
            "",
        )
        review_state = next(
            (
                str(value).strip().casefold()
                for value in (
                    exact.get("review_state"),
                    content.get("review_state"),
                    work_state.get("review_state"),
                )
                if isinstance(value, str) and value.strip()
            ),
            "",
        )
        conflicts = next(
            (
                value
                for value in (
                    exact.get("conflict_fields"),
                    content.get("conflict_fields"),
                    content.get("conflict_work_package_ids"),
                    work_state.get("conflict_fields"),
                )
                if isinstance(value, (list, tuple)) and value
            ),
            (),
        )
        if (
            status in {"blocked", "conflict", "failed", "verification_failed"}
            or verification in {"failed", "withdrawn"}
            or review_state == "conflict"
            or bool(conflicts)
        ):
            return VerificationOutcome(
                "blocked", ("public_work.completion_gate_blocked",)
            )
        if status == "done" or (not status and verification == "passed"):
            return VerificationOutcome(
                "passed", ("public_work.completion_gate_passed",)
            )
        if (
            "stale" in verification
            or str(exact.get("freshness", "")).casefold()
            in {"pending", "pending_merge"}
            or str(content.get("freshness", "")).casefold()
            in {"pending", "pending_merge"}
        ):
            return VerificationOutcome(
                "unavailable", ("public_work.completion_gate_stale",)
            )
        return VerificationOutcome(
            "incomplete", ("public_work.completion_gate_incomplete",)
        )

    @staticmethod
    def _existing_binding(
        aggregate: Any,
        *,
        resource_kind: str,
        resource_id: str,
        selector: Mapping[str, Any],
        fragment_locator: str,
    ) -> EvidenceBinding | None:
        selected = dict(selector)
        return next(
            (
                item
                for item in aggregate.context_lease.bindings
                if item.route_scope == PUBLIC_WORK_PROFILE.route_scope
                and item.resource_kind == resource_kind
                and item.resource_id == resource_id
                and item.exact_selector == selected
                and item.fragment_locator == fragment_locator
                and item.state in {"valid", "dirty"}
            ),
            None,
        )

    @staticmethod
    def _verification_barrier_passed(
        expected_token: Any,
        result: Any,
    ) -> bool:
        return bool(
            result.status == "not_modified"
            and result.coverage_complete
            and result.work_view_token == expected_token
            and not result.continuation_reset
            and result.next_continuation is None
            and not result.relevant_items
        )

    @staticmethod
    def _focus_ids(
        declaration: CheckpointDeclaration,
        cursor: ApplicationCursor | None,
    ) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
        direct = {
            kind: tuple(
                dict.fromkeys(
                    item.object_id
                    for item in declaration.consumption_request.work_focus_selectors
                    if item.object_kind == kind
                )
            )
            for kind in ("workstream", "feature", "work_package")
        }
        payload = (
            cursor.payload
            if cursor is not None
            and isinstance(cursor.payload, PublicWorkPulseCursorPayload)
            else None
        )
        if declaration.consumption_request.work_focus_selectors:
            return (
                direct["workstream"],
                direct["feature"],
                direct["work_package"],
            )
        return (
            payload.focus_workstream_ids if payload is not None else (),
            payload.focus_feature_ids if payload is not None else (),
            payload.focus_work_package_ids if payload is not None else (),
        )

    @staticmethod
    def _compact_summary(
        item: Mapping[str, Any],
        exact: Mapping[str, Any],
        visible_items: Mapping[str, Mapping[str, Any]],
    ) -> str:
        compact = item.get("compact", {})
        compact_value = dict(compact) if isinstance(compact, Mapping) else {}
        work_state_value = exact.get("work_state", {})
        work_state = (
            dict(work_state_value)
            if isinstance(work_state_value, Mapping)
            else {}
        )
        delivery_state_value = compact_value.get("delivery_state", {})
        delivery_state = (
            dict(delivery_state_value)
            if isinstance(delivery_state_value, Mapping)
            else {}
        )
        status = str(
            item.get("status")
            or compact_value.get("status")
            or compact_value.get("current_status")
            or exact.get("status_name")
            or work_state.get("status")
            or ""
        ).strip()
        parts: list[str] = []
        if status:
            parts.append(f"状态：{status}")

        if "blocking_dependency_ids" in delivery_state:
            dependencies_value = delivery_state.get("blocking_dependency_ids") or ()
        else:
            dependencies_value = (
                item.get("dependencies")
                or item.get("dependency_ids")
                or compact_value.get("dependencies")
                or compact_value.get("dependency_ids")
                or exact.get("dependencies")
                or exact.get("dependency_ids")
                or work_state.get("dependencies")
                or work_state.get("dependency_ids")
                or ()
            )
        dependencies = (
            dependencies_value
            if isinstance(dependencies_value, (list, tuple))
            else (dependencies_value,)
        )
        dependency_labels: list[str] = []
        completed_states = {
            "accepted",
            "closed",
            "complete",
            "completed",
            "done",
            "passed",
            "verified",
        }
        for dependency in dependencies:
            dependency_value = (
                dict(dependency) if isinstance(dependency, Mapping) else {}
            )
            dependency_id = str(
                dependency_value.get("work_package_id")
                or dependency_value.get("object_id")
                or dependency_value.get("id")
                or (dependency if isinstance(dependency, str) else "")
            ).strip()
            related = visible_items.get(dependency_id, {}) if dependency_id else {}
            related_compact_value = related.get("compact", {})
            related_compact = (
                dict(related_compact_value)
                if isinstance(related_compact_value, Mapping)
                else {}
            )
            dependency_status = str(
                dependency_value.get("status")
                or related.get("status")
                or related_compact.get("status")
                or ""
            ).strip()
            if dependency_status.casefold() in completed_states:
                continue
            title = str(
                dependency_value.get("title")
                or related_compact.get("title")
                or dependency_id
            ).strip()
            if not title:
                continue
            label = title
            if dependency_id and dependency_id != title:
                label += f"（{dependency_id}）"
            if dependency_status:
                label += f"[{dependency_status}]"
            if label not in dependency_labels:
                dependency_labels.append(label)
            if len(dependency_labels) >= 8:
                break
        if dependency_labels:
            prefix = "依赖未闭合" if status.casefold() == "blocked" else "依赖"
            parts.append(f"{prefix}：{'、'.join(dependency_labels)}")

        blocker = str(
            item.get("blocked_reason")
            or compact_value.get("blocked_reason")
            or compact_value.get("blocker_summary")
            or compact_value.get("current_blocker")
            or exact.get("blocked_reason")
            or work_state.get("blocked_reason")
            or ""
        ).strip()
        if status.casefold() == "blocked":
            if blocker:
                parts.append(f"阻塞依据：{blocker}")
            elif not dependency_labels:
                parts.append("阻塞依据：当前权威视图未提供可解释原因")

        verification_state = str(
            compact_value.get("verification_state")
            or item.get("verification_state")
            or exact.get("verification_state")
            or work_state.get("verification_state")
            or ""
        ).strip()
        if verification_state and verification_state.casefold() != "passed":
            parts.append(f"正式 Verification：{verification_state}")

        detail = ""
        for source, keys in (
            (compact_value, ("goal", "summary", "current_state", "title", "next_action")),
            (exact, ("summary", "content")),
        ):
            for key in keys:
                value = source.get(key)
                if isinstance(value, str) and value.strip():
                    detail = value.strip()
                    break
            if detail:
                break
        if detail:
            parts.append(f"目标/摘要：{detail}")
        if parts:
            return compact_claim("；".join(parts))
        if compact_value:
            return compact_claim(
                json.dumps(compact_value, ensure_ascii=False, sort_keys=True)
            )
        return compact_claim(f"{item.get('object_kind', 'work_item')} 状态未知")

    @staticmethod
    def _queue_values(value: Any) -> tuple[str, ...]:
        raw = value if isinstance(value, (list, tuple)) else (value,)
        result: list[str] = []
        for item in raw:
            if isinstance(item, Mapping):
                text = str(
                    item.get("summary")
                    or item.get("question")
                    or item.get("title")
                    or ""
                ).strip()
            else:
                text = str(item).strip() if item is not None else ""
            if text and text not in result:
                result.append(compact_claim(text))
        return tuple(result[:8])

    @classmethod
    def _derived_queue_items(
        cls,
        *,
        object_id: str,
        selector: Mapping[str, Any],
        item: Mapping[str, Any],
        exact: Mapping[str, Any],
        allowed_actions: tuple[str, ...],
    ) -> tuple[WorkApplicationItem, ...]:
        compact_value = item.get("compact", {})
        compact = dict(compact_value) if isinstance(compact_value, Mapping) else {}
        result: list[WorkApplicationItem] = []
        next_action = str(
            compact.get("next_best_action")
            or compact.get("next_action")
            or exact.get("next_best_action")
            or exact.get("next_action")
            or (allowed_actions[0] if allowed_actions else "")
        ).strip()
        if next_action:
            result.append(
                WorkApplicationItem(
                    item_id=stable_id("workview", f"{object_id}:next:{next_action}"),
                    item_kind="next_best_action",
                    title="Next Best Action",
                    summary=compact_claim(next_action),
                    exact_selector=dict(selector),
                    allowed_actions=allowed_actions,
                    boundaries=(
                        "下一动作来自当前角色可见状态、依赖和阻塞，不从活动量推断",
                    ),
                )
            )
        decision_values = cls._queue_values(
            compact.get("decision_queue")
            or compact.get("open_decisions")
            or exact.get("decision_queue")
        )
        decision_authorized = any(
            token in action.casefold()
            for action in allowed_actions
            for token in ("decide", "approve", "resolve", "update")
        )
        if decision_values and decision_authorized:
            result.append(
                WorkApplicationItem(
                    item_id=stable_id(
                        "workview", f"{object_id}:decisions:{canonical_json(decision_values)}"
                    ),
                    item_kind="decision_queue",
                    title="Decision Queue",
                    summary="；".join(decision_values),
                    exact_selector=dict(selector),
                    allowed_actions=allowed_actions,
                    boundaries=("仅包含 caller 当前有权决定且会改变业务结果的问题",),
                )
            )
        verification_values = cls._queue_values(
            compact.get("verification_queue")
            or exact.get("verification_queue")
        )
        verification_state = str(
            compact.get("verification_state")
            or exact.get("verification_state")
            or ""
        ).casefold()
        verification_authorized = any(
            token in action.casefold()
            for action in allowed_actions
            for token in ("verify", "attest", "accept", "review")
        )
        if not verification_values and verification_authorized and verification_state not in {
            "",
            "passed",
        }:
            verification_values = (
                compact_claim(f"Verification state: {verification_state}"),
            )
        if verification_values and verification_authorized:
            result.append(
                WorkApplicationItem(
                    item_id=stable_id(
                        "workview",
                        f"{object_id}:verification:{canonical_json(verification_values)}",
                    ),
                    item_kind="verification_queue",
                    title="Verification Queue",
                    summary="；".join(verification_values),
                    exact_selector=dict(selector),
                    allowed_actions=allowed_actions,
                    boundaries=("仅包含 caller 当前 tester / acceptance 权限允许处理的对象",),
                )
            )
        return tuple(result)

    def consume(self, value: AdapterInput) -> AdapterResult:
        declaration = value.declaration
        existing = self._cursor(value.aggregate)
        outcomes: list[VerificationOutcome] = []
        policy_signals = []
        existing_payload = (
            existing.payload
            if existing is not None
            and isinstance(existing.payload, PublicWorkPulseCursorPayload)
            else None
        )
        query = compose_bounded_search_query(
            (
                declaration.task_understanding.goal,
                *declaration.task_understanding.features,
                *(item.object_id for item in declaration.consumption_request.work_focus_selectors),
            ),
            separator=" ",
            reason_prefix="assist_public_work_query",
        ).value
        focus_workstream_ids, focus_feature_ids, focus_ids = self._focus_ids(
            declaration, existing
        )
        focus_matches_cursor = bool(
            existing_payload is not None
            and existing_payload.focus_workstream_ids == focus_workstream_ids
            and existing_payload.focus_feature_ids == focus_feature_ids
            and existing_payload.focus_work_package_ids == focus_ids
        )
        continuation = (
            existing_payload.continuation
            if declaration.checkpoint_type != "verify"
            and existing is not None
            and existing.state == "dirty"
            and focus_matches_cursor
            else None
        )
        known = (
            existing_payload.known_work_view_token
            if declaration.checkpoint_type != "verify"
            and existing_payload is not None
            else None
        )
        delta = self._progress.query_delta(
            ProgressDeltaRequest(
                workspace_path=declaration.workspace_ref.workspace_path,
                query=query,
                focus_workstream_ids=focus_workstream_ids,
                focus_feature_ids=focus_feature_ids,
                focus_work_package_ids=focus_ids,
                known_work_view_token=known,
                limit=min(declaration.limits.max_candidates, 16),
                page_size=self.profile.max_exact_reads,
                continuation=continuation,
            )
        )
        if delta.status == "not_modified" and not delta.coverage_complete:
            return AdapterResult(
                bindings=self._failure_bindings(value.aggregate, terminal=False),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    focus_ids=focus_ids,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "authoritative_work_coverage_incomplete",
                        "coverage_reasons": list(delta.coverage_reasons),
                    },
                ),
                query_status="partial",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        ("public_work.authoritative_coverage_incomplete",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if delta.status == "not_modified":
            cursors: tuple[ApplicationCursor, ...] = ()
            if existing is not None:
                payload = existing.payload
                if (
                    isinstance(payload, PublicWorkPulseCursorPayload)
                    and delta.work_view_token is not None
                ):
                    payload = replace(
                        payload,
                        known_work_view_token=delta.work_view_token,
                    )
                cursors = (
                    replace(existing, state="active", payload=payload),
                )
            verification_outcome = (
                VerificationOutcome(
                    "incomplete",
                    (
                        "public_work.completion_gate_exact_revalidation_required",
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            )
            return AdapterResult(
                cursors=cursors,
                skipped=({"route_scope": self.profile.route_scope, "reason": "no_work_delta"},),
                query_status="not_modified",
                verification_outcome=verification_outcome,
            )
        if delta.status != "changed" or delta.work_view_token is None:
            raw_result = {
                "status": delta.status,
                "reason": delta.reason,
            }
            outcome = authoritative_read_outcome(
                raw_result,
                reason_prefix="public_work",
                evidence_present=False,
            )
            terminal = outcome.status == "blocked" or authority_result_terminal(
                raw_result
            )
            permission_signal = authority_permission_signal(
                raw_result,
                route_scope=self.profile.route_scope,
                subject_ref=declaration.workspace_ref.project_id,
            )
            return AdapterResult(
                bindings=self._failure_bindings(
                    value.aggregate, terminal=terminal
                ),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    focus_ids=focus_ids,
                    terminal=terminal,
                ),
                skipped=({"route_scope": self.profile.route_scope, "reason": delta.reason or delta.status},),
                query_status=delta.status,
                verification_outcome=(
                    outcome
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
                policy_signals=(
                    (permission_signal,)
                    if permission_signal is not None
                    else ()
                ),
            )
        if delta.reason == "projection_pending":
            return AdapterResult(
                bindings=self._failure_bindings(
                    value.aggregate, terminal=False
                ),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    focus_ids=focus_ids,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "projection_pending",
                    },
                ),
                query_status="pending",
                verification_outcome=(
                    VerificationOutcome(
                        "unavailable",
                        ("public_work.projection_pending",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if (
            declaration.checkpoint_type == "verify"
            and delta.coverage_complete
            and delta.next_continuation is not None
        ):
            if delta.total_items > self.profile.max_verification_exact_reads:
                delta = replace(
                    delta,
                    coverage_complete=False,
                    coverage_reasons=("verification_exact_scope_too_large",),
                )
            else:
                first_delta = delta
                combined_items = list(delta.relevant_items)
                next_page: PublicWorkContinuation | None = (
                    delta.next_continuation
                )
                while next_page is not None:
                    page = self._progress.query_delta(
                        ProgressDeltaRequest(
                            workspace_path=(
                                declaration.workspace_ref.workspace_path
                            ),
                            query=query,
                            focus_workstream_ids=focus_workstream_ids,
                            focus_feature_ids=focus_feature_ids,
                            focus_work_package_ids=focus_ids,
                            known_work_view_token=first_delta.work_view_token,
                            limit=min(declaration.limits.max_candidates, 16),
                            page_size=self.profile.max_exact_reads,
                            continuation=next_page,
                        )
                    )
                    if (
                        page.status != "changed"
                        or page.work_view_token != first_delta.work_view_token
                        or not page.coverage_complete
                        or page.continuation_reset
                        or page.page_offset != len(combined_items)
                    ):
                        delta = replace(
                            first_delta,
                            coverage_complete=False,
                            coverage_reasons=(
                                "verification_snapshot_changed_during_revalidation",
                            ),
                        )
                        break
                    combined_items.extend(page.relevant_items)
                    next_page = page.next_continuation
                else:
                    delta = replace(
                        first_delta,
                        relevant_items=tuple(combined_items),
                        page_offset=0,
                        next_continuation=None,
                        continuation_reset=False,
                    )
        work_item_budget_exceeded = (
            len(delta.relevant_items)
            > (
                self.profile.max_verification_exact_reads
                if declaration.checkpoint_type == "verify"
                else self.profile.max_exact_reads
            )
        )
        if not delta.coverage_complete or work_item_budget_exceeded:
            coverage_reasons = list(delta.coverage_reasons)
            if work_item_budget_exceeded:
                coverage_reasons.append("exact_read_budget_exceeded")
            return AdapterResult(
                bindings=self._failure_bindings(value.aggregate, terminal=False),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    focus_ids=focus_ids,
                    terminal=False,
                ),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "authoritative_work_coverage_incomplete",
                        "coverage_reasons": coverage_reasons,
                    },
                ),
                query_status="partial",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        ("public_work.authoritative_coverage_incomplete",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if not delta.relevant_items:
            fingerprint = sha256_text(canonical_json([]))
            project_value = delta.context.get("project", {})
            project = dict(project_value) if isinstance(project_value, Mapping) else {}
            retired_bindings = tuple(
                binding.transition("invalid")
                for binding in value.aggregate.context_lease.bindings
                if binding.route_scope == self.profile.route_scope
                and str(binding.exact_selector.get("project_id", ""))
                == delta.work_view_token.project_id
                and binding.state in {"valid", "dirty"}
            )
            cursor = ApplicationCursor(
                cursor_id=(
                    existing.cursor_id
                    if existing is not None
                    else stable_id(
                        "cursor",
                        f"{delta.work_view_token.project_id}:{fingerprint}",
                    )
                ),
                cursor_kind="public_work_pulse",
                state="active",
                payload=PublicWorkPulseCursorPayload(
                    project_id=delta.work_view_token.project_id,
                    role_view=str(project.get("role", "reader")),
                    focus_workstream_ids=focus_workstream_ids,
                    focus_feature_ids=focus_feature_ids,
                    focus_work_package_ids=focus_ids,
                    known_work_view_token=delta.work_view_token,
                    last_delivered_fingerprint=fingerprint,
                    work_item_binding_ids=(),
                ),
            )
            return AdapterResult(
                bindings=retired_bindings,
                cursors=(cursor,),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "empty_work_view",
                    },
                ),
                query_status="changed",
                verification_outcome=(
                    VerificationOutcome(
                        "incomplete",
                        ("public_work.completion_gate_missing",),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        bindings = []
        view_items = []
        skipped: list[dict[str, Any]] = []
        conflicts: list[dict[str, Any]] = []
        exact_failure = False
        terminal_failure = False
        visible_items: dict[str, Mapping[str, Any]] = {}
        for visible_item in delta.relevant_items:
            visible_id = str(
                visible_item.get("work_package_id")
                or visible_item.get("feature_id")
                or visible_item.get("workstream_id")
                or ""
            ).strip()
            if visible_id:
                visible_items[visible_id] = visible_item
        for item in delta.relevant_items:
            selector_value = item.get("exact_selector", {})
            selector = dict(selector_value) if isinstance(selector_value, Mapping) else {}
            if not selector:
                skipped.append({"route_scope": self.profile.route_scope, "reason": "work_exact_selector_required"})
                exact_failure = True
                if declaration.checkpoint_type == "verify":
                    outcomes.append(
                        VerificationOutcome(
                            "incomplete",
                            ("public_work.exact_selector_missing",),
                        )
                    )
                continue
            exact = self._progress.read_exact(
                workspace_path=declaration.workspace_ref.workspace_path,
                selector=selector,
                operation="summary",
            )
            # A Delta compact cannot fill an empty Exact Read.  The selector
            # revalidation must return its own authority material before any
            # Binding or Completion proof can be committed.
            evidence_present = bool(
                exact.get("content") or exact.get("summary")
            )
            exact_outcome = authoritative_read_outcome(
                exact,
                reason_prefix="public_work",
                evidence_present=evidence_present,
            )
            if (
                str(exact.get("status", "")).casefold()
                not in AUTHORITATIVE_READ_STATUSES
                or exact_outcome.status != "passed"
            ):
                failed_object_id = str(
                    item.get("work_package_id")
                    or item.get("feature_id")
                    or item.get("workstream_id")
                    or ""
                )
                skipped.append({"route_scope": self.profile.route_scope, "reason": str(exact.get("reason") or exact.get("status") or "work_exact_read_failed"), "object_id": failed_object_id})
                permission_signal = authority_permission_signal(
                    exact,
                    route_scope=self.profile.route_scope,
                    subject_ref=failed_object_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                exact_failure = True
                terminal = exact_outcome.status == "blocked" or authority_result_terminal(exact)
                terminal_failure = terminal_failure or terminal
                if declaration.checkpoint_type == "verify":
                    outcomes.append(exact_outcome)
                if exact_outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": exact_outcome.reasons[0],
                            "object_id": str(
                                item.get("work_package_id")
                                or item.get("feature_id")
                                or ""
                            ),
                        }
                    )
                continue
            gate_outcome: VerificationOutcome | None = None
            if declaration.checkpoint_type == "verify":
                gate_outcome = self._completion_gate_outcome(exact)
                outcomes.append(
                    merge_verification_outcomes(
                        (exact_outcome, gate_outcome)
                    )
                )
                if gate_outcome.status == "blocked":
                    conflicts.append(
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": gate_outcome.reasons[0],
                            "object_id": str(
                                item.get("work_package_id")
                                or item.get("feature_id")
                                or ""
                            ),
                        }
                    )
            object_kind = str(item.get("object_kind", "work_package"))
            object_id = str(
                item.get("work_package_id")
                or item.get("feature_id")
                or item.get("workstream_id")
                or selector_digest(selector)
            )
            summary_fragment = "public_work:exact_summary"
            gate_fragment = "public_work:completion_gate"
            binding = make_binding(
                declaration=declaration,
                route_scope=self.profile.route_scope,
                resource_kind=object_kind,
                resource_id=object_id,
                covered_context_types=_public_work_binding_context_types(
                    item,
                    exact,
                ),
                source_applicability=binding_source_applicability(item),
                exact_selector=selector,
                fragment_locator=summary_fragment,
                usage_role="must_follow",
                invalidation_keys=self.profile.invalidation,
                existing_binding=self._existing_binding(
                    value.aggregate,
                    resource_kind=object_kind,
                    resource_id=object_id,
                    selector=selector,
                    fragment_locator=summary_fragment,
                ),
            )
            gate_binding = (
                make_binding(
                    declaration=declaration,
                    route_scope=self.profile.route_scope,
                    resource_kind=object_kind,
                    resource_id=object_id,
                    covered_context_types=("completion_gate",),
                    source_applicability=binding_source_applicability(item),
                    exact_selector=selector,
                    fragment_locator=gate_fragment,
                    usage_role="must_follow",
                    invalidation_keys=self.profile.invalidation,
                    existing_binding=self._existing_binding(
                        value.aggregate,
                        resource_kind=object_kind,
                        resource_id=object_id,
                        selector=selector,
                        fragment_locator=gate_fragment,
                    ),
                )
                if gate_outcome is not None
                and gate_outcome.status == "passed"
                else None
            )
            item_kind = (
                "completion_gate"
                if declaration.checkpoint_type == "verify"
                else "work_delta"
                if existing is not None
                else "work_brief"
            )
            context_actions = delta.context.get("allowed_next_actions", [])
            allowed_actions = tuple(
                str(action) for action in context_actions if isinstance(action, str)
            )
            view_item = WorkApplicationItem(
                item_id=stable_id("workview", f"{object_id}:{item_kind}:{selector_digest(selector)}"),
                item_kind=item_kind,
                title=str(
                    dict(item.get("compact", {})).get("title")
                    if isinstance(item.get("compact"), Mapping)
                    else object_id
                ) or object_id,
                summary=self._compact_summary(item, exact, visible_items),
                exact_selector=selector,
                allowed_actions=allowed_actions,
                boundaries=(
                    f"caller role: {dict(delta.context.get('project', {})).get('role', 'reader')}",
                    "开发完成声明不能替代正式 Verification Attestation",
                    "仅可执行 principal_capabilities 允许的业务动作",
                ),
            )
            bindings.append(binding)
            if gate_binding is not None:
                bindings.append(gate_binding)
            view_items.append(view_item)
            if declaration.checkpoint_type != "verify":
                view_items.extend(
                    self._derived_queue_items(
                        object_id=object_id,
                        selector=selector,
                        item=item,
                        exact=exact,
                        allowed_actions=allowed_actions,
                    )
                )
        if exact_failure:
            return AdapterResult(
                bindings=self._failure_bindings(
                    value.aggregate, terminal=terminal_failure
                ),
                cursors=self._failure_cursor(
                    existing,
                    declaration,
                    focus_ids=focus_ids,
                    terminal=terminal_failure,
                ),
                skipped=tuple(skipped),
                conflicts=tuple(conflicts),
                policy_signals=tuple(policy_signals),
                query_status="partial",
                verification_outcome=(
                    merge_verification_outcomes(
                        outcomes,
                        default=VerificationOutcome(
                            "incomplete",
                            ("public_work.exact_evidence_incomplete",),
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        if declaration.checkpoint_type == "verify":
            # Exact Reads are not atomic with the initial Delta snapshot.  A
            # final conditional read closes that race: only the identical
            # token returning a complete, empty not-modified response proves
            # that every gate above belonged to one unchanged Work View.
            barrier = self._progress.query_delta(
                ProgressDeltaRequest(
                    workspace_path=declaration.workspace_ref.workspace_path,
                    query=query,
                    focus_workstream_ids=focus_workstream_ids,
                    focus_feature_ids=focus_feature_ids,
                    focus_work_package_ids=focus_ids,
                    known_work_view_token=delta.work_view_token,
                    limit=min(declaration.limits.max_candidates, 16),
                    page_size=self.profile.max_exact_reads,
                    continuation=None,
                )
            )
            if not self._verification_barrier_passed(
                delta.work_view_token,
                barrier,
            ):
                barrier_value = {
                    "status": barrier.status,
                    "reason": barrier.reason,
                }
                terminal = authority_result_terminal(barrier_value)
                permission_signal = authority_permission_signal(
                    barrier_value,
                    route_scope=self.profile.route_scope,
                    subject_ref=declaration.workspace_ref.project_id,
                )
                if permission_signal is not None:
                    policy_signals.append(permission_signal)
                barrier_outcome = VerificationOutcome(
                    "incomplete",
                    (
                        "public_work.verification_snapshot_changed_after_exact_read",
                    ),
                )
                return AdapterResult(
                    bindings=self._failure_bindings(
                        value.aggregate,
                        terminal=terminal,
                    ),
                    cursors=self._failure_cursor(
                        existing,
                        declaration,
                        focus_ids=focus_ids,
                        terminal=terminal,
                    ),
                    skipped=(
                        *tuple(skipped),
                        {
                            "route_scope": self.profile.route_scope,
                            "reason": (
                                "verification_snapshot_changed_after_exact_read"
                            ),
                            "barrier_status": barrier.status,
                        },
                    ),
                    conflicts=tuple(conflicts),
                    policy_signals=tuple(policy_signals),
                    query_status="partial",
                    verification_outcome=merge_verification_outcomes(
                        (*outcomes, barrier_outcome),
                        default=barrier_outcome,
                    ),
                )
        if not bindings or not view_items:
            return AdapterResult(
                skipped=tuple(skipped) or ({"route_scope": self.profile.route_scope, "reason": "no_relevant_work_items"},),
                query_status="no_op",
                policy_signals=tuple(policy_signals),
                verification_outcome=(
                    merge_verification_outcomes(
                        outcomes,
                        default=VerificationOutcome(
                            "incomplete",
                            ("public_work.completion_gate_missing",),
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        fingerprint = sha256_text(
            canonical_json([item.to_dict() for item in view_items])
        )
        payload = WorkApplicationViewPayload(
            project_id=delta.work_view_token.project_id,
            work_view_token=delta.work_view_token,
            items=tuple(view_items),
            last_delivered_fingerprint=fingerprint,
        )
        envelope = ConsumptionEnvelope(
            envelope_id=stable_id("envelope", f"public-work:{fingerprint}"),
            profile_id=self.profile.profile_id,
            payload_type=self.profile.payload_type,
            evidence_binding_ids=tuple(item.binding_id for item in bindings),
            capability=(
                "verify_against"
                if declaration.checkpoint_type == "verify"
                else "watch_delta"
            ),
            output_target=declaration.consumption_request.output_target,
            authority_domain=self.profile.authority_domain,
            freshness=("pending" if delta.reason == "projection_pending" else "current"),
            confidence="high",
            applies_to=applies_to(declaration),
            action_delta=(
                "在完成声明前按正式 Completion Gate 和 Verification 状态逐项核对。"
                if declaration.checkpoint_type == "verify"
                else "把当前角色可见的任务边界、依赖和下一动作加入开发计划。"
            ),
            must_not_claim=(
                "不能把普通 Contribution 当作正式 Verification Attestation",
                "不能从活动量推断任务完成或成员表现",
            ),
            conflict_keys=(),
            invalidation_keys=self.profile.invalidation,
            payload=payload,
        )
        project = delta.context.get("project", {})
        project = dict(project) if isinstance(project, Mapping) else {}
        continuing_snapshot = bool(
            existing_payload is not None
            and existing_payload.known_work_view_token == delta.work_view_token
            and delta.page_offset > 0
            and not delta.continuation_reset
        )
        prior_binding_ids = (
            existing_payload.work_item_binding_ids
            if continuing_snapshot and existing_payload is not None
            else ()
        )
        current_binding_ids = tuple(item.binding_id for item in bindings)
        cursor_binding_ids = tuple(
            dict.fromkeys((*prior_binding_ids, *current_binding_ids))
        )
        retired_bindings = (
            tuple(
                item.transition("invalid")
                for item in value.aggregate.context_lease.bindings
                if item.route_scope == self.profile.route_scope
                and item.binding_id not in current_binding_ids
                and item.state in {"valid", "dirty"}
            )
            if not continuing_snapshot
            else ()
        )
        binding_updates = (*retired_bindings, *bindings)
        cursor = ApplicationCursor(
            cursor_id=(existing.cursor_id if existing is not None else stable_id("cursor", f"{delta.work_view_token.project_id}:{fingerprint}")),
            cursor_kind="public_work_pulse",
            state=("dirty" if delta.next_continuation is not None else "active"),
            payload=PublicWorkPulseCursorPayload(
                project_id=delta.work_view_token.project_id,
                role_view=str(project.get("role", "reader")),
                focus_workstream_ids=focus_workstream_ids,
                focus_feature_ids=focus_feature_ids,
                focus_work_package_ids=focus_ids,
                known_work_view_token=delta.work_view_token,
                last_delivered_fingerprint=fingerprint,
                work_item_binding_ids=cursor_binding_ids,
                continuation=delta.next_continuation,
            ),
        )
        if (
            existing is not None
            and isinstance(existing.payload, PublicWorkPulseCursorPayload)
            and existing.payload.last_delivered_fingerprint == fingerprint
        ):
            return AdapterResult(
                bindings=tuple(binding_updates),
                cursors=(cursor,),
                skipped=(
                    {
                        "route_scope": self.profile.route_scope,
                        "reason": "no_work_action_delta",
                    },
                ),
                conflicts=tuple(conflicts),
                policy_signals=tuple(policy_signals),
                query_status="not_modified",
                verification_outcome=(
                    merge_verification_outcomes(
                        outcomes,
                        default=VerificationOutcome(
                            "incomplete",
                            ("public_work.completion_gate_missing",),
                        ),
                    )
                    if declaration.checkpoint_type == "verify"
                    else VerificationOutcome.not_applicable()
                ),
            )
        return AdapterResult(
            bindings=tuple(binding_updates),
            envelopes=(envelope,),
            cursors=(cursor,),
            skipped=tuple(skipped),
            conflicts=tuple(conflicts),
            policy_signals=tuple(policy_signals),
            recheck_conditions=(
                {"type": "work_view_token_changed", "description": "相关 Catalog、Work Package、Contribution 或 Verification 变化"},
                {"type": "task_phase_entered", "phase": "verify"},
            ),
            query_status="changed",
            verification_outcome=(
                merge_verification_outcomes(
                    outcomes,
                    default=VerificationOutcome(
                        "incomplete",
                        ("public_work.completion_gate_missing",),
                    ),
                )
                if declaration.checkpoint_type == "verify"
                else VerificationOutcome.not_applicable()
            ),
        )


__all__ = ["PUBLIC_WORK_NEEDS", "PublicWorkAdapter"]
