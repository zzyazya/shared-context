from __future__ import annotations

from contextlib import ExitStack
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import json
import math
import os
from pathlib import Path
import threading
from typing import Any, Callable, Iterable, Mapping

from shared_context.contracts.utils import make_id, now_iso, sha256_text, stable_id

from ..domain._validation import (
    AssistDomainError,
    opaque_id,
    require_exact_fields,
    require_mapping,
)
from ..domain.application_cursor import (
    PublicWorkPulseCursorPayload,
    VerificationSweepCursorPayload,
)
from ..domain.consumption_envelope import (
    ConflictViewPayload,
    ConsumptionEnvelope,
    EvidenceClaimsPayload,
    ProfessionalLensViewPayload,
    evidence_claim_ref,
)
from ..domain.evidence_binding import EvidenceBinding
from ..domain.ledger import LedgerEntry
from ..domain.interaction_guidance import InteractionGuidance
from ..domain.mode_instance import (
    ModeInstance,
    ProfessionalLensModePayload,
    normalize_professional_lens_focus_identity as _focus_key,
)
from ..domain.notification_decision import NotificationDecision
from ..domain.receipts import MutationSummary, ResumeReceipt, UsageReceipt
from ..domain.task_aggregate import AssistTaskAggregate
from ..domain.verification_outcome import VerificationOutcome
from ..ports.task_store import (
    AssistIdempotencyConflict,
    AssistRevisionConflict,
    AssistTaskConflict,
    DecisionRequest,
    MutationRequest,
    TaskAggregateStore,
)
from ..profiles.consumption_profiles import DESIGN_DECISION_PROFILE
from .attention_contracts import TaskAttentionCommand
from .agent_delivery import (
    project_active_mode,
    project_agent_diagnostics,
    project_consumption_envelope,
    project_mode_update,
)
from .consumption_kernel import ConsumptionKernel, KernelDecision
from .contracts import CheckpointDeclaration
from .delivery_policy import envelope_is_agent_deliverable
from .interaction_guidance import (
    CHECKPOINT_RESULT_SCHEMA,
    InteractionGuidanceComposer,
    checkpoint_terminal_result,
)
from .notification_policy import NotificationPolicy
from .resume_context import build_resume_context
from .task_scope import declaration_entity_fingerprint


ATTENTION_CONTROL_RESULT_SCHEMA = "assist_task_attention_result.v1"
CHECKPOINT_DIRECTIVE_SCHEMA = "assist_checkpoint_directive.v2"
HOOK_EVENT_SCHEMA = "assist_hook_event.v1"
ASSIST_MAINTENANCE_RESULT_SCHEMA = "assist_maintenance_result.v1"
DEFAULT_CHECKPOINT_GUARD_TIMEOUT_SECONDS = 6.0
_DESIGN_PROFILE_ID = "design_decision.v1"
_DESIGN_ROUTE_SCOPE = "design_thinking"
_DESIGN_CONFLICT_MAX_BINDINGS = DESIGN_DECISION_PROFILE.max_exact_reads
CHECKPOINT_INSTRUCTIONS = {
    "plan": (
        "在形成计划或第一次实质动作前调用 assist_checkpoint_tool，"
        "提交基于完整窗口的结构化 Context Declaration；不要提交思维链。"
        "没有 Hook Ticket 但当前动作可能依赖项目特有、跨窗口或权威治理"
        "上下文时，使用空任务身份主动建立 plan。"
        "取得结果后结合完整窗口遵守 interaction_guidance：服务用户目标、"
        "不要原样转发 payload，表现形式由 Agent 自主决定。"
    ),
    "replan": (
        "检测到可能影响当前任务的变化；继续实质动作前调用 "
        "assist_checkpoint_tool 重新声明受影响部分；不要提交思维链。"
        "取得结果后结合完整窗口遵守 interaction_guidance，不要原样转发"
        " payload，表现形式由 Agent 自主决定。"
    ),
    "verify": (
        "仅在准备声称实现、修改、评审执行或其它交付动作已经完成时"
        "调用 assist_checkpoint_tool；只读回答结束不属于完成声明。"
        "提交可验证的完成声明和验证依据；不要提交思维链。"
        "取得结果后结合完整窗口遵守 interaction_guidance，不要原样转发"
        " payload，表现形式由 Agent 自主决定。"
    ),
}


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )

def _opaque(value: Any, prefix: str, seed: str) -> str:
    selected = str(value or "").strip()
    return selected or stable_id(prefix, seed)


def _expires_at(now: str, days: int = 7) -> str:
    parsed = datetime.fromisoformat(now.replace("Z", "+00:00"))
    return (parsed + timedelta(days=days)).isoformat()


def _normalized_workspace_path(value: str) -> str:
    return os.path.normcase(str(Path(value).resolve()))


def _workspace_path_fingerprint(value: str) -> str:
    return sha256_text(_normalized_workspace_path(value))


def _path_parts(value: Any) -> tuple[str, ...]:
    normalized = str(value or "").strip().replace("\\", "/").casefold()
    return tuple(
        part
        for part in normalized.split("/")
        if part and part not in {".", ".."}
    )


def _module_path_parts(value: Any) -> tuple[str, ...]:
    """Return only module targets that are explicit enough for path fencing.

    A free-form module label is useful to the Agent but is not sufficient
    evidence that an edited file crossed a module boundary.  Sidecar therefore
    treats slash-delimited (or dotted import-style) targets as path-addressable
    and stays quiet for ambiguous labels.
    """

    raw = str(value or "").strip()
    if not raw or any(character.isspace() for character in raw):
        return ()
    if "/" not in raw and "\\" not in raw:
        if "." not in raw:
            return ()
        raw = raw.replace(".", "/")
    return _path_parts(raw)


def _contains_path_parts(
    path_parts: tuple[str, ...],
    target_parts: tuple[str, ...],
) -> bool:
    if not target_parts or len(target_parts) > len(path_parts):
        return False
    width = len(target_parts)
    for index in range(len(path_parts) - width + 1):
        candidate = path_parts[index : index + width]
        if candidate == target_parts:
            return True
        if (
            index + width == len(path_parts)
            and candidate[:-1] == target_parts[:-1]
            and candidate[-1].rsplit(".", 1)[0] == target_parts[-1]
        ):
            return True
    return False


class AssistOrchestrator:
    def __init__(
        self,
        store: TaskAggregateStore,
        kernel: ConsumptionKernel,
        *,
        clock: Callable[[], str] = now_iso,
        notification_policy: NotificationPolicy | None = None,
        checkpoint_guard_timeout_seconds: float = (
            DEFAULT_CHECKPOINT_GUARD_TIMEOUT_SECONDS
        ),
    ) -> None:
        guard_timeout = float(checkpoint_guard_timeout_seconds)
        if (
            not math.isfinite(guard_timeout)
            or guard_timeout <= 0.0
            or guard_timeout > DEFAULT_CHECKPOINT_GUARD_TIMEOUT_SECONDS
        ):
            raise ValueError("assist_checkpoint_guard_timeout_invalid")
        self.store = store
        self.kernel = kernel
        self.clock = clock
        self.notification_policy = notification_policy or NotificationPolicy()
        self.checkpoint_guard_timeout_seconds = guard_timeout
        # First-event task/alias binding needs serialization only for the same
        # Host identity.  Fixed stripes avoid one busy Agent window blocking
        # unrelated windows while keeping the lock set bounded.
        self._hook_identity_locks = tuple(threading.RLock() for _ in range(64))

    def _hook_identity_lock_for(self, payload: Mapping[str, Any]) -> threading.RLock:
        try:
            host_task_ref = str(payload.get("host_task_ref") or "").strip()
            identity = (
                {"host_task_ref": host_task_ref}
                if host_task_ref
                else {
                    "session_ref": payload.get("session_ref"),
                    "window_ref": payload.get("window_ref"),
                }
            )
            key = _canonical_json(
                {
                    "agent_name": payload.get("agent_name"),
                    "workspace_path_fingerprint": (
                        _workspace_path_fingerprint(
                            str(payload.get("workspace_path") or "")
                        )
                    ),
                    **identity,
                }
            )
        except Exception:
            return self._hook_identity_locks[0]
        index = int(sha256_text(key).split(":", 1)[-1][:8], 16) % len(
            self._hook_identity_locks
        )
        return self._hook_identity_locks[index]

    @staticmethod
    def _workspace_id(declaration: CheckpointDeclaration) -> str:
        workspace_id = declaration.workspace_ref.workspace_id.strip()
        if not workspace_id:
            raise AssistDomainError("assist_workspace_id_required")
        return workspace_id

    @staticmethod
    def _intent_fingerprint(declaration: CheckpointDeclaration) -> str:
        return sha256_text(
            _canonical_json(
                {
                    "goal": declaration.task_understanding.goal,
                    "output_target": declaration.consumption_request.output_target,
                }
            )
        )

    @staticmethod
    def _entity_fingerprint(declaration: CheckpointDeclaration) -> str:
        return declaration_entity_fingerprint(declaration)

    @staticmethod
    def _directive_nonce(
        task_id: str, task_generation: int, task_revision: int
    ) -> str:
        return stable_id(
            "nonce", f"{task_id}:{task_generation}:{task_revision}:checkpoint"
        )

    @staticmethod
    def _payload_hash(payload: Mapping[str, Any]) -> str:
        return sha256_text(_canonical_json(dict(payload)))

    @staticmethod
    def _hook_idempotency_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
        """Return the stable Host observation used by Hook receipts.

        ``workspace_id`` is Sidecar enrichment resolved from mutable local
        enablement state; it is not part of the native Hook observation.  A
        retry of the same native request must therefore replay the first
        decision even if the workspace was enabled, disabled, or rebound in
        the meantime.  ``workspace_path`` remains in the fingerprint and
        preserves the original Host scope.
        """

        stable_payload = dict(payload)
        stable_payload.pop("workspace_id", None)
        stable_payload.pop("observed_order", None)
        return stable_payload

    def _replay(self, request_id: str, payload: Mapping[str, Any]) -> dict[str, Any] | None:
        receipt = self.store.get_idempotency_receipt(request_id)
        if receipt is None:
            return None
        if receipt.payload_hash != self._payload_hash(payload):
            raise AssistIdempotencyConflict(request_id)
        return dict(receipt.summary.result_payload)

    def _checkpoint_replay(
        self,
        request_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        result = self._replay(request_id, payload)
        if result is None:
            return None
        if result.get("schema") != CHECKPOINT_RESULT_SCHEMA:
            raise AssistDomainError("assist_checkpoint_result_schema_invalid")
        guidance = result.get("interaction_guidance")
        if not isinstance(guidance, Mapping):
            raise AssistDomainError(
                "assist_checkpoint_interaction_guidance_required"
            )
        InteractionGuidance.from_dict(guidance)
        if "agent_instruction" in result:
            raise AssistDomainError(
                "assist_checkpoint_legacy_agent_instruction_forbidden"
            )
        return result

    def _replay_hook(
        self,
        request_id: str,
        payload: Mapping[str, Any],
    ) -> dict[str, Any] | None:
        return self._replay(request_id, self._hook_idempotency_payload(payload))

    def _new_explicit_task(
        self, declaration: CheckpointDeclaration, now: str
    ) -> AssistTaskAggregate:
        workspace_id = self._workspace_id(declaration)
        task_id = self._explicit_task_id(declaration)
        session_ref = _opaque(
            declaration.conversation_coverage.window_ref,
            "session",
            f"{workspace_id}:{declaration.request_id}",
        )
        window_ref = _opaque(
            declaration.conversation_coverage.window_ref,
            "window",
            f"{workspace_id}:{declaration.request_id}",
        )
        return AssistTaskAggregate.new(
            agent_name="mcp",
            session_ref=session_ref,
            window_ref=window_ref,
            workspace_id=workspace_id,
            workspace_path_fingerprint=_workspace_path_fingerprint(
                declaration.workspace_ref.workspace_path
            ),
            project_id=declaration.workspace_ref.project_id,
            now=now,
            task_id=task_id,
            task_generation=self.store.next_task_generation(task_id),
            task_phase=declaration.task_understanding.task_phase,
            intent_fingerprint=self._intent_fingerprint(declaration),
            entity_fingerprint=self._entity_fingerprint(declaration),
        )

    def _explicit_task_id(
        self, declaration: CheckpointDeclaration
    ) -> str:
        return stable_id(
            "task",
            (
                f"explicit:{declaration.request_id}:"
                f"{self._workspace_id(declaration)}:"
                f"{declaration.conversation_coverage.window_ref}"
            ),
        )

    def _new_semantic_generation(
        self,
        previous: AssistTaskAggregate,
        declaration: CheckpointDeclaration,
        now: str,
    ) -> AssistTaskAggregate:
        """Build the clean base state for an Agent-declared semantic task.

        The Agent owns this judgment because it has the complete conversation:
        ``plan`` on an already planned Ticket means a semantic task boundary;
        ``replan`` means the existing task changed course.  The base is not
        persisted on its own: the store atomically closes the previous
        generation and commits the evaluated successor under the original
        checkpoint request.
        """

        return AssistTaskAggregate.new(
            agent_name=previous.agent_name,
            session_ref=previous.session_ref,
            window_ref=previous.window_ref,
            workspace_id=previous.workspace_id,
            workspace_path_fingerprint=previous.workspace_path_fingerprint,
            project_id=(
                declaration.workspace_ref.project_id or previous.project_id
            ),
            now=now,
            task_id=previous.task_id,
            task_generation=previous.task_generation + 1,
            task_phase=declaration.task_understanding.task_phase,
            intent_fingerprint=self._intent_fingerprint(declaration),
            entity_fingerprint=self._entity_fingerprint(declaration),
        )

    @staticmethod
    def _next_pending_checkpoint(
        declaration: CheckpointDeclaration,
        decision: KernelDecision,
    ) -> str:
        no_progress = not decision.envelopes and any(
            str(item.get("reason", ""))
            in {
                "no_work_delta",
                "no_work_action_delta",
                "public_work_traversal_did_not_advance",
            }
            for item in decision.skipped
        )
        if not no_progress and any(
            item.state == "dirty"
            and isinstance(item.payload, PublicWorkPulseCursorPayload)
            and item.payload.traversal is not None
            and item.payload.traversal.state == "reading"
            for item in decision.cursors
        ):
            return "replan"
        if declaration.checkpoint_type != "verify":
            # The Agent owns completion intent because only it has the full
            # window.  A successful plan/replan must not turn the end of a
            # read-only answer into a Completion Gate.  The clean Ticket stays
            # valid for a later Agent-initiated verify with non-empty claims.
            return ""
        status = decision.verification_outcome.status
        if status == "passed":
            return ""
        if status == "blocked":
            return "replan"
        return "verify"

    @staticmethod
    def _claim_refs(
        envelope: ConsumptionEnvelope,
        binding: EvidenceBinding,
    ) -> tuple[str, ...]:
        """Return only claims this exact Envelope binds to this exact source."""

        refs: list[str] = []
        payload = envelope.payload
        claims = ()
        if isinstance(payload, EvidenceClaimsPayload):
            claims = payload.claims
        elif isinstance(payload, ProfessionalLensViewPayload):
            claims = payload.method_claims
        elif isinstance(payload, ConflictViewPayload):
            binding_selector = _canonical_json(binding.exact_selector)
            for conflict in payload.conflicts:
                for fact in (
                    conflict.current_fact,
                    conflict.authoritative_fact,
                ):
                    if (
                        fact.source_kind == "evidence_claim"
                        and fact.exact_selector is not None
                        and _canonical_json(fact.exact_selector)
                        == binding_selector
                    ):
                        refs.append(fact.evidence_claim_ref)
        for claim in claims:
            expected_ref = evidence_claim_ref(
                binding.exact_selector,
                binding.fragment_locator,
                claim.claim,
                claim.comparison_key,
                claim.semantic_value,
            )
            if expected_ref == claim.evidence_claim_ref:
                refs.append(claim.evidence_claim_ref)
        return tuple(dict.fromkeys(refs))

    @staticmethod
    def _source_reads(
        envelope: ConsumptionEnvelope,
        bindings: tuple[EvidenceBinding, ...],
        *,
        request_id: str,
        workspace_path: str,
    ) -> dict[str, dict[str, Any]]:
        if (
            envelope.freshness not in {"current", "historical"}
            or not isinstance(envelope.payload, EvidenceClaimsPayload)
        ):
            return {}
        sources: dict[str, list[EvidenceBinding]] = {}
        for binding in bindings:
            if (
                binding.binding_id not in envelope.evidence_binding_ids
                or binding.state != "valid"
                or binding.exact_selector.get("selector_version")
                != "exact_resource_selector.v1"
            ):
                continue
            for claim_ref in AssistOrchestrator._claim_refs(envelope, binding):
                sources.setdefault(claim_ref, []).append(binding)
        return {
            claim_ref: {
                "tool": "read_context_resource_tool",
                "arguments": {
                    "assist_source": {
                        "request_id": request_id,
                        "detail_ref": claim_ref,
                    },
                    "workspace_path": workspace_path,
                    "operation": "full_text",
                },
                "instruction": (
                    "需要正文或关联原文时，直接使用这些参数读取来源；"
                    "历史记录仍可读取，但不能冒充现行要求。"
                    "linked_documents 为本记录关联的文档；none_recorded 是正常的空关联。"
                    "收到本机路径后用原生文件工具读取，远端正文按返回的分页继续。"
                ),
            }
            for claim_ref, matched in sources.items()
            if len(matched) == 1
        }

    def resolve_source_read(
        self,
        source: Mapping[str, Any],
        *,
        workspace_path: str,
    ) -> dict[str, Any]:
        data = require_mapping(source, "assist_source")
        require_exact_fields(data, {"request_id", "detail_ref"}, "assist_source")
        request_id = opaque_id(data["request_id"], "request_id")
        detail_ref = opaque_id(data["detail_ref"], "detail_ref")
        receipt = self.store.get_idempotency_receipt(request_id)
        if receipt is None or receipt.aggregate_snapshot is None:
            return {"status": "not_found", "reason": "assist_source_not_found"}
        snapshot = receipt.aggregate_snapshot
        if snapshot.workspace_path_fingerprint != _workspace_path_fingerprint(
            workspace_path
        ):
            return {"status": "invalid_request", "reason": "assist_source_workspace_mismatch"}
        delivered = receipt.summary.result_payload
        if delivered.get("schema") != CHECKPOINT_RESULT_SCHEMA:
            return {"status": "not_found", "reason": "assist_source_not_found"}
        delivered_claims = [
            (envelope, claim)
            for envelope in delivered.get("consumption_envelopes", [])
            if envelope.get("payload_type") == "evidence_claims"
            and envelope.get("freshness") in {"current", "historical"}
            for claim in envelope.get("payload", {}).get("claims", [])
            if claim.get("detail_ref") == detail_ref
        ]
        claims = [claim for _envelope, claim in delivered_claims]
        matches = {
            binding.binding_id: binding
            for claim in claims
            for binding in snapshot.context_lease.bindings
            if binding.state == "valid"
            and binding.exact_selector.get("selector_version")
            == "exact_resource_selector.v1"
            and evidence_claim_ref(
                binding.exact_selector,
                binding.fragment_locator,
                claim["claim"],
                claim.get("comparison_key", ""),
                claim.get("semantic_value", ""),
            ) == detail_ref
        }
        if len(matches) != 1:
            return {"status": "not_found", "reason": "assist_source_not_found"}
        binding = next(iter(matches.values()))
        current = self.store.load_latest(snapshot.task_id)
        if (
            current is None
            or current.task_generation != snapshot.task_generation
            or current.status == "closed"
            or not any(
                item.usable
                and item.resource_id == binding.resource_id
                and item.exact_selector == binding.exact_selector
                for item in current.context_lease.bindings
            )
        ):
            return {"status": "stale", "reason": "assist_source_binding_stale"}
        return {
            "status": "ok",
            "resource_id": binding.resource_id,
            "exact_selector": dict(binding.exact_selector),
            "source_freshness": (
                "historical" if any(
                    envelope.get("freshness") == "historical"
                    for envelope, _claim in delivered_claims
                ) else "current"
            ),
            "must_not_claim": list(dict.fromkeys(
                boundary
                for envelope, _claim in delivered_claims
                for boundary in envelope.get("must_not_claim", [])
            )),
        }

    def _ledger_entries(
        self,
        aggregate: AssistTaskAggregate,
        decision: KernelDecision,
        declaration: CheckpointDeclaration,
        *,
        decision_id: str,
        committed_revision: int,
        delivered_at: str,
    ) -> tuple[LedgerEntry, ...]:
        entries: list[LedgerEntry] = []
        sequence = aggregate.ledger_watermark
        binding_by_id = {
            item.binding_id: item for item in decision.lease.bindings
        }
        for envelope in decision.envelopes:
            if not envelope_is_agent_deliverable(
                envelope, declaration
            ):
                # This persistent Lens read establishes or revalidates Mode
                # state, but the current deliverable is outside its explicit
                # output-use authorization.  It is not an Agent delivery and
                # therefore must not become a consumption Ledger entry.
                continue
            for binding_id in envelope.evidence_binding_ids:
                binding = binding_by_id[binding_id]
                refs = AssistOrchestrator._claim_refs(envelope, binding)
                if not refs:
                    refs = (
                        stable_id(
                            "claim",
                            f"{binding_id}:{binding.content_fence}:{envelope.action_delta}",
                        ),
                    )
                for claim_ref in refs:
                    sequence += 1
                    entry_id = stable_id(
                        "ledger",
                        f"{declaration.request_id}:{sequence}:{binding_id}:{claim_ref}",
                    )
                    boundaries = tuple(
                        dict.fromkeys(
                            envelope.must_not_claim
                            or ("仅在 Consumption Envelope 的适用边界内使用",)
                        )
                    )
                    entries.append(
                        LedgerEntry(
                            entry_id=entry_id,
                            ledger_sequence=sequence,
                            task_id=aggregate.task_id,
                            task_generation=aggregate.task_generation,
                            aggregate_revision=committed_revision,
                            decision_id=decision_id,
                            request_id=declaration.request_id,
                            evidence_binding_id=binding_id,
                            evidence_claim_ref=claim_ref,
                            consumption_capability=envelope.capability,
                            output_target=envelope.output_target,
                            output_use=(
                                declaration.consumption_request.output_use
                            ),
                            action_delta=envelope.action_delta,
                            usage_boundary=boundaries,
                            delivered_at=delivered_at,
                        )
                    )
        return tuple(entries)

    @staticmethod
    def _design_claim_binding_refs(
        envelope: ConsumptionEnvelope,
        bindings: tuple[EvidenceBinding, ...],
        ledger: tuple[LedgerEntry, ...],
    ) -> dict[str, tuple[str, ...]]:
        """Return only exact, current Design claim-to-Binding deliveries."""

        if (
            envelope.profile_id != _DESIGN_PROFILE_ID
            or envelope.freshness != "current"
            or not isinstance(envelope.payload, EvidenceClaimsPayload)
        ):
            return {}
        claims = {
            item.evidence_claim_ref: item
            for item in envelope.payload.claims
            if item.role == "must_follow"
        }
        if not claims:
            return {}
        binding_by_id = {item.binding_id: item for item in bindings}
        refs_by_claim: dict[str, list[str]] = {}
        for entry in ledger:
            if (
                entry.evidence_claim_ref not in claims
                or entry.evidence_binding_id not in envelope.evidence_binding_ids
            ):
                continue
            binding = binding_by_id.get(entry.evidence_binding_id)
            if (
                binding is None
                or binding.route_scope != _DESIGN_ROUTE_SCOPE
                or binding.usage_role != "must_follow"
                or binding.state != "valid"
            ):
                continue
            refs_by_claim.setdefault(entry.evidence_claim_ref, []).append(
                entry.evidence_binding_id
            )
        result: dict[str, tuple[str, ...]] = {}
        for claim_ref, values in refs_by_claim.items():
            refs = tuple(dict.fromkeys(values))
            if len(refs) != 1:
                raise AssistDomainError(
                    "assist_agent_design_claim_binding_ambiguous"
                )
            result[claim_ref] = refs
        return result

    def _validate_reported_conflict_provenance(
        self,
        declaration: CheckpointDeclaration,
        aggregate: AssistTaskAggregate,
    ) -> None:
        """Require every Agent conflict handle to be a prior Design delivery."""

        if not declaration.reported_conflicts:
            return
        requested = {
            (
                item.authoritative_binding_id,
                item.authoritative_evidence_claim_ref,
            )
            for item in declaration.reported_conflicts
        }
        binding_by_id = {
            item.binding_id: item for item in aggregate.context_lease.bindings
        }
        if any(
            (binding := binding_by_id.get(binding_id)) is None
            or binding.route_scope != _DESIGN_ROUTE_SCOPE
            or binding.usage_role != "must_follow"
            or binding.state not in {"valid", "dirty"}
            for binding_id, _claim_ref in requested
        ):
            raise AssistDomainError(
                "assist_reported_conflict_provenance_invalid"
            )
        if len({binding_id for binding_id, _claim_ref in requested}) > (
            _DESIGN_CONFLICT_MAX_BINDINGS
        ):
            raise AssistDomainError(
                "assist_reported_conflict_revalidation_budget_exceeded"
            )

        remaining = set(requested)
        after_sequence = 0
        while remaining and after_sequence < aggregate.ledger_watermark:
            page = self.store.list_ledger(
                aggregate.task_id,
                aggregate.task_generation,
                after_sequence=after_sequence,
                limit=512,
            )
            if not page:
                break
            for entry in page:
                remaining.discard(
                    (
                        entry.evidence_binding_id,
                        entry.evidence_claim_ref,
                    )
                )
            next_sequence = max(item.ledger_sequence for item in page)
            if next_sequence <= after_sequence:
                break
            after_sequence = next_sequence
        if remaining:
            raise AssistDomainError(
                "assist_reported_conflict_provenance_invalid"
            )

    @staticmethod
    def _validate_reported_conflict_delivery(
        declaration: CheckpointDeclaration,
        decision: KernelDecision,
    ) -> None:
        """Fail closed unless every accepted report was freshly revalidated."""

        if not declaration.reported_conflicts:
            return
        required = {
            (
                item.authoritative_binding_id,
                item.authoritative_evidence_claim_ref,
                item.conflict_type,
                item.conflict_key,
                item.current_fact.content_digest,
            )
            for item in declaration.reported_conflicts
        }
        delivered: set[tuple[str, str, str, str, str]] = set()
        for envelope in decision.envelopes:
            if not isinstance(envelope.payload, ConflictViewPayload):
                continue
            for binding_id in envelope.evidence_binding_ids:
                for conflict in envelope.payload.conflicts:
                    delivered.add(
                        (
                            binding_id,
                            conflict.authoritative_fact.evidence_claim_ref,
                            conflict.conflict_type,
                            conflict.conflict_key,
                            conflict.current_fact.content_digest,
                        )
                    )
        if not required.issubset(delivered):
            raise AssistDomainError(
                "assist_reported_conflict_revalidation_incomplete"
            )

    def _checkpoint_result(
        self,
        declaration: CheckpointDeclaration,
        aggregate: AssistTaskAggregate,
        decision: KernelDecision,
        notification_decision: NotificationDecision,
        *,
        decision_id: str,
        ledger: tuple[LedgerEntry, ...],
        prior_mode_instances: tuple[ModeInstance, ...],
        resume_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        # A persistent Lens may be established or revalidated while the
        # current deliverable is outside its allowed output uses.  Keep that
        # maintenance evidence inside the Kernel and out of both Agent
        # delivery and interaction guidance.  Formal verification is always
        # outside the Lens boundary by contract.
        delivery_envelopes = tuple(
            item
            for item in decision.envelopes
            if envelope_is_agent_deliverable(item, declaration)
        )
        active_delivery_modes = tuple(
            item
            for item in decision.modes
            if item.state == "active"
            and (
                not isinstance(item.payload, ProfessionalLensModePayload)
                or declaration.consumption_request.output_use
                in item.payload.allowed_uses
            )
        )
        prior_modes_by_id = {
            item.mode_instance_id: item for item in prior_mode_instances
        }
        changed_modes = tuple(
            item
            for item in decision.modes
            if prior_modes_by_id.get(item.mode_instance_id) != item
        )
        expected_states = {
            "activate": frozenset({"pending_delivery", "active", "dirty"}),
            "pause": frozenset({"paused"}),
            "close": frozenset({"closed"}),
        }
        mode_updates: list[tuple[ModeInstance, str]] = []
        for command in declaration.consumption_request.mode_commands:
            command_focus_key = _focus_key(
                declaration.consumption_request.team_method_focus.identity_value
            )
            candidates = tuple(
                item
                for item in changed_modes
                if item.mode_kind == "professional_lens"
                and isinstance(item.payload, ProfessionalLensModePayload)
                and item.payload.subject_user_id == command.subject_user_id
                and _focus_key(item.payload.focus_identity) == command_focus_key
                and item.state in expected_states[command.operation]
            )
            if len(candidates) > 1:
                raise AssistDomainError("assist_mode_update_ambiguous")
            if candidates:
                mode_updates.append((candidates[0], command.operation))
        delivery_decision = replace(
            decision,
            envelopes=delivery_envelopes,
            modes=active_delivery_modes,
        )
        completion_required = bool(aggregate.pending_checkpoint)
        next_nonce = self._directive_nonce(
            aggregate.task_id,
            aggregate.task_generation,
            aggregate.task_revision,
        )
        has_public_work_continuation = any(
            item.state == "dirty"
            and isinstance(item.payload, PublicWorkPulseCursorPayload)
            and item.payload.traversal is not None
            and item.payload.traversal.state == "reading"
            for item in decision.cursors
        )
        public_work_traversal = next(
            (
                item.payload.traversal
                for item in decision.cursors
                if item.state == "dirty"
                and isinstance(item.payload, PublicWorkPulseCursorPayload)
                and item.payload.traversal is not None
                and item.payload.traversal.state == "reading"
            ),
            None,
        )
        has_verification_continuation = bool(
            aggregate.pending_checkpoint == "verify"
            and any(
                isinstance(
                    item.payload, VerificationSweepCursorPayload
                )
                and item.state != "closed"
                and not item.payload.complete
                for item in decision.cursors
            )
        )
        interaction_guidance = InteractionGuidanceComposer.compose(
            declaration,
            delivery_decision,
            notification_decision,
            resume_context=resume_context,
            has_public_work_continuation=has_public_work_continuation,
            has_verification_continuation=has_verification_continuation,
        )
        return {
            "schema": CHECKPOINT_RESULT_SCHEMA,
            "status": "ok",
            "decision_id": decision_id,
            "task_id": aggregate.task_id,
            "task_generation": aggregate.task_generation,
            "task_revision": aggregate.task_revision,
            "checkpoint_type": declaration.checkpoint_type,
            "lease_status": decision.lease_status,
            "intervention": decision.intervention.intervention,
            "notification_decision": notification_decision.to_dict(),
            "interaction_guidance": interaction_guidance.to_dict(),
            "consumption_envelopes": [
                project_consumption_envelope(
                    item,
                    claim_binding_refs=self._design_claim_binding_refs(
                        item,
                        decision.lease.bindings,
                        ledger,
                    ),
                    source_reads=self._source_reads(
                        item,
                        decision.lease.bindings,
                        request_id=declaration.request_id,
                        workspace_path=declaration.workspace_ref.workspace_path,
                    ),
                )
                for item in delivery_envelopes
            ],
            "active_modes": [
                project_active_mode(item)
                for item in active_delivery_modes
            ],
            "mode_updates": [
                project_mode_update(
                    item,
                    operation=operation,
                    output_use=(
                        declaration.consumption_request.output_use
                    ),
                )
                for item, operation in mode_updates
            ],
            "recheck_conditions": list(decision.recheck_conditions),
            "completion_check_required": completion_required,
            "verification_outcome": decision.verification_outcome.to_dict(),
            "conflicts": project_agent_diagnostics(decision.conflicts),
            "skipped": project_agent_diagnostics(decision.skipped),
            "query_statuses": list(decision.query_statuses),
            "resume_context": (
                None if resume_context is None else dict(resume_context)
            ),
            "next_checkpoint_directive": (
                {
                    "schema": CHECKPOINT_DIRECTIVE_SCHEMA,
                    "directive_nonce": next_nonce,
                    "checkpoint_required": True,
                    "checkpoint_type": aggregate.pending_checkpoint,
                    "reason": (
                        "public_work_match_traversal_pending"
                        if has_public_work_continuation
                        else "verification_continuation_pending"
                        if has_verification_continuation
                        else "semantic_checkpoint_required"
                    ),
                    "progress": (
                        {
                            "delivered_items": (
                                public_work_traversal.delivered_item_count
                            ),
                            "total_items": public_work_traversal.total_items,
                        }
                        if public_work_traversal is not None
                        else {}
                    ),
                    "agent_instruction": (
                        (
                            "Route 4 权威工作视图尚未读完；Sidecar 已保存原查询、"
                            "快照与读取位置。立即使用新 Ticket 调用 "
                            "assist_checkpoint_tool 并传 checkpoint_type=replan；"
                            "不要重述、改写或重新推导查询。"
                            "结果须结合完整窗口遵守 interaction_guidance，不得"
                            "原样转发 payload。"
                        )
                        if has_public_work_continuation
                        else (
                            "权威证据全集尚未完成；立即携带新 "
                            "assist_ticket Ticket/nonce 再次调用 "
                            "assist_checkpoint_tool，并继续传入 "
                            "checkpoint_type=verify。结果须结合完整窗口遵守 "
                            "interaction_guidance，不得原样转发 payload。"
                        )
                        if has_verification_continuation
                        else CHECKPOINT_INSTRUCTIONS[aggregate.pending_checkpoint]
                    ),
                }
                if aggregate.pending_checkpoint
                else {}
            ),
            "assist_ticket": aggregate.ticket(
                directive_nonce=next_nonce,
                checkpoint_required=completion_required,
            ).to_dict(),
        }

    def _resume_receipt(
        self,
        declaration: CheckpointDeclaration,
        aggregate: AssistTaskAggregate,
        decision: KernelDecision,
        *,
        aggregate_revision: int,
        created_at: str,
        prior: ResumeReceipt | None = None,
    ) -> ResumeReceipt:
        descriptions = tuple(
            str(item.get("description") or item.get("type") or "")[:512]
            for item in decision.recheck_conditions
            if str(item.get("description") or item.get("type") or "")
        )
        verification_passed = (
            declaration.checkpoint_type == "verify"
            and decision.verification_outcome.status == "passed"
        )
        prior_completed = prior.completed_items if prior is not None else ()
        completed_items = prior_completed
        if verification_passed:
            completed_items = tuple(
                dict.fromkeys((*prior_completed, *declaration.completion_claims))
            )
        if declaration.checkpoint_type == "verify":
            remaining_items = (
                ()
                if verification_passed
                else tuple(
                    dict.fromkeys(
                        (
                            *(
                                f"待复核完成声明：{item}"
                                for item in declaration.completion_claims
                            ),
                            *declaration.planned_actions,
                        )
                    )
                )
            )
            verification_summary = (
                decision.verification_outcome.status
                + ":"
                + ",".join(decision.verification_outcome.reasons)
            )
        else:
            remaining_items = declaration.planned_actions
            verification_summary = (
                prior.verification_summary if prior is not None else ""
            )
        def receipt_item(item: Any) -> str:
            return str(item).strip()[:1000]
        completed_items = tuple(
            item
            for item in dict.fromkeys(
                receipt_item(item) for item in completed_items
            )
            if item
        )[:128]
        remaining_items = tuple(
            item
            for item in dict.fromkeys(
                receipt_item(item) for item in remaining_items
            )
            if item
        )[:128]
        blockers = list(declaration.uncertainties)
        if (
            declaration.checkpoint_type == "verify"
            and not verification_passed
        ):
            blockers.extend(
                f"verification:{item}"
                for item in decision.verification_outcome.reasons
            )
        return ResumeReceipt(
            receipt_id=stable_id(
                "resume",
                f"{declaration.request_id}:{aggregate.task_id}:{aggregate_revision}",
            ),
            task_id=aggregate.task_id,
            task_generation=aggregate.task_generation,
            aggregate_revision=aggregate_revision,
            goal_summary=declaration.task_understanding.goal[:2000],
            task_phase=declaration.task_understanding.task_phase,
            workspace_id=aggregate.workspace_id,
            branch_ref=(prior.branch_ref if prior is not None else ""),
            head_ref=(prior.head_ref if prior is not None else ""),
            modified_files=tuple(
                dict.fromkeys(
                    (
                        *(prior.modified_files if prior is not None else ()),
                        *declaration.task_understanding.files,
                    )
                )
            )[:256],
            completed_items=completed_items,
            remaining_items=remaining_items,
            verification_summary=verification_summary[:4000],
            exact_selectors=tuple(
                dict(item.exact_selector)
                for item in decision.lease.bindings
                if item.state in {"valid", "dirty"}
            )[:256],
            mode_instance_ids=tuple(
                item.mode_instance_id
                for item in decision.modes
                if item.state
                in {"pending_delivery", "active", "dirty", "paused"}
            ),
            application_cursor_ids=tuple(
                item.cursor_id
                for item in decision.cursors
                if item.state in {"active", "dirty", "paused"}
            ),
            blockers=tuple(
                item
                for item in dict.fromkeys(receipt_item(item) for item in blockers)
                if item
            )[:64],
            next_steps=tuple(
                item
                for item in dict.fromkeys(
                    receipt_item(item)
                    for item in (() if verification_passed else remaining_items)
                )
                if item
            )[:64],
            recheck_conditions=descriptions,
            pinned=False,
            expires_at=_expires_at(created_at),
            created_at=created_at,
        )

    def _latest_resume_receipt(
        self, aggregate: AssistTaskAggregate
    ) -> ResumeReceipt | None:
        values = self.store.list_task_receipts(
            aggregate.task_id,
            aggregate.task_generation,
            receipt_kind="resume",
        )
        return next(
            (
                item
                for item in reversed(values)
                if isinstance(item, ResumeReceipt)
            ),
            None,
        )

    def _record_checkpoint_decision(
        self,
        declaration: CheckpointDeclaration,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        receipt = self.store.record_decision(
            DecisionRequest(
                request_id=declaration.request_id,
                operation=declaration.checkpoint_type,
                idempotency_payload=declaration.to_dict(),
            ),
            summary=MutationSummary(
                outcome=str(result.get("reason") or result.get("status")),
                result_payload=dict(result),
            ),
            created_at=self.clock(),
        )
        return dict(receipt.summary.result_payload)

    def checkpoint(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Run authoritative checkpoint reads under a task-striped guard."""

        try:
            declaration = CheckpointDeclaration.from_dict(payload)
            raw_payload = declaration.to_dict()
            replay = self._checkpoint_replay(
                declaration.request_id, raw_payload
            )
            if replay is not None:
                return replay
            semantic_admission = declaration.semantic_admission
            if semantic_admission.hard_veto:
                result = checkpoint_terminal_result(
                    "no_op",
                    "assist_user_policy_veto",
                    semantic_admission=semantic_admission.to_dict(),
                    completion_check_required=False,
                    next_checkpoint_directive={},
                    consumption_envelopes=[],
                )
                return self._record_checkpoint_decision(
                    declaration, result
                )
            if (
                declaration.checkpoint_type == "plan"
                and not declaration.task_id
                and not semantic_admission.context_dependencies
            ):
                result = checkpoint_terminal_result(
                    "no_op",
                    "assist_semantic_context_not_needed",
                    semantic_admission=semantic_admission.to_dict(),
                    completion_check_required=False,
                    next_checkpoint_directive={},
                    consumption_envelopes=[],
                )
                return self._record_checkpoint_decision(
                    declaration, result
                )
            task_id = declaration.task_id or self._explicit_task_id(
                declaration
            )
            guard_stack = ExitStack()
            try:
                guard_stack.enter_context(
                    self.store.checkpoint_guard(
                        task_id,
                        timeout_seconds=(
                            self.checkpoint_guard_timeout_seconds
                        ),
                    )
                )
            except TimeoutError:
                guard_stack.close()
                return self._checkpoint_guard_timeout_result(
                    declaration,
                    raw_payload,
                    task_id=task_id,
                )
            with guard_stack:
                # Repeat replay, aggregate revision, and directive nonce
                # checks only after ownership.  No Exact Read occurs before
                # these guarded checks complete.
                return self._checkpoint_guarded(payload)
        except AssistIdempotencyConflict:
            return checkpoint_terminal_result(
                "conflict", "assist_request_id_payload_conflict"
            )
        except (AssistDomainError, ValueError, TypeError) as exc:
            return checkpoint_terminal_result(
                "invalid_request", str(exc)
            )

    def _checkpoint_guarded(
        self, payload: Mapping[str, Any]
    ) -> dict[str, Any]:
        try:
            declaration = CheckpointDeclaration.from_dict(payload)
            supplied_task_identity = bool(declaration.task_id)
            raw_payload = declaration.to_dict()
            replay = self._checkpoint_replay(
                declaration.request_id, raw_payload
            )
            if replay is not None:
                return replay
            now = self.clock()
            creation_base: AssistTaskAggregate | None = None
            generation_base: AssistTaskAggregate | None = None
            previous_generation_revision = 0
            if declaration.task_id:
                aggregate = self.store.load(
                    declaration.task_id, declaration.task_generation
                )
                if aggregate is None:
                    return checkpoint_terminal_result(
                        "not_found",
                        "assist_task_not_found",
                        task_id=declaration.task_id,
                        task_generation=declaration.task_generation,
                    )
                if aggregate.status == "closed":
                    latest = self.store.load_latest(aggregate.task_id)
                    if (
                        latest is not None
                        and latest.task_generation
                        != aggregate.task_generation
                    ):
                        return self._stale_result(latest)
                    return checkpoint_terminal_result(
                        "closed",
                        "assist_task_closed",
                        task_id=aggregate.task_id,
                        task_generation=aggregate.task_generation,
                        task_revision=aggregate.task_revision,
                        assist_ticket=aggregate.ticket(
                            directive_nonce=self._directive_nonce(
                                aggregate.task_id,
                                aggregate.task_generation,
                                aggregate.task_revision,
                            ),
                            checkpoint_required=False,
                        ).to_dict(),
                    )
            else:
                creation_base = self._new_explicit_task(declaration, now)
                aggregate = creation_base
                declaration = replace(
                    declaration,
                    task_id=aggregate.task_id,
                    task_generation=aggregate.task_generation,
                    expected_task_revision=aggregate.task_revision,
                    directive_nonce=self._directive_nonce(
                        aggregate.task_id,
                        aggregate.task_generation,
                        aggregate.task_revision,
                    ),
                )
            if (
                _workspace_path_fingerprint(
                    declaration.workspace_ref.workspace_path
                )
                != aggregate.workspace_path_fingerprint
            ):
                raise AssistDomainError("assist_workspace_path_mismatch")
            if (
                declaration.workspace_ref.workspace_id
                and declaration.workspace_ref.workspace_id
                != aggregate.workspace_id
            ):
                raise AssistDomainError("assist_workspace_id_mismatch")
            if (
                aggregate.project_id
                and declaration.workspace_ref.project_id
                and declaration.workspace_ref.project_id
                != aggregate.project_id
            ):
                raise AssistDomainError("assist_project_id_mismatch")
            # The Hook-issued Ticket intentionally stays minimal and does not
            # ask the Agent to reconstruct Sidecar-owned opaque identities.
            # conversation_coverage describes memory completeness; the
            # Aggregate is authoritative for the bound window.  Canonicalize
            # it here so same-window echo suppression cannot be bypassed by an
            # empty, guessed, or raw host window id from the Agent.
            declaration = replace(
                declaration,
                workspace_ref=replace(
                    declaration.workspace_ref,
                    workspace_id=aggregate.workspace_id,
                    project_id=(
                        aggregate.project_id
                        or declaration.workspace_ref.project_id
                    ),
                ),
                conversation_coverage=replace(
                    declaration.conversation_coverage,
                    window_ref=aggregate.window_ref,
                ),
            )
            if declaration.expected_task_revision != aggregate.task_revision:
                latest = self.store.load_latest(aggregate.task_id)
                return self._stale_result(latest or aggregate)
            expected_nonce = self._directive_nonce(
                aggregate.task_id,
                aggregate.task_generation,
                aggregate.task_revision,
            )
            if (
                supplied_task_identity
                and declaration.directive_nonce != expected_nonce
            ):
                return checkpoint_terminal_result(
                    "invalid_request",
                    "assist_directive_nonce_mismatch",
                    assist_ticket=aggregate.ticket(
                        directive_nonce=expected_nonce,
                        checkpoint_required=bool(
                            aggregate.pending_checkpoint
                        ),
                    ).to_dict(),
                )
            if (
                aggregate.pending_checkpoint == "plan"
                and declaration.checkpoint_type != "plan"
            ):
                raise AssistDomainError("assist_plan_checkpoint_required")
            if (
                declaration.checkpoint_type == "verify"
                and aggregate.pending_checkpoint not in {"", "verify"}
            ):
                raise AssistDomainError("assist_verify_checkpoint_not_pending")
            if (
                supplied_task_identity
                and declaration.checkpoint_type == "plan"
                and aggregate.intent_fingerprint
            ):
                previous_generation_revision = aggregate.task_revision
                generation_base = self._new_semantic_generation(
                    aggregate,
                    declaration,
                    now,
                )
                aggregate = generation_base
                declaration = replace(
                    declaration,
                    task_generation=aggregate.task_generation,
                    expected_task_revision=aggregate.task_revision,
                    directive_nonce=self._directive_nonce(
                        aggregate.task_id,
                        aggregate.task_generation,
                        aggregate.task_revision,
                    ),
                    conversation_coverage=replace(
                        declaration.conversation_coverage,
                        window_ref=aggregate.window_ref,
                    ),
                )
            prior_resume = (
                None
                if creation_base is not None or generation_base is not None
                else self._latest_resume_receipt(aggregate)
            )
            resume_context = (
                build_resume_context(
                    prior_resume,
                    aggregate,
                    context_kind="resume",
                )
                if prior_resume is not None
                and aggregate.status == "resumable"
                and declaration.checkpoint_type in {"plan", "replan"}
                else None
            )
            self._validate_reported_conflict_provenance(
                declaration,
                aggregate,
            )
            decision = self.kernel.evaluate(declaration, aggregate)
            self._validate_reported_conflict_delivery(
                declaration,
                decision,
            )
            notification_decision, next_attention_policy = (
                self.notification_policy.decide(
                    decision,
                    aggregate.attention_policy,
                    observed_at=now,
                )
            )
            next_pending_checkpoint = self._next_pending_checkpoint(
                declaration, decision
            )
            committed_revision = aggregate.task_revision + 1
            decision_id = stable_id(
                "decision",
                f"{declaration.request_id}:{aggregate.task_id}:{committed_revision}",
            )
            ledger = self._ledger_entries(
                aggregate,
                decision,
                declaration,
                decision_id=decision_id,
                committed_revision=committed_revision,
                delivered_at=now,
            )
            updated = aggregate.evolve(
                updated_at=now,
                task_phase=declaration.task_understanding.task_phase,
                intent_fingerprint=self._intent_fingerprint(declaration),
                entity_fingerprint=self._entity_fingerprint(declaration),
                project_id=(
                    declaration.workspace_ref.project_id or aggregate.project_id
                ),
                context_lease=decision.lease,
                mode_instances=decision.modes,
                application_cursors=decision.cursors,
                attention_policy=next_attention_policy,
                ledger_watermark=aggregate.ledger_watermark + len(ledger),
                pending_checkpoint=next_pending_checkpoint,
                status="active",
            )
            result_payload = self._checkpoint_result(
                declaration,
                updated,
                decision,
                notification_decision,
                decision_id=decision_id,
                ledger=ledger,
                prior_mode_instances=aggregate.mode_instances,
                resume_context=resume_context,
            )
            resume = self._resume_receipt(
                declaration,
                updated,
                decision,
                aggregate_revision=committed_revision,
                created_at=now,
                prior=prior_resume,
            )
            receipts: list[Any] = [resume]
            if declaration.checkpoint_type == "verify":
                receipts.append(
                    UsageReceipt(
                        receipt_id=stable_id(
                            "usage",
                            f"{declaration.request_id}:{aggregate.task_id}:{committed_revision}",
                        ),
                        task_id=aggregate.task_id,
                        task_generation=aggregate.task_generation,
                        aggregate_revision=committed_revision,
                        evidence_claim_refs=tuple(
                            dict.fromkeys(item.evidence_claim_ref for item in ledger)
                        ),
                        consumption_capabilities=tuple(
                            dict.fromkeys(item.consumption_capability for item in ledger)
                        ),
                        output_targets=tuple(
                            dict.fromkeys(item.output_target for item in ledger)
                        ),
                        output_uses=tuple(
                            dict.fromkeys(item.output_use for item in ledger)
                        ),
                        mode_instance_ids=resume.mode_instance_ids,
                        application_cursor_ids=resume.application_cursor_ids,
                        verification_outcome=decision.verification_outcome,
                        verification_summary=(
                            decision.verification_outcome.status
                            + ":"
                            + ",".join(
                                decision.verification_outcome.reasons
                            )
                        ),
                        created_at=now,
                    )
                )
            mutation = MutationRequest(
                request_id=declaration.request_id,
                operation=declaration.checkpoint_type,
                task_id=aggregate.task_id,
                task_generation=aggregate.task_generation,
                expected_task_revision=(
                    0
                    if creation_base is not None
                    else (
                        previous_generation_revision
                        if generation_base is not None
                        else aggregate.task_revision
                    )
                ),
                idempotency_payload=raw_payload,
            )
            summary = MutationSummary(
                outcome=(
                    result_payload["intervention"]
                    + ":"
                    + notification_decision.delivery
                ),
                binding_ids=tuple(
                    item.binding_id for item in decision.new_bindings
                ),
                mode_instance_ids=tuple(
                    item.mode_instance_id for item in decision.modes
                ),
                application_cursor_ids=tuple(
                    item.cursor_id for item in decision.cursors
                ),
                ledger_entry_ids=tuple(item.entry_id for item in ledger),
                task_receipt_ids=tuple(item.receipt_id for item in receipts),
                result_payload=result_payload,
            )
            commit = (
                self.store.create(
                    creation_base,
                    updated,
                    mutation,
                    ledger_entries=ledger,
                    task_receipts=tuple(receipts),
                    summary=summary,
                )
                if creation_base is not None
                else (
                    self.store.start_generation(
                        generation_base,
                        updated,
                        mutation,
                        ledger_entries=ledger,
                        task_receipts=tuple(receipts),
                        summary=summary,
                    )
                    if generation_base is not None
                    else self.store.commit(
                        updated,
                        mutation,
                        ledger_entries=ledger,
                        task_receipts=tuple(receipts),
                        summary=summary,
                    )
                )
            )
            return dict(commit.receipt.summary.result_payload)
        except AssistRevisionConflict as exc:
            current = self.store.load_latest(exc.task_id)
            return (
                self._stale_result(current)
                if current is not None
                else checkpoint_terminal_result(
                    "stale", "assist_task_revision_conflict"
                )
            )
        except AssistIdempotencyConflict:
            return checkpoint_terminal_result(
                "conflict", "assist_request_id_payload_conflict"
            )
        except (AssistDomainError, ValueError, TypeError) as exc:
            return checkpoint_terminal_result(
                "invalid_request", str(exc)
            )

    def control_attention(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        """Apply one explicit task-local notification control with CAS.

        The command carries only an opaque evidence reference to the user's
        request.  It never stores prompt text and never changes Route data,
        permissions, source authority, or public-project business state.
        """

        try:
            command = TaskAttentionCommand.from_dict(payload)
            raw_payload = command.to_dict()
            replay = self._replay(command.request_id, raw_payload)
            if replay is not None:
                return replay
            aggregate = self.store.load(
                command.task_id,
                command.task_generation,
            )
            if aggregate is None:
                return {
                    "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                    "status": "not_found",
                    "reason": "assist_task_not_found",
                    "task_id": command.task_id,
                    "task_generation": command.task_generation,
                }
            if aggregate.status == "closed":
                return {
                    "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                    "status": "closed",
                    "reason": "assist_task_closed",
                    "task_id": aggregate.task_id,
                    "task_generation": aggregate.task_generation,
                    "task_revision": aggregate.task_revision,
                }
            if command.expected_task_revision != aggregate.task_revision:
                latest = self.store.load_latest(aggregate.task_id)
                return self._attention_control_stale(latest or aggregate)
            expected_nonce = self._directive_nonce(
                aggregate.task_id,
                aggregate.task_generation,
                aggregate.task_revision,
            )
            if command.directive_nonce != expected_nonce:
                return {
                    "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                    "status": "invalid_request",
                    "reason": "assist_directive_nonce_mismatch",
                    "assist_ticket": aggregate.ticket(
                        directive_nonce=expected_nonce,
                        checkpoint_required=bool(aggregate.pending_checkpoint),
                    ).to_dict(),
                }
            now = self.clock()
            next_policy = command.apply(
                aggregate.attention_policy,
                changed_at=now,
            )
            changed = next_policy != aggregate.attention_policy
            updated = (
                aggregate.evolve(
                    updated_at=now,
                    attention_policy=next_policy,
                )
                if changed
                else aggregate
            )
            nonce = self._directive_nonce(
                updated.task_id,
                updated.task_generation,
                updated.task_revision,
            )
            result = {
                "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                "status": "ok" if changed else "no_op",
                "reason": (
                    "attention_policy_updated"
                    if changed
                    else "attention_policy_unchanged"
                ),
                "task_id": updated.task_id,
                "task_generation": updated.task_generation,
                "task_revision": updated.task_revision,
                "attention_policy": updated.attention_policy.to_dict(),
                "assist_ticket": updated.ticket(
                    directive_nonce=nonce,
                    checkpoint_required=bool(updated.pending_checkpoint),
                ).to_dict(),
            }
            mutation = MutationRequest(
                request_id=command.request_id,
                operation="control_attention",
                task_id=aggregate.task_id,
                task_generation=aggregate.task_generation,
                expected_task_revision=aggregate.task_revision,
                idempotency_payload=raw_payload,
            )
            summary = MutationSummary(
                outcome=result["status"],
                result_payload=result,
            )
            committed = (
                self.store.commit(
                    updated,
                    mutation,
                    summary=summary,
                )
                if changed
                else self.store.record_observation(
                    aggregate,
                    mutation,
                    summary=summary,
                )
            )
            return dict(committed.receipt.summary.result_payload)
        except AssistRevisionConflict as exc:
            current = self.store.load_latest(exc.task_id)
            return (
                self._attention_control_stale(current)
                if current is not None
                else {
                    "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                    "status": "stale",
                    "reason": "assist_task_revision_conflict",
                }
            )
        except AssistIdempotencyConflict:
            return {
                "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                "status": "conflict",
                "reason": "assist_request_id_payload_conflict",
            }
        except (AssistDomainError, ValueError, TypeError) as exc:
            return {
                "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
                "status": "invalid_request",
                "reason": str(exc),
            }

    def _attention_control_stale(
        self,
        aggregate: AssistTaskAggregate,
    ) -> dict[str, Any]:
        aggregate = self.store.load_latest(aggregate.task_id) or aggregate
        nonce = self._directive_nonce(
            aggregate.task_id,
            aggregate.task_generation,
            aggregate.task_revision,
        )
        return {
            "schema": ATTENTION_CONTROL_RESULT_SCHEMA,
            "status": "stale",
            "reason": "assist_task_revision_conflict",
            "task_id": aggregate.task_id,
            "task_generation": aggregate.task_generation,
            "task_revision": aggregate.task_revision,
            "attention_policy": aggregate.attention_policy.to_dict(),
            "assist_ticket": aggregate.ticket(
                directive_nonce=nonce,
                checkpoint_required=bool(aggregate.pending_checkpoint),
            ).to_dict(),
        }

    def _checkpoint_guard_timeout_result(
        self,
        declaration: CheckpointDeclaration,
        raw_payload: Mapping[str, Any],
        *,
        task_id: str,
    ) -> dict[str, Any]:
        """Reconcile durable state after a live guard owner outlasts budget."""

        replay = self._checkpoint_replay(
            declaration.request_id, raw_payload
        )
        if replay is not None:
            return replay
        latest = self.store.load_latest(task_id)
        # The owner may have committed between the first receipt lookup and
        # the aggregate read.  Prefer its exact receipt over a stale response.
        replay = self._checkpoint_replay(
            declaration.request_id, raw_payload
        )
        if replay is not None:
            return replay
        if latest is not None and (
            not declaration.task_id
            or latest.task_generation != declaration.task_generation
            or latest.task_revision != declaration.expected_task_revision
        ):
            return self._stale_result(latest)
        if latest is not None:
            ticket = latest.ticket(
                directive_nonce=self._directive_nonce(
                    latest.task_id,
                    latest.task_generation,
                    latest.task_revision,
                ),
                checkpoint_required=bool(latest.pending_checkpoint),
            )
            task_generation = latest.task_generation
            task_revision = latest.task_revision
        else:
            return checkpoint_terminal_result(
                "conflict",
                "assist_checkpoint_evaluation_busy",
                retry_same_request=True,
            )
        return checkpoint_terminal_result(
            "conflict",
            "assist_checkpoint_evaluation_busy",
            task_id=task_id,
            task_generation=task_generation,
            task_revision=task_revision,
            assist_ticket=ticket.to_dict(),
            retry_same_request=True,
        )

    def _stale_result(
        self, aggregate: AssistTaskAggregate
    ) -> dict[str, Any]:
        aggregate = self.store.load_latest(aggregate.task_id) or aggregate
        nonce = self._directive_nonce(
            aggregate.task_id,
            aggregate.task_generation,
            aggregate.task_revision,
        )
        return checkpoint_terminal_result(
            "stale",
            "assist_task_revision_conflict",
            task_id=aggregate.task_id,
            task_generation=aggregate.task_generation,
            task_revision=aggregate.task_revision,
            assist_ticket=aggregate.ticket(
                directive_nonce=nonce,
                checkpoint_required=bool(aggregate.pending_checkpoint),
            ).to_dict(),
            fields_to_redeclare=[
                "task_understanding",
                "planned_actions",
                "known_evidence",
                "context_needs",
                "consumption_request",
            ],
        )

    def _resolve_hook_task(self, payload: Mapping[str, Any]) -> tuple[str, bool]:
        agent_name = str(payload.get("agent_name") or "unknown-agent")
        session_ref = str(payload.get("session_ref") or "")
        window_ref = str(payload.get("window_ref") or "")
        host_task_ref = str(payload.get("host_task_ref") or "").strip()
        workspace_fingerprint = _workspace_path_fingerprint(
            str(payload.get("workspace_path") or "")
        )
        fallback_session = stable_id("session", f"{agent_name}:unknown")
        fallback_window = stable_id("window", f"{agent_name}:default")
        conversation_identity_available = not (
            session_ref == fallback_session and window_ref == fallback_window
        )
        conversation_task_id = stable_id(
            "task",
            "host-conversation:"
            + ":".join(
                (
                    agent_name,
                    session_ref,
                    window_ref,
                    workspace_fingerprint,
                )
            ),
        )
        if host_task_ref:
            bound_task_id = self.store.resolve_host_task_alias(
                agent_name=agent_name,
                host_task_ref=host_task_ref,
                workspace_path_fingerprint=workspace_fingerprint,
            )
            if bound_task_id:
                return bound_task_id, False
            # Preserve correlation when later lifecycle events omit the
            # optional Host task field.  First-event creation and alias bind
            # are serialized by the matching identity-lock stripe so two concurrent
            # conversation variants cannot leave an unbound Aggregate.
            return (
                conversation_task_id
                if conversation_identity_available
                else stable_id(
                    "task", f"host-alias:{agent_name}:{host_task_ref}"
                ),
                True,
            )
        return conversation_task_id, False

    def _hook_task_id(self, payload: Mapping[str, Any]) -> str:
        return self._resolve_hook_task(payload)[0]

    @staticmethod
    def _assert_hook_scope(
        aggregate: AssistTaskAggregate,
        data: Mapping[str, Any],
    ) -> None:
        if aggregate.agent_name != str(data["agent_name"]):
            raise AssistDomainError("assist_hook_agent_binding_mismatch")
        if aggregate.workspace_id != str(data["workspace_id"]):
            raise AssistDomainError("assist_hook_workspace_binding_mismatch")
        if aggregate.workspace_path_fingerprint != _workspace_path_fingerprint(
            str(data["workspace_path"])
        ):
            raise AssistDomainError("assist_hook_workspace_path_binding_mismatch")

    def _bind_host_task_alias(
        self,
        data: Mapping[str, Any],
        aggregate: AssistTaskAggregate,
        *,
        now: str,
        binding_required: bool,
    ) -> None:
        host_task_ref = str(data.get("host_task_ref") or "").strip()
        if not host_task_ref or not binding_required:
            return
        self.store.bind_host_task_alias(
            agent_name=str(data["agent_name"]),
            host_task_ref=host_task_ref,
            workspace_path_fingerprint=aggregate.workspace_path_fingerprint,
            task_id=aggregate.task_id,
            now=now,
        )

    @staticmethod
    def _validate_hook_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, Mapping):
            raise AssistDomainError("assist_hook_event_object_required")
        data = dict(payload)
        required = {
            "schema",
            "request_id",
            "conversation_identity_reliable",
            "agent_name",
            "native_hook_event",
            "lifecycle",
            "workspace_path",
            "workspace_id",
            "observed_order",
            "session_ref",
            "window_ref",
            "host_task_ref",
            "conversation_cursor_ref",
            "event",
            "capability_report",
        }
        if set(data) != required:
            unknown = sorted(set(data).difference(required))
            missing = sorted(required.difference(data))
            reason = "assist_hook_event_unknown_fields:" + ",".join(unknown) if unknown else "assist_hook_event_required_fields_missing:" + ",".join(missing)
            raise AssistDomainError(reason)
        if data["schema"] != HOOK_EVENT_SCHEMA:
            raise AssistDomainError("assist_hook_event_schema_invalid")
        if not isinstance(data["event"], Mapping) or not isinstance(
            data["capability_report"], Mapping
        ):
            raise AssistDomainError("assist_hook_event_nested_object_required")
        if not isinstance(data["conversation_identity_reliable"], bool):
            raise AssistDomainError(
                "assist_conversation_identity_reliable_boolean_required"
            )
        if not isinstance(data["workspace_id"], str):
            raise AssistDomainError("assist_workspace_id_string_required")
        if (
            isinstance(data["observed_order"], bool)
            or not isinstance(data["observed_order"], int)
            or int(data["observed_order"]) <= 0
        ):
            raise AssistDomainError(
                "assist_hook_observed_order_positive_integer_required"
            )
        if data["conversation_identity_reliable"]:
            fallback_session = stable_id(
                "session", f"{data['agent_name']}:unknown"
            )
            fallback_window = stable_id(
                "window", f"{data['agent_name']}:default"
            )
            if (
                not str(data["host_task_ref"]).strip()
                and str(data["session_ref"]) == fallback_session
                and str(data["window_ref"]) == fallback_window
            ):
                raise AssistDomainError(
                    "assist_conversation_identity_reliability_inconsistent"
                )
        return data

    def _record_hook_observation(
        self,
        aggregate: AssistTaskAggregate,
        data: Mapping[str, Any],
        *,
        operation: str,
        outcome: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        committed = self.store.record_observation(
            aggregate,
            MutationRequest(
                request_id=str(data["request_id"]),
                operation=operation,
                task_id=aggregate.task_id,
                task_generation=aggregate.task_generation,
                expected_task_revision=aggregate.task_revision,
                idempotency_payload=self._hook_idempotency_payload(data),
                observed_order=int(data["observed_order"]),
            ),
            summary=MutationSummary(
                outcome=outcome,
                result_payload=dict(result),
            ),
        )
        return dict(committed.receipt.summary.result_payload)

    def _record_hook_decision(
        self,
        data: Mapping[str, Any],
        *,
        operation: str,
        outcome: str,
        result: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Linearize an externally retryable Hook result without an Aggregate."""

        receipt = self.store.record_decision(
            DecisionRequest(
                request_id=str(data["request_id"]),
                operation=operation,
                idempotency_payload=self._hook_idempotency_payload(data),
            ),
            summary=MutationSummary(
                outcome=outcome,
                result_payload=dict(result),
            ),
            created_at=self.clock(),
        )
        return dict(receipt.summary.result_payload)

    def hook_turn_start(
        self,
        payload: Mapping[str, Any],
        *,
        _retry_on_conflict: bool = True,
    ) -> dict[str, Any]:
        with self._hook_identity_lock_for(payload):
            return self._hook_turn_start_locked(
                payload,
                _retry_on_conflict=_retry_on_conflict,
            )

    def _hook_turn_start_locked(
        self,
        payload: Mapping[str, Any],
        *,
        _retry_on_conflict: bool = True,
    ) -> dict[str, Any]:
        try:
            data = self._validate_hook_payload(payload)
            replay = self._replay_hook(str(data["request_id"]), data)
            if replay is not None:
                return replay
            if not str(data["workspace_id"]).strip():
                return self._record_hook_decision(
                    data,
                    operation="turn_start",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_workspace_not_enabled",
                    },
                )
            if not data["conversation_identity_reliable"]:
                return self._record_hook_decision(
                    data,
                    operation="turn_start",
                    outcome="explicit_checkpoint_required",
                    result={
                        "status": "explicit_checkpoint_required",
                        "reason": "assist_conversation_identity_unreliable",
                        "agent_instruction": (
                            "当前 Host 无法提供可关联的会话身份；如任务需要共享上下文，"
                            "请直接调用 assist_checkpoint_tool 建立显式任务。"
                        ),
                        "capability_report": dict(data["capability_report"]),
                    },
                )
            now = self.clock()
            task_id, binding_required = self._resolve_hook_task(data)
            current = self.store.load_latest(task_id)
            if current is not None:
                self._assert_hook_scope(current, data)
                self._bind_host_task_alias(
                    data,
                    current,
                    now=current.updated_at,
                    binding_required=binding_required,
                )
            if current is None or current.status == "closed":
                generation = (
                    self.store.next_task_generation(task_id)
                    if current is None
                    else current.task_generation + 1
                )
                workspace_id = str(data["workspace_id"]).strip()
                aggregate = AssistTaskAggregate.new(
                    agent_name=str(data["agent_name"] or "unknown-agent"),
                    session_ref=_opaque(
                        data["session_ref"], "session", f"{task_id}:session"
                    ),
                    window_ref=_opaque(
                        data["window_ref"], "window", f"{task_id}:window"
                    ),
                    workspace_id=workspace_id,
                    workspace_path_fingerprint=_workspace_path_fingerprint(
                        str(data["workspace_path"])
                    ),
                    now=now,
                    task_id=task_id,
                    task_generation=generation,
                )
                nonce = self._directive_nonce(
                    task_id, generation, aggregate.task_revision
                )
                result = self._hook_directive_result(
                    aggregate,
                    nonce=nonce,
                    checkpoint_type="plan",
                    capability_report=data["capability_report"],
                )
                request = MutationRequest(
                    request_id=str(data["request_id"]),
                    operation=(
                        "turn_start" if current is None else "start_generation"
                    ),
                    task_id=task_id,
                    task_generation=generation,
                    expected_task_revision=(
                        0 if current is None else current.task_revision
                    ),
                    idempotency_payload=self._hook_idempotency_payload(data),
                    observed_order=int(data["observed_order"]),
                )
                summary = MutationSummary(
                    outcome="checkpoint_required",
                    result_payload=result,
                )
                commit = (
                    self.store.create(
                        aggregate,
                        aggregate,
                        request,
                        ledger_entries=(),
                        task_receipts=(),
                        summary=summary,
                    )
                    if current is None
                    else self.store.start_generation(
                        aggregate,
                        aggregate,
                        request,
                        ledger_entries=(),
                        task_receipts=(),
                        summary=summary,
                    )
                )
                if commit.aggregate is not None:
                    self._bind_host_task_alias(
                        data,
                        commit.aggregate,
                        now=now,
                        binding_required=binding_required,
                    )
                return dict(commit.receipt.summary.result_payload)
            nonce = self._directive_nonce(
                current.task_id,
                current.task_generation,
                current.task_revision,
            )
            checkpoint_required = bool(current.pending_checkpoint)
            if not checkpoint_required:
                result = self._hook_clean_result(
                    current,
                    nonce=nonce,
                    capability_report=data["capability_report"],
                )
                return self._record_hook_observation(
                    current,
                    data,
                    operation="turn_start",
                    outcome="clean",
                    result=result,
                )
            result = self._hook_directive_result(
                current,
                nonce=nonce,
                checkpoint_type=current.pending_checkpoint,
                capability_report=data["capability_report"],
            )
            return self._record_hook_observation(
                current,
                data,
                operation="turn_start",
                outcome="checkpoint_required",
                result=result,
            )
        except (AssistRevisionConflict, AssistTaskConflict) as exc:
            if str(exc) == "assist_hook_observed_order_stale":
                return self._record_hook_decision(
                    data,
                    operation="turn_start",
                    outcome="stale_observation",
                    result={
                        "status": "no_op",
                        "reason": "assist_hook_observed_order_stale",
                    },
                )
            if str(exc).startswith("assist_host_task_") or str(exc).startswith(
                "assist_task_already_bound"
            ):
                return self._record_hook_decision(
                    data,
                    operation="turn_start",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": str(exc),
                    },
                )
            if _retry_on_conflict:
                return self.hook_turn_start(
                    payload, _retry_on_conflict=False
                )
            try:
                data = self._validate_hook_payload(payload)
                current = self.store.load_latest(self._hook_task_id(data))
                if current is None or current.status == "closed":
                    return self._record_hook_decision(
                        data,
                        operation="turn_start",
                        outcome="concurrent_no_op",
                        result={
                            "status": "no_op",
                            "reason": "assist_task_changed_during_turn_start",
                        },
                    )
                nonce = self._directive_nonce(
                    current.task_id,
                    current.task_generation,
                    current.task_revision,
                )
                result = (
                    self._hook_directive_result(
                        current,
                        nonce=nonce,
                        checkpoint_type=current.pending_checkpoint,
                        capability_report=data["capability_report"],
                    )
                    if current.pending_checkpoint
                    else self._hook_clean_result(
                        current,
                        nonce=nonce,
                        capability_report=data["capability_report"],
                    )
                )
                return self._record_hook_decision(
                    data,
                    operation="turn_start",
                    outcome="concurrent_state_observed",
                    result=result,
                )
            except (AssistDomainError, ValueError, TypeError):
                return self._record_hook_decision(
                    data,
                    operation="turn_start",
                    outcome="concurrent_no_op",
                    result={
                        "status": "no_op",
                        "reason": "assist_task_changed_during_turn_start",
                    },
                )
        except AssistIdempotencyConflict:
            return {"status": "conflict", "reason": "assist_request_id_payload_conflict"}
        except (AssistDomainError, ValueError, TypeError) as exc:
            return {"status": "invalid_request", "reason": str(exc)}

    @staticmethod
    def _hook_directive_result(
        aggregate: AssistTaskAggregate,
        *,
        nonce: str,
        checkpoint_type: str,
        capability_report: Mapping[str, Any],
    ) -> dict[str, Any]:
        if checkpoint_type not in CHECKPOINT_INSTRUCTIONS:
            raise AssistDomainError("assist_checkpoint_type_invalid")
        ticket = aggregate.ticket(
            directive_nonce=nonce,
            checkpoint_required=True,
        ).to_dict()
        return {
            "status": "ok",
            "assist_ticket": ticket,
            "checkpoint_directive": {
                "schema": CHECKPOINT_DIRECTIVE_SCHEMA,
                "directive_nonce": nonce,
                "checkpoint_required": True,
                "checkpoint_type": checkpoint_type,
                "agent_instruction": CHECKPOINT_INSTRUCTIONS[checkpoint_type],
            },
            "capability_report": dict(capability_report),
        }

    @staticmethod
    def _hook_clean_result(
        aggregate: AssistTaskAggregate,
        *,
        nonce: str,
        capability_report: Mapping[str, Any],
    ) -> dict[str, Any]:
        return {
            "status": "ok",
            "assist_ticket": aggregate.ticket(
                directive_nonce=nonce,
                checkpoint_required=False,
            ).to_dict(),
            "checkpoint_directive": {},
            "capability_report": dict(capability_report),
        }

    def _dirty_keys(
        self,
        data: Mapping[str, Any],
        aggregate: AssistTaskAggregate,
    ) -> tuple[str, ...]:
        event = data.get("event", {})
        event = event if isinstance(event, Mapping) else {}
        keys: list[str] = []
        if self._project_module_scope_changed(event, aggregate):
            keys.append("module_changed")
        if event.get("permission_state_observed") is True:
            keys.append("permission_changed")
        if event.get("work_state_observed") is True:
            keys.append("work_view_token_changed")
        if event.get("error_observed") is True:
            keys.append("error_signature_changed")
        keys.extend(self.kernel.invalidate(event, aggregate))
        return tuple(dict.fromkeys(keys))

    @staticmethod
    def _project_module_scope_changed(
        event: Mapping[str, Any],
        aggregate: AssistTaskAggregate,
    ) -> bool:
        """Detect a real, locally provable project-module boundary crossing.

        A normal edit inside the current module must not force another central
        query.  Only active Project Context guards with path-addressable module
        targets participate.  If the Agent supplied only semantic labels, the
        Sidecar cannot prove a boundary crossing and leaves verification to the
        next declared checkpoint instead of interrupting every tool step.
        """

        if event.get("file_mutation_observed") is not True:
            return False
        raw_paths = event.get("file_paths", [])
        if not isinstance(raw_paths, list):
            return False
        changed_paths = tuple(
            parts
            for parts in (_path_parts(value) for value in raw_paths)
            if parts
        )
        if not changed_paths:
            return False
        covered_modules = tuple(
            parts
            for mode in aggregate.mode_instances
            if mode.mode_kind == "project_context_guard"
            and mode.state == "active"
            for parts in (
                _module_path_parts(module)
                for module in mode.targets.modules
            )
            if parts
        )
        if not covered_modules:
            return False
        return any(
            not any(
                _contains_path_parts(path_parts, module_parts)
                for module_parts in covered_modules
            )
            for path_parts in changed_paths
        )

    def hook_observable_event(
        self,
        payload: Mapping[str, Any],
        *,
        _retry_on_revision: bool = True,
    ) -> dict[str, Any]:
        try:
            data = self._validate_hook_payload(payload)
            replay = self._replay_hook(str(data["request_id"]), data)
            if replay is not None:
                return replay
            if not str(data["workspace_id"]).strip():
                return self._record_hook_decision(
                    data,
                    operation="hook_event",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_workspace_not_enabled",
                    },
                )
            if not data["conversation_identity_reliable"]:
                return self._record_hook_decision(
                    data,
                    operation="hook_event",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_conversation_identity_unreliable",
                    },
                )
            event = data.get("event", {})
            if (
                isinstance(event, Mapping)
                and event.get("session_end_observed") is True
            ):
                return self.hook_session_end(
                    data,
                    _retry_on_revision=_retry_on_revision,
                )
            task_id, binding_required = self._resolve_hook_task(data)
            aggregate = self.store.load_latest(task_id)
            if aggregate is None or aggregate.status == "closed":
                return self._record_hook_decision(
                    data,
                    operation="hook_event",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_task_not_active",
                    },
                )
            self._assert_hook_scope(aggregate, data)
            self._bind_host_task_alias(
                data,
                aggregate,
                now=aggregate.updated_at,
                binding_required=binding_required,
            )
            dirty_keys = self._dirty_keys(data, aggregate)
            if not dirty_keys:
                if aggregate.pending_checkpoint:
                    if aggregate.pending_checkpoint == "verify":
                        return self._record_hook_observation(
                            aggregate,
                            data,
                            operation="hook_event",
                            outcome="verification_deferred",
                            result={
                                "status": "no_op",
                                "reason": (
                                    "verification_deferred_to_completion_boundary"
                                ),
                            },
                        )
                    nonce = self._directive_nonce(
                        aggregate.task_id,
                        aggregate.task_generation,
                        aggregate.task_revision,
                    )
                    return self._record_hook_observation(
                        aggregate,
                        data,
                        operation="hook_event",
                        outcome="pending_checkpoint_reissued",
                        result=self._hook_directive_result(
                            aggregate,
                            nonce=nonce,
                            checkpoint_type=aggregate.pending_checkpoint,
                            capability_report=data["capability_report"],
                        ),
                    )
                return self._record_hook_observation(
                    aggregate,
                    data,
                    operation="hook_event",
                    outcome="no_invalidation_key",
                    result={
                        "status": "no_op",
                        "reason": "no_assist_invalidation_key",
                    },
                )
            now = self.clock()
            updated = aggregate.mark_dirty(dirty_keys, updated_at=now)
            if updated is aggregate:
                if aggregate.pending_checkpoint:
                    if aggregate.pending_checkpoint == "verify":
                        return self._record_hook_observation(
                            aggregate,
                            data,
                            operation="hook_event",
                            outcome="verification_deferred",
                            result={
                                "status": "no_op",
                                "reason": (
                                    "verification_deferred_to_completion_boundary"
                                ),
                                "dirty_keys": list(dirty_keys),
                            },
                        )
                    nonce = self._directive_nonce(
                        aggregate.task_id,
                        aggregate.task_generation,
                        aggregate.task_revision,
                    )
                    result = self._hook_directive_result(
                        aggregate,
                        nonce=nonce,
                        checkpoint_type=aggregate.pending_checkpoint,
                        capability_report=data["capability_report"],
                    )
                    result["dirty_keys"] = list(dirty_keys)
                    return self._record_hook_observation(
                        aggregate,
                        data,
                        operation="hook_event",
                        outcome="pending_checkpoint_reissued",
                        result=result,
                    )
                return self._record_hook_observation(
                    aggregate,
                    data,
                    operation="hook_event",
                    outcome="aggregate_not_affected",
                    result={
                        "status": "no_op",
                        "reason": "aggregate_not_affected",
                    },
                )
            nonce = self._directive_nonce(
                updated.task_id, updated.task_generation, updated.task_revision
            )
            result = self._hook_directive_result(
                updated,
                nonce=nonce,
                checkpoint_type="replan",
                capability_report=data["capability_report"],
            )
            result["dirty_keys"] = list(dirty_keys)
            committed = self.store.commit(
                updated,
                MutationRequest(
                    request_id=str(data["request_id"]),
                    operation="hook_event",
                    task_id=aggregate.task_id,
                    task_generation=aggregate.task_generation,
                    expected_task_revision=aggregate.task_revision,
                    idempotency_payload=self._hook_idempotency_payload(data),
                    observed_order=int(data["observed_order"]),
                ),
                summary=MutationSummary(
                    outcome="marked_dirty",
                    binding_ids=tuple(
                        item.binding_id
                        for item in updated.context_lease.bindings
                        if item.state == "dirty"
                    ),
                    application_cursor_ids=tuple(
                        item.cursor_id
                        for item in updated.application_cursors
                        if item.state == "dirty"
                    ),
                    result_payload=result,
                ),
            )
            return dict(committed.receipt.summary.result_payload)
        except AssistRevisionConflict as exc:
            if _retry_on_revision:
                return self.hook_observable_event(
                    payload, _retry_on_revision=False
                )
            current = self.store.load_latest(exc.task_id)
            if current is None or current.status == "closed":
                return self._record_hook_decision(
                    data,
                    operation="hook_event",
                    outcome="concurrent_no_op",
                    result={
                        "status": "no_op",
                        "reason": "assist_task_not_active",
                    },
                )
            nonce = self._directive_nonce(
                current.task_id,
                current.task_generation,
                current.task_revision,
            )
            result = (
                self._hook_directive_result(
                    current,
                    nonce=nonce,
                    checkpoint_type=current.pending_checkpoint,
                    capability_report={},
                )
                if current.pending_checkpoint
                else self._hook_clean_result(
                    current,
                    nonce=nonce,
                    capability_report={},
                )
            )
            return self._record_hook_decision(
                data,
                operation="hook_event",
                outcome="concurrent_state_observed",
                result=result,
            )
        except AssistIdempotencyConflict:
            return {"status": "conflict", "reason": "assist_request_id_payload_conflict"}
        except AssistTaskConflict as exc:
            stale = str(exc) == "assist_hook_observed_order_stale"
            return self._record_hook_decision(
                data,
                operation="hook_event",
                outcome="stale_observation" if stale else "ignored",
                result={
                    "status": "no_op" if stale else "ignored",
                    "reason": str(exc),
                },
            )
        except (AssistDomainError, ValueError, TypeError) as exc:
            return {"status": "invalid_request", "reason": str(exc)}

    def _persist_end_transition(
        self,
        aggregate: AssistTaskAggregate,
        idempotency_payload: Mapping[str, Any],
        *,
        request_id: str,
        operation: str,
        now: str,
        terminal: bool,
        incomplete_reason: str,
        result_reason: str = "",
    ) -> dict[str, Any]:
        observed_order = int(idempotency_payload.get("observed_order", 0) or 0)
        stable_idempotency_payload = (
            self._hook_idempotency_payload(idempotency_payload)
            if idempotency_payload.get("schema") == HOOK_EVENT_SCHEMA
            else dict(idempotency_payload)
        )
        updated = (
            aggregate.close(updated_at=now)
            if terminal
            else aggregate.make_resumable(updated_at=now)
        )
        ledger = self.store.list_ledger(
            aggregate.task_id, aggregate.task_generation
        )
        prior_resumes = self.store.list_task_receipts(
            aggregate.task_id,
            aggregate.task_generation,
            receipt_kind="resume",
        )
        prior_usages = self.store.list_task_receipts(
            aggregate.task_id,
            aggregate.task_generation,
            receipt_kind="usage",
        )
        prior = prior_resumes[-1] if prior_resumes else None
        verified_usage = next(
            (
                item
                for item in reversed(prior_usages)
                if isinstance(item, UsageReceipt)
                and item.verification_outcome.status == "passed"
            ),
            None,
        )
        goal_summary = (
            prior.goal_summary
            if isinstance(prior, ResumeReceipt)
            else "任务目标需在恢复时由 Agent 根据完整窗口重新声明"
        )
        resume = ResumeReceipt(
            receipt_id=stable_id(
                "resume",
                f"{request_id}:{aggregate.task_id}:{updated.task_revision}",
            ),
            task_id=aggregate.task_id,
            task_generation=aggregate.task_generation,
            aggregate_revision=updated.task_revision,
            goal_summary=goal_summary,
            task_phase=aggregate.task_phase,
            workspace_id=aggregate.workspace_id,
            branch_ref=(
                prior.branch_ref if isinstance(prior, ResumeReceipt) else ""
            ),
            head_ref=(prior.head_ref if isinstance(prior, ResumeReceipt) else ""),
            modified_files=(
                prior.modified_files if isinstance(prior, ResumeReceipt) else ()
            ),
            completed_items=(
                prior.completed_items if isinstance(prior, ResumeReceipt) else ()
            ),
            remaining_items=(
                prior.remaining_items if isinstance(prior, ResumeReceipt) else ()
            ),
            verification_summary=(
                prior.verification_summary
                if isinstance(prior, ResumeReceipt)
                else ""
            ),
            exact_selectors=tuple(
                dict(item.exact_selector)
                for item in aggregate.context_lease.bindings
                if item.state in {"valid", "dirty"}
            ),
            mode_instance_ids=tuple(
                item.mode_instance_id for item in aggregate.mode_instances
            ),
            application_cursor_ids=tuple(
                item.cursor_id for item in aggregate.application_cursors
            ),
            blockers=(prior.blockers if isinstance(prior, ResumeReceipt) else ()),
            next_steps=(
                prior.next_steps if isinstance(prior, ResumeReceipt) else ()
            ),
            recheck_conditions=(
                prior.recheck_conditions
                if isinstance(prior, ResumeReceipt)
                else ()
            ),
            pinned=False,
            expires_at=_expires_at(now),
            created_at=now,
        )
        verification_outcome = (
            verified_usage.verification_outcome
            if isinstance(verified_usage, UsageReceipt)
            else (
                VerificationOutcome.not_applicable()
                if terminal
                else VerificationOutcome("incomplete", (incomplete_reason,))
            )
        )
        verification_summary = (
            verified_usage.verification_summary
            if isinstance(verified_usage, UsageReceipt)
            else (
                "not_applicable:task.completed_without_shared_context"
                if terminal
                else f"incomplete:{incomplete_reason}"
            )
        )
        usage = UsageReceipt(
            receipt_id=stable_id(
                "usage",
                f"{request_id}:{aggregate.task_id}:{updated.task_revision}",
            ),
            task_id=aggregate.task_id,
            task_generation=aggregate.task_generation,
            aggregate_revision=updated.task_revision,
            evidence_claim_refs=tuple(
                dict.fromkeys(item.evidence_claim_ref for item in ledger)
            ),
            consumption_capabilities=tuple(
                dict.fromkeys(item.consumption_capability for item in ledger)
            ),
            output_targets=tuple(
                dict.fromkeys(item.output_target for item in ledger)
            ),
            output_uses=tuple(
                dict.fromkeys(item.output_use for item in ledger)
            ),
            mode_instance_ids=tuple(
                item.mode_instance_id for item in aggregate.mode_instances
            ),
            application_cursor_ids=tuple(
                item.cursor_id for item in aggregate.application_cursors
            ),
            verification_outcome=verification_outcome,
            verification_summary=verification_summary,
            created_at=now,
        )
        result = {
            "status": "closed" if terminal else "resumable",
            "task_id": aggregate.task_id,
            "task_generation": aggregate.task_generation,
            "task_revision": updated.task_revision,
            "usage_receipt_id": usage.receipt_id,
            "resume_receipt_id": resume.receipt_id,
            "handoff_context": build_resume_context(
                resume,
                updated,
                context_kind="handoff",
            ),
        }
        if result_reason:
            result["reason"] = result_reason
        commit = self.store.commit(
            updated,
            MutationRequest(
                request_id=request_id,
                operation=operation,
                task_id=aggregate.task_id,
                task_generation=aggregate.task_generation,
                expected_task_revision=aggregate.task_revision,
                idempotency_payload=stable_idempotency_payload,
                observed_order=observed_order,
            ),
            task_receipts=(usage, resume),
            summary=MutationSummary(
                outcome=result["status"],
                mode_instance_ids=tuple(
                    item.mode_instance_id for item in updated.mode_instances
                ),
                application_cursor_ids=tuple(
                    item.cursor_id for item in updated.application_cursors
                ),
                task_receipt_ids=(usage.receipt_id, resume.receipt_id),
                result_payload=result,
            ),
        )
        return dict(commit.receipt.summary.result_payload)

    def hook_session_end(
        self,
        payload: Mapping[str, Any],
        *,
        _retry_on_revision: bool = True,
    ) -> dict[str, Any]:
        try:
            data = self._validate_hook_payload(payload)
            event = data.get("event", {})
            if (
                not isinstance(event, Mapping)
                or event.get("session_end_observed") is not True
                or "".join(
                    ch
                    for ch in str(data["native_hook_event"]).casefold()
                    if ch.isalnum()
                )
                != "sessionend"
            ):
                raise AssistDomainError("assist_session_end_event_required")
            replay = self._replay_hook(str(data["request_id"]), data)
            if replay is not None:
                return replay
            if not str(data["workspace_id"]).strip():
                return self._record_hook_decision(
                    data,
                    operation="session_end",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_workspace_not_enabled",
                    },
                )
            if not data["conversation_identity_reliable"]:
                return self._record_hook_decision(
                    data,
                    operation="session_end",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_conversation_identity_unreliable",
                    },
                )
            task_id, binding_required = self._resolve_hook_task(data)
            aggregate = self.store.load_latest(task_id)
            if aggregate is None or aggregate.status == "closed":
                return self._record_hook_decision(
                    data,
                    operation="session_end",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_task_not_active",
                    },
                )
            self._assert_hook_scope(aggregate, data)
            self._bind_host_task_alias(
                data,
                aggregate,
                now=aggregate.updated_at,
                binding_required=binding_required,
            )
            if aggregate.status == "resumable":
                return self._record_hook_observation(
                    aggregate,
                    data,
                    operation="session_end",
                    outcome="already_resumable",
                    result={
                        "status": "no_op",
                        "reason": "assist_task_already_resumable",
                        "task_id": aggregate.task_id,
                        "task_generation": aggregate.task_generation,
                        "task_revision": aggregate.task_revision,
                    },
                )
            return self._persist_end_transition(
                aggregate,
                data,
                request_id=str(data["request_id"]),
                operation="session_end",
                now=self.clock(),
                terminal=False,
                incomplete_reason="task.session_ended_before_clean_verification",
                result_reason="host_session_ended",
            )
        except AssistRevisionConflict:
            if _retry_on_revision:
                return self.hook_session_end(
                    payload, _retry_on_revision=False
                )
            return self._record_hook_decision(
                data,
                operation="session_end",
                outcome="concurrent_state_observed",
                result={
                    "status": "resumable",
                    "reason": "assist_task_changed_during_session_end",
                },
            )
        except AssistIdempotencyConflict:
            return {"status": "conflict", "reason": "assist_request_id_payload_conflict"}
        except AssistTaskConflict as exc:
            stale = str(exc) == "assist_hook_observed_order_stale"
            return self._record_hook_decision(
                data,
                operation="session_end",
                outcome="stale_observation" if stale else "ignored",
                result={
                    "status": "no_op" if stale else "ignored",
                    "reason": str(exc),
                },
            )
        except (AssistDomainError, ValueError, TypeError) as exc:
            return {"status": "invalid_request", "reason": str(exc)}

    def hook_stop(
        self,
        payload: Mapping[str, Any],
        *,
        _retry_on_revision: bool = True,
    ) -> dict[str, Any]:
        try:
            data = self._validate_hook_payload(payload)
            replay = self._replay_hook(str(data["request_id"]), data)
            if replay is not None:
                return replay
            if not str(data["workspace_id"]).strip():
                return self._record_hook_decision(
                    data,
                    operation="stop",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_workspace_not_enabled",
                    },
                )
            if not data["conversation_identity_reliable"]:
                return self._record_hook_decision(
                    data,
                    operation="stop",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_conversation_identity_unreliable",
                    },
                )
            task_id, binding_required = self._resolve_hook_task(data)
            aggregate = self.store.load_latest(task_id)
            if aggregate is None:
                return self._record_hook_decision(
                    data,
                    operation="stop",
                    outcome="ignored",
                    result={
                        "status": "ignored",
                        "reason": "assist_task_not_found",
                    },
                )
            self._assert_hook_scope(aggregate, data)
            self._bind_host_task_alias(
                data,
                aggregate,
                now=aggregate.updated_at,
                binding_required=binding_required,
            )
            if aggregate.status == "closed":
                return self._record_hook_decision(
                    data,
                    operation="stop",
                    outcome="already_closed",
                    result={
                        "status": "no_op",
                        "reason": "assist_task_already_closed",
                    },
                )
            now = self.clock()
            event = data.get("event", {})
            event = dict(event) if isinstance(event, Mapping) else {}
            stop_hook_active = event.get("stop_hook_active") is True
            can_continue_for_verification = (
                data["capability_report"].get(
                    "completion_check_before_answer"
                )
                is True
            )
            if (
                aggregate.pending_checkpoint == "verify"
                and not stop_hook_active
                and can_continue_for_verification
            ):
                nonce = self._directive_nonce(
                    aggregate.task_id,
                    aggregate.task_generation,
                    aggregate.task_revision,
                )
                result = self._hook_directive_result(
                    aggregate,
                    nonce=nonce,
                    checkpoint_type="verify",
                    capability_report=data["capability_report"],
                )
                result["status"] = "verification_required"
                return self._record_hook_observation(
                    aggregate,
                    data,
                    operation="stop",
                    outcome="verification_required",
                    result=result,
                )
            # Host transport completion is not semantic task completion.  The
            # Agent-owned checkpoint state is authoritative: only a clean
            # verification (or an explicit complete phase with no pending
            # checkpoint) may close the task.
            terminal = bool(
                aggregate.intent_fingerprint
                and not aggregate.pending_checkpoint
                and aggregate.task_phase in {"verify", "complete"}
            )
            return self._persist_end_transition(
                aggregate,
                data,
                request_id=str(data["request_id"]),
                operation="stop",
                now=now,
                terminal=terminal,
                incomplete_reason="task.stopped_before_clean_verification",
            )
        except AssistRevisionConflict:
            if _retry_on_revision:
                return self.hook_stop(
                    payload, _retry_on_revision=False
                )
            current = self.store.load_latest(
                self._hook_task_id(payload)
            )
            if current is None or current.status == "closed":
                result = {
                    "status": "no_op",
                    "reason": "assist_task_changed_during_stop",
                }
            else:
                result = {
                    "status": "resumable",
                    "reason": "assist_task_changed_during_stop",
                    "task_id": current.task_id,
                    "task_generation": current.task_generation,
                    "task_revision": current.task_revision,
                }
            return self._record_hook_decision(
                data,
                operation="stop",
                outcome="concurrent_state_observed",
                result=result,
            )
        except AssistIdempotencyConflict:
            return {"status": "conflict", "reason": "assist_request_id_payload_conflict"}
        except AssistTaskConflict as exc:
            stale = str(exc) == "assist_hook_observed_order_stale"
            return self._record_hook_decision(
                data,
                operation="stop",
                outcome="stale_observation" if stale else "ignored",
                result={
                    "status": "no_op" if stale else "ignored",
                    "reason": str(exc),
                },
            )
        except (AssistDomainError, ValueError, TypeError) as exc:
            return {"status": "invalid_request", "reason": str(exc)}

    def hook_status(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        try:
            data = self._validate_hook_payload(payload)
            if (
                not str(data["workspace_id"]).strip()
                or not data["conversation_identity_reliable"]
            ):
                return {"status": "not_found"}
            task_id, binding_required = self._resolve_hook_task(data)
            aggregate = self.store.load_latest(task_id)
            if aggregate is None:
                return {"status": "not_found"}
            self._assert_hook_scope(aggregate, data)
            self._bind_host_task_alias(
                data,
                aggregate,
                now=aggregate.updated_at,
                binding_required=binding_required,
            )
            return {
                "status": "ok",
                "task_id": aggregate.task_id,
                "task_generation": aggregate.task_generation,
                "task_revision": aggregate.task_revision,
                "task_status": aggregate.status,
                "lease_status": aggregate.context_lease.state,
                "dirty_binding_count": sum(
                    1 for item in aggregate.context_lease.bindings if item.state == "dirty"
                ),
                "active_mode_count": sum(
                    1 for item in aggregate.mode_instances if item.state == "active"
                ),
                "application_cursor_count": len(aggregate.application_cursors),
                "ledger_watermark": aggregate.ledger_watermark,
                "contains_chat_or_content": False,
            }
        except (AssistDomainError, AssistTaskConflict, ValueError, TypeError) as exc:
            return {"status": "invalid_request", "reason": str(exc)}

    def maintain(
        self,
        *,
        stale_after_seconds: int = 24 * 60 * 60,
        recovery_window_seconds: int = 7 * 24 * 60 * 60,
        limit: int = 64,
    ) -> dict[str, Any]:
        """Bound one maintenance pass without ever deleting active state.

        A process crash can prevent SessionEnd from arriving.  Such active
        Aggregates are first moved through the same CAS + Usage/Resume Receipt
        path as a real lifecycle end.  Only after those commits does terminal
        retention pruning run, and both phases are capped by ``limit``.
        """

        if (
            isinstance(stale_after_seconds, bool)
            or int(stale_after_seconds) < 1
        ):
            raise ValueError("assist_stale_after_seconds_invalid")
        if (
            isinstance(recovery_window_seconds, bool)
            or int(recovery_window_seconds) < 1
        ):
            raise ValueError("assist_recovery_window_invalid")
        if isinstance(limit, bool) or not 1 <= int(limit) <= 128:
            raise ValueError("assist_maintenance_limit_invalid")
        now = self.clock()
        now_epoch = int(
            datetime.fromisoformat(now.replace("Z", "+00:00")).timestamp()
        )
        cutoff = now_epoch - int(stale_after_seconds)
        candidates = self.store.list_stale_active(
            before_epoch=cutoff,
            limit=int(limit),
        )
        transitioned = 0
        conflicts = 0
        for aggregate in candidates:
            request_id = stable_id(
                "maintenance",
                (
                    f"stale-active:{aggregate.task_id}:"
                    f"{aggregate.task_generation}:{aggregate.task_revision}"
                ),
            )
            payload = {
                "schema": "assist_maintenance_transition.v1",
                "request_id": request_id,
                "task_id": aggregate.task_id,
                "task_generation": aggregate.task_generation,
                "expected_task_revision": aggregate.task_revision,
                "cutoff_epoch": cutoff,
            }
            try:
                self._persist_end_transition(
                    aggregate,
                    payload,
                    request_id=request_id,
                    operation="maintenance",
                    now=now,
                    terminal=False,
                    incomplete_reason="task.recovered_after_lifecycle_interruption",
                    result_reason="stale_active_recovered",
                )
            except (AssistRevisionConflict, AssistTaskConflict):
                conflicts += 1
            else:
                transitioned += 1
        pruned = self.store.prune_terminal(
            now_epoch=now_epoch,
            recovery_window_seconds=int(recovery_window_seconds),
            limit=int(limit),
        )
        return {
            "schema": ASSIST_MAINTENANCE_RESULT_SCHEMA,
            "status": "ok",
            "stale_active_seen": len(candidates),
            "transitioned_resumable": transitioned,
            "cas_conflicts": conflicts,
            "pruned_terminal": pruned,
            "limit": int(limit),
        }


__all__ = [
    "AssistOrchestrator",
    "ASSIST_MAINTENANCE_RESULT_SCHEMA",
    "CHECKPOINT_DIRECTIVE_SCHEMA",
    "CHECKPOINT_RESULT_SCHEMA",
    "HOOK_EVENT_SCHEMA",
]
