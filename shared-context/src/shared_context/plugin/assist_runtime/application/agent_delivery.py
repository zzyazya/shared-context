from __future__ import annotations

from copy import deepcopy
from typing import Any, Mapping

from ..domain._validation import AssistDomainError
from ..domain.consumption_envelope import (
    ActionGuidance,
    ConflictFact,
    ConflictItem,
    ConflictViewPayload,
    ConsumptionEnvelope,
    EvidenceClaim,
    EvidenceClaimsPayload,
    ProfessionalLensViewPayload,
    WorkApplicationItem,
    WorkApplicationViewPayload,
)
from ..domain.mode_instance import (
    ModeInstance,
    ProfessionalLensModePayload,
    ProjectContextGuardModePayload,
)


AGENT_CONSUMPTION_ENVELOPE_SCHEMA = "assist_action_context.v1"
AGENT_EVIDENCE_CLAIMS_SCHEMA = "assist_evidence_claims.v1"
AGENT_PROFESSIONAL_LENS_SCHEMA = "assist_professional_lens.v3"
AGENT_WORK_APPLICATION_VIEW_SCHEMA = "assist_work_application_view.v1"
AGENT_WORK_APPLICATION_ITEM_SCHEMA = "assist_work_application_item.v1"
AGENT_PRIORITY_QUERY_FACTS_SCHEMA = "assist_priority_entry_query_facts.v1"
AGENT_QUERY_SUMMARY_FACTS_SCHEMA = "assist_work_query_summary_facts.v1"
AGENT_MATCHED_WORK_SUMMARY_SCHEMA = "assist_matched_work_summary_facts.v1"
AGENT_CONFLICT_VIEW_SCHEMA = "assist_conflict_view.v1"
AGENT_ACTIVE_MODE_SCHEMA = "assist_active_mode.v3"
AGENT_MODE_UPDATE_SCHEMA = "assist_mode_update.v2"


_MATCHED_WORK_AUTHORITY_FIELDS = frozenset(
    {
        "project_id",
        "scope_lifecycle_epoch",
        "acl_version",
        "catalog_revision",
        "source_generation",
        "query_view_generation",
        "focus_digest",
        "query_summary_digest",
    }
)

_AGENT_DIAGNOSTIC_FIELDS = (
    "route_scope",
    "reason",
    "scope_dimension",
    "conflict_type",
    "resolution_required",
    "message",
)
_PASSTHROUGH_WORK_FACT_SCHEMAS = frozenset(
    {
        "work_object_facts.v1",
        "work_package_delivery_facts.v1",
        "feature_delivery_facts.v1",
        "work_action_facts.v1",
        "priority_entry_conclusion_facts.v1",
    }
)


def _evidence_claim(
    claim: EvidenceClaim,
    *,
    evidence_binding_refs: tuple[str, ...] = (),
    source_read: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    if evidence_binding_refs and len(evidence_binding_refs) != 1:
        raise AssistDomainError(
            "assist_agent_design_claim_binding_ambiguous"
        )
    projected = {
        "detail_ref": claim.evidence_claim_ref,
        "claim": claim.claim,
        "role": claim.role,
        "boundaries": list(claim.boundaries),
        "must_not_claim": list(claim.must_not_claim),
        "comparison_key": claim.comparison_key,
        "semantic_value": claim.semantic_value,
    }
    if evidence_binding_refs:
        projected["evidence_binding_refs"] = list(evidence_binding_refs)
    if source_read is not None:
        projected["source_read"] = deepcopy(dict(source_read))
    return projected


def _action_guidance(guidance: ActionGuidance) -> dict[str, Any]:
    return {
        "detail_ref": guidance.guidance_id,
        "guidance_kind": guidance.guidance_kind,
        "steps": list(guidance.steps),
        "preconditions": list(guidance.preconditions),
        "checks": list(guidance.checks),
    }


def _evidence_payload(
    payload: EvidenceClaimsPayload,
    *,
    claim_binding_refs: Mapping[str, tuple[str, ...]],
    source_reads: Mapping[str, Mapping[str, Any]],
) -> dict[str, Any]:
    return {
        "schema": AGENT_EVIDENCE_CLAIMS_SCHEMA,
        "claims": [
            _evidence_claim(
                item,
                evidence_binding_refs=(
                    claim_binding_refs.get(item.evidence_claim_ref, ())
                    if item.role == "must_follow"
                    else ()
                ),
                source_read=source_reads.get(item.evidence_claim_ref),
            )
            for item in payload.claims
        ],
        "action_guidance": [
            _action_guidance(item) for item in payload.action_guidance
        ],
    }


def _professional_lens_payload(
    payload: ProfessionalLensViewPayload,
) -> dict[str, Any]:
    return {
        "schema": AGENT_PROFESSIONAL_LENS_SCHEMA,
        "subject_user_id": payload.subject_user_id,
        "focus_identity": payload.focus_identity,
        "use_contract_kind": payload.use_contract_kind,
        "allowed_uses": list(payload.allowed_uses),
        "forbidden_uses": list(payload.forbidden_uses),
        "method_claims": [
            _evidence_claim(item) for item in payload.method_claims
        ],
        "precedence": payload.precedence,
    }


def _work_facts(facts: Mapping[str, Any]) -> dict[str, Any]:
    projected = deepcopy(dict(facts))
    schema = projected.get("schema")
    if schema in _PASSTHROUGH_WORK_FACT_SCHEMAS:
        return projected
    if schema != "matched_work_summary_facts.v2":
        raise AssistDomainError("assist_agent_work_facts_schema_invalid")
    for field in _MATCHED_WORK_AUTHORITY_FIELDS:
        projected.pop(field, None)
    projected["schema"] = AGENT_MATCHED_WORK_SUMMARY_SCHEMA
    return projected


def _query_facts(query_closure: Mapping[str, Any]) -> dict[str, Any]:
    closure = dict(query_closure)
    if not closure:
        return {}
    schema = closure.get("schema")
    if schema == "public_work_query_closure.v2":
        fields = (
            "analysis_kind",
            "coverage_complete",
            "answer_ready",
            "total_work_packages",
            "unfinished_work_packages",
            "formal_status_counts",
            "dependency_root_count",
            "dependency_root_ids",
            "unique_entry",
            "direct_successors",
            "must_not_claim",
            "reasons",
        )
        return {
            "schema": AGENT_PRIORITY_QUERY_FACTS_SCHEMA,
            **{field: deepcopy(closure[field]) for field in fields},
        }
    if schema == "work_query_summary_closure.v2":
        fields = (
            "analysis_kind",
            "coverage_complete",
            "answer_ready",
            "result_extent",
            "matched_total",
            "enumerated_item_count",
            "enumeration_complete",
            "continuation_pending",
            "truncation",
            "must_not_claim",
        )
        return {
            "schema": AGENT_QUERY_SUMMARY_FACTS_SCHEMA,
            **{field: deepcopy(closure[field]) for field in fields},
        }
    raise AssistDomainError("assist_agent_query_closure_schema_invalid")


def project_work_application_item(
    item: WorkApplicationItem,
) -> dict[str, Any]:
    """Expose typed work meaning without an Exact Read selector."""

    return {
        "schema": AGENT_WORK_APPLICATION_ITEM_SCHEMA,
        "detail_ref": item.item_id,
        "item_kind": item.item_kind,
        "title": item.title,
        "summary": item.summary,
        "facts": _work_facts(item.facts),
        "allowed_actions": list(item.allowed_actions),
        "boundaries": list(item.boundaries),
    }


def project_work_application_view(
    payload: WorkApplicationViewPayload,
) -> dict[str, Any]:
    """Project one internal Work View into an Agent reasoning surface.

    Work View Token, selectors, proof digests and delivery fingerprints remain
    in the persisted Cursor/Binding.  The Agent receives only semantic query
    closure facts and typed work facts.  Authoritative object ids inside those
    facts remain available for a *new* explicit typed focus.
    """

    return {
        "schema": AGENT_WORK_APPLICATION_VIEW_SCHEMA,
        "items": [project_work_application_item(item) for item in payload.items],
        "query_facts": _query_facts(payload.query_closure),
    }


def _conflict_fact(fact: ConflictFact) -> dict[str, Any]:
    return {
        "source_kind": fact.source_kind,
        "source_ref": fact.source_ref,
        "claim": fact.claim,
    }


def _conflict_item(item: ConflictItem) -> dict[str, Any]:
    return {
        "conflict_type": item.conflict_type,
        "summary": item.summary,
        "current_fact": _conflict_fact(item.current_fact),
        "authoritative_fact": _conflict_fact(item.authoritative_fact),
        "impact": item.impact,
        "options": list(item.options),
        "resolution_required": item.resolution_required,
        "user_question": item.user_question,
    }


def _conflict_payload(payload: ConflictViewPayload) -> dict[str, Any]:
    return {
        "schema": AGENT_CONFLICT_VIEW_SCHEMA,
        "conflicts": [_conflict_item(item) for item in payload.conflicts],
    }


def project_consumption_envelope(
    envelope: ConsumptionEnvelope,
    *,
    claim_binding_refs: Mapping[str, tuple[str, ...]] | None = None,
    source_reads: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Return the only payload shape intended for Agent consumption."""

    payload = envelope.payload
    if isinstance(payload, EvidenceClaimsPayload):
        design_claim_binding_refs = (
            claim_binding_refs or {}
            if envelope.profile_id == "design_decision.v1"
            and envelope.freshness == "current"
            else {}
        )
        projected_payload = _evidence_payload(
            payload,
            claim_binding_refs=design_claim_binding_refs,
            source_reads=source_reads or {},
        )
    elif isinstance(payload, ProfessionalLensViewPayload):
        projected_payload = _professional_lens_payload(payload)
    elif isinstance(payload, WorkApplicationViewPayload):
        projected_payload = project_work_application_view(payload)
    elif isinstance(payload, ConflictViewPayload):
        projected_payload = _conflict_payload(payload)
    else:  # pragma: no cover - ConsumptionEnvelope already closes this union.
        raise AssistDomainError("assist_agent_delivery_payload_invalid")
    return {
        "schema": AGENT_CONSUMPTION_ENVELOPE_SCHEMA,
        "detail_ref": envelope.envelope_id,
        "payload_type": envelope.payload_type,
        "capability": envelope.capability,
        "authority_domain": envelope.authority_domain,
        "freshness": envelope.freshness,
        "confidence": envelope.confidence,
        "applies_to": list(envelope.applies_to),
        "action_delta": envelope.action_delta,
        "must_not_claim": list(envelope.must_not_claim),
        "payload": projected_payload,
    }


def project_agent_diagnostics(
    values: tuple[dict[str, Any], ...],
) -> list[dict[str, Any]]:
    """Expose outcome meaning without internal evidence or delivery ids."""

    return [
        {
            field: deepcopy(item[field])
            for field in _AGENT_DIAGNOSTIC_FIELDS
            if field in item
        }
        for item in values
    ]


def project_active_mode(mode: ModeInstance) -> dict[str, Any]:
    if mode.state != "active":
        raise AssistDomainError("assist_agent_delivery_mode_not_active")
    payload = mode.payload
    if isinstance(payload, ProfessionalLensModePayload):
        projected_payload = {
            "subject_user_id": payload.subject_user_id,
            "focus_identity": payload.focus_identity,
            "allowed_uses": list(payload.allowed_uses),
            "forbidden_uses": list(payload.forbidden_uses),
            "precedence": payload.precedence,
        }
    elif isinstance(payload, ProjectContextGuardModePayload):
        projected_payload = {
            "workspace_id": payload.workspace_id,
            "context_types": list(payload.context_types),
            "precedence": payload.precedence,
        }
    else:  # pragma: no cover - ModeInstance closes this union.
        raise AssistDomainError("assist_agent_delivery_mode_payload_invalid")
    return {
        "schema": AGENT_ACTIVE_MODE_SCHEMA,
        "mode_kind": mode.mode_kind,
        "state": mode.state,
        "targets": mode.targets.to_dict(),
        "activation_source": mode.activation_source,
        "allowed_outputs": list(mode.allowed_outputs),
        "expires_on": list(mode.expires_on),
        "payload": projected_payload,
    }


def project_mode_update(
    mode: ModeInstance,
    *,
    operation: str,
    output_use: str,
) -> dict[str, Any]:
    if operation not in {"activate", "pause", "close"}:
        raise AssistDomainError("assist_agent_mode_update_operation_invalid")
    payload = mode.payload
    if not isinstance(payload, ProfessionalLensModePayload):
        raise AssistDomainError("assist_agent_mode_update_kind_invalid")
    subject = {
        "subject_user_id": payload.subject_user_id,
        "focus_identity": payload.focus_identity,
        "allowed_uses": list(payload.allowed_uses),
        "forbidden_uses": list(payload.forbidden_uses),
        "precedence": payload.precedence,
    }
    applicable = bool(
        mode.state == "active" and output_use in payload.allowed_uses
    )
    outcome = {
        ("activate", "pending_delivery"): "activated_for_future_use",
        ("activate", "active"): "activated",
        ("pause", "paused"): "paused",
        ("close", "closed"): "closed",
    }.get((operation, mode.state), "state_updated")
    return {
        "schema": AGENT_MODE_UPDATE_SCHEMA,
        "mode_kind": mode.mode_kind,
        "operation": operation,
        "outcome": outcome,
        "state": mode.state,
        "current_output_applicable": applicable,
        "boundary": subject,
    }


__all__ = [
    "AGENT_ACTIVE_MODE_SCHEMA",
    "AGENT_MODE_UPDATE_SCHEMA",
    "AGENT_CONSUMPTION_ENVELOPE_SCHEMA",
    "AGENT_WORK_APPLICATION_ITEM_SCHEMA",
    "AGENT_WORK_APPLICATION_VIEW_SCHEMA",
    "project_active_mode",
    "project_mode_update",
    "project_agent_diagnostics",
    "project_consumption_envelope",
    "project_work_application_item",
    "project_work_application_view",
]
