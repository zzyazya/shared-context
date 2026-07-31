from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Mapping, Protocol, Sequence

from ....contracts.utils import sha256_text, stable_id
from .contracts import (
    EVIDENCE_GRAPH_SCHEMA,
    ComposerContractError,
    ResolvedSourceEvidence,
    SourceReceipt,
    WorkFact,
    canonical_json,
)


class WorkFactExtractorPort(Protocol):
    def extract(
        self,
        evidence: ResolvedSourceEvidence,
    ) -> Sequence[Mapping[str, Any]]: ...


class StructuredEvidenceFactExtractor:
    """Reads already-structured facts from an authorized source projection.

    Plain text is deliberately not guessed here.  A Local LLM adapter can
    implement ``WorkFactExtractorPort`` for text sources, while this extractor
    provides a deterministic path for Host/Artifact/Progress projections that
    already expose closed ``work_facts``.
    """

    def extract(
        self,
        evidence: ResolvedSourceEvidence,
    ) -> Sequence[Mapping[str, Any]]:
        content = evidence.content
        if not isinstance(content, Mapping):
            raise ComposerContractError("structured_work_facts_mapping_required")
        if set(content) != {"work_facts"}:
            raise ComposerContractError("structured_work_facts_fields_invalid")
        facts = content["work_facts"]
        if (
            isinstance(facts, (str, bytes, bytearray))
            or not isinstance(facts, Sequence)
        ):
            raise ComposerContractError("structured_work_facts_array_required")
        if len(facts) > 100:
            raise ComposerContractError("structured_work_facts_too_many")
        result: list[Mapping[str, Any]] = []
        for item in facts:
            if not isinstance(item, Mapping):
                raise ComposerContractError("structured_work_fact_mapping_required")
            result.append(item)
        return result


@dataclass(frozen=True)
class ExcludedFact:
    source_receipt_id: str
    fact_id: str
    reason: str

    def to_dict(self) -> dict[str, str]:
        return {
            "source_receipt_id": self.source_receipt_id,
            "fact_id": self.fact_id,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class EvidenceNode:
    evidence_id: str
    source_handle_id: str
    source_receipt_id: str
    source_kind: str
    content_digest: str
    actor_attribution_basis: str
    actor_user_id: str
    project_binding: str
    observed_at: str
    authority_class: str
    route_scope: str
    facts: tuple[WorkFact, ...]
    contradicts: tuple[tuple[str, str], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "evidence_id": self.evidence_id,
            "source_handle_id": self.source_handle_id,
            "source_receipt_id": self.source_receipt_id,
            "source_kind": self.source_kind,
            "content_digest": self.content_digest,
            "actor_attribution_basis": self.actor_attribution_basis,
            "actor_user_id": self.actor_user_id,
            "project_binding": self.project_binding,
            "observed_at": self.observed_at,
            "authority_class": self.authority_class,
            "route_scope": self.route_scope,
            "facts": [item.to_dict() for item in self.facts],
            "contradicts": [
                {"from_fact_id": source, "to_fact_id": target}
                for source, target in self.contradicts
            ],
        }


@dataclass(frozen=True)
class SourceEvidenceGraph:
    schema: str
    project_id: str
    graph_digest: str
    nodes: tuple[EvidenceNode, ...]
    excluded_facts: tuple[ExcludedFact, ...]
    extraction_failures: tuple[dict[str, str], ...]

    def iter_facts(self) -> tuple[tuple[WorkFact, EvidenceNode], ...]:
        return tuple(
            (fact, node) for node in self.nodes for fact in node.facts
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "project_id": self.project_id,
            "graph_digest": self.graph_digest,
            "nodes": [item.to_dict() for item in self.nodes],
            "excluded_facts": [item.to_dict() for item in self.excluded_facts],
            "extraction_failures": list(self.extraction_failures),
        }


class EvidenceGraphBuilder:
    def __init__(self, extractor: WorkFactExtractorPort) -> None:
        self._extractor = extractor

    def build(
        self,
        sources: tuple[ResolvedSourceEvidence, ...],
        *,
        project_id: str,
    ) -> SourceEvidenceGraph:
        nodes: list[EvidenceNode] = []
        exclusions: list[ExcludedFact] = []
        extraction_failures: list[dict[str, str]] = []
        seen_source_receipts: set[str] = set()
        for source in sources:
            receipt = source.receipt
            if receipt.project_id != project_id:
                raise ComposerContractError("evidence_graph_project_mismatch")
            if receipt.source_receipt_id in seen_source_receipts:
                raise ComposerContractError("evidence_graph_source_receipt_duplicate")
            seen_source_receipts.add(receipt.source_receipt_id)
            accepted: list[WorkFact] = []
            try:
                raw_facts = self._extractor.extract(source)
                if len(raw_facts) > 100:
                    raise ComposerContractError(
                        "evidence_graph_source_fact_limit_exceeded"
                    )
                for raw in raw_facts:
                    fact = WorkFact.from_dict(raw, source_receipt=receipt)
                    exclusion = _authority_exclusion(fact, receipt)
                    if exclusion:
                        exclusions.append(
                            ExcludedFact(
                                receipt.source_receipt_id,
                                fact.fact_id,
                                exclusion,
                            )
                        )
                        continue
                    accepted.append(fact)
            except Exception as exc:
                accepted = []
                extraction_failures.append(
                    {
                        "handle_id": receipt.handle_id,
                        "handle_kind": receipt.handle_kind,
                        "category": "extraction_failed",
                        "reason": _safe_extraction_reason(str(exc)),
                    }
                )
            evidence_id = stable_id(
                "evidence",
                canonical_json(
                    {
                        "receipt": receipt.source_receipt_id,
                        "digest": receipt.resolved_content_digest,
                        "fact_ids": [item.fact_id for item in accepted],
                    }
                ),
            )
            nodes.append(
                EvidenceNode(
                    evidence_id=evidence_id,
                    source_handle_id=receipt.handle_id,
                    source_receipt_id=receipt.source_receipt_id,
                    source_kind=receipt.handle_kind,
                    content_digest=receipt.resolved_content_digest,
                    actor_attribution_basis=receipt.actor_attribution_basis,
                    actor_user_id=receipt.actor_user_id,
                    project_binding=receipt.project_id,
                    observed_at=receipt.source_observed_at,
                    authority_class=receipt.authority_class,
                    route_scope=receipt.route_scope,
                    facts=tuple(accepted),
                    contradicts=(),
                )
            )
        known_fact_ids = {
            fact.fact_id for node in nodes for fact in node.facts
        }
        final_nodes: list[EvidenceNode] = []
        for node in nodes:
            edges = sorted(
                {
                    (fact.fact_id, target)
                    for fact in node.facts
                    for target in fact.contradicts_fact_ids
                    if target in known_fact_ids and target != fact.fact_id
                }
            )
            final_nodes.append(
                EvidenceNode(**{**node.__dict__, "contradicts": tuple(edges)})
            )
        graph_material = {
            "project_id": project_id,
            "nodes": [item.to_dict() for item in final_nodes],
            "excluded": [item.to_dict() for item in exclusions],
            "extraction_failures": extraction_failures,
        }
        return SourceEvidenceGraph(
            EVIDENCE_GRAPH_SCHEMA,
            project_id,
            stable_id("evidence_graph", canonical_json(graph_material)),
            tuple(final_nodes),
            tuple(exclusions),
            tuple(extraction_failures),
        )


def _authority_exclusion(fact: WorkFact, receipt: SourceReceipt) -> str:
    route = receipt.route_scope.casefold()
    if receipt.authority_class == "handbook_non_authoritative" or any(
        token in route for token in ("handbook", "user_distillation", "professional_lens")
    ):
        return "handbook_cannot_produce_catalog_facts"

    catalog_fact = fact.fact_kind in {
        "workstream",
        "feature",
        "work_package",
        "catalog_update",
    }
    if receipt.authority_class in {
        "agent_report",
        "development_evidence",
        "supporting_only",
    } and catalog_fact:
        return "non_authoritative_source_cannot_create_or_update_catalog"

    role_fields = {
        "primary_owner_user_id",
        "participant_user_ids",
        "coordinator_user_ids",
        "contributor_user_ids",
        "reviewer_user_ids",
        "tester_user_ids",
        "acceptance_owner_user_ids",
        "verification_owner_user_ids",
    }
    if receipt.authority_class == "formal_project_resource" and set(
        fact.fields
    ).intersection(role_fields):
        return "formal_resource_cannot_infer_personnel_responsibility"

    if receipt.authority_class == "member_self_statement":
        if fact.fact_kind in {"workstream", "feature"}:
            return "member_self_statement_scope_exceeded"
        assigned_users: set[str] = set()
        for field in role_fields:
            value = fact.fields.get(field)
            if isinstance(value, str) and value:
                assigned_users.add(value)
            elif isinstance(value, Sequence) and not isinstance(
                value, (str, bytes, bytearray)
            ):
                assigned_users.update(str(item) for item in value)
        if assigned_users and assigned_users != {receipt.actor_user_id}:
            return "member_self_statement_cannot_assign_other_users"
        if catalog_fact and not receipt.actor_user_id:
            return "member_self_statement_actor_required"

    return ""


def _safe_extraction_reason(reason: str) -> str:
    value = str(reason or "").strip()
    if (
        value
        and len(value) <= 192
        and all(
            character.islower()
            or character.isdigit()
            or character in "_:.-,"
            for character in value
        )
    ):
        return value
    return (
        "source_extraction_failed:"
        + sha256_text(value).removeprefix("sha256:")[:16]
    )


__all__ = [
    "EvidenceGraphBuilder",
    "EvidenceNode",
    "ExcludedFact",
    "SourceEvidenceGraph",
    "StructuredEvidenceFactExtractor",
    "WorkFactExtractorPort",
]
