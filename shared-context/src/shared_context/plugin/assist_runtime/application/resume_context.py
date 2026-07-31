from __future__ import annotations

from typing import Any

from ..domain.application_cursor import VerificationSweepCursorPayload
from ..domain.receipts import ResumeReceipt
from ..domain.task_aggregate import AssistTaskAggregate


RESUME_CONTEXT_SCHEMA = "assist_resume_context.v2"


def build_resume_context(
    receipt: ResumeReceipt,
    aggregate: AssistTaskAggregate,
    *,
    context_kind: str,
) -> dict[str, Any]:
    """Project a persisted Receipt into a bounded Agent-consumable view.

    The view deliberately contains selectors and state references, never
    source bodies, chat messages, hidden reasoning, or model-generated
    transcript summaries.  Paused/dirty state is explicit so a resumed Agent
    cannot silently reactivate a prior Mode or Cursor without revalidation.
    """

    if context_kind not in {"resume", "handoff"}:
        raise ValueError("assist_resume_context_kind_invalid")
    mode_states = {
        item.mode_instance_id: item.state for item in aggregate.mode_instances
    }
    cursor_states = {
        item.cursor_id: item.state for item in aggregate.application_cursors
    }
    modes = [
        {
            "mode_instance_id": item,
            "state": mode_states.get(item, "closed"),
        }
        for item in receipt.mode_instance_ids
    ]
    cursors = [
        {
            "application_cursor_id": item,
            "state": cursor_states.get(item, "closed"),
        }
        for item in receipt.application_cursor_ids
    ]
    requires_revalidation = bool(
        aggregate.context_lease.state == "dirty"
        or any(item["state"] in {"dirty", "paused"} for item in modes)
        or any(item["state"] in {"dirty", "paused"} for item in cursors)
    )
    sweep_cursor = next(
        (
            item
            for item in aggregate.application_cursors
            if isinstance(item.payload, VerificationSweepCursorPayload)
            and item.state != "closed"
        ),
        None,
    )
    sweep = (
        {
            "status": "none",
            "total_targets": 0,
            "verified_targets": 0,
            "pending_targets": 0,
        }
        if sweep_cursor is None
        else {
            "status": (
                "revalidation_required"
                if sweep_cursor.state in {"dirty", "paused"}
                else "complete"
                if sweep_cursor.payload.complete
                else "pending"
            ),
            "total_targets": len(sweep_cursor.payload.targets),
            "verified_targets": len(
                sweep_cursor.payload.verified_policy_proofs
            ),
            "pending_targets": len(
                sweep_cursor.payload.pending_target_keys
            ),
        }
    )
    return {
        "schema": RESUME_CONTEXT_SCHEMA,
        "context_kind": context_kind,
        "source_receipt_id": receipt.receipt_id,
        "task_id": receipt.task_id,
        "task_generation": receipt.task_generation,
        "aggregate_revision": receipt.aggregate_revision,
        "goal_summary": receipt.goal_summary,
        "task_phase": receipt.task_phase,
        "workspace_id": receipt.workspace_id,
        "branch_ref": receipt.branch_ref,
        "head_ref": receipt.head_ref,
        "modified_files": list(receipt.modified_files),
        "completed_items": list(receipt.completed_items),
        "remaining_items": list(receipt.remaining_items),
        "verification_summary": receipt.verification_summary,
        "verification_sweep": sweep,
        "exact_selectors": [dict(item) for item in receipt.exact_selectors],
        "modes": modes,
        "application_cursors": cursors,
        "blockers": list(receipt.blockers),
        "next_steps": list(receipt.next_steps),
        "recheck_conditions": list(receipt.recheck_conditions),
        "requires_revalidation": requires_revalidation,
        "contains_chat_or_content": False,
    }


__all__ = ["RESUME_CONTEXT_SCHEMA", "build_resume_context"]
