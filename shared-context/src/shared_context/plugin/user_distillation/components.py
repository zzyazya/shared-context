from __future__ import annotations

from typing import Any, Mapping

from .models import KnowledgeCardDraft


def knowledge_card_from_local_asset(
    asset: Any,
    content: str,
    method_components: list[dict[str, Any]],
    created_at: str,
) -> KnowledgeCardDraft:
    """Rehydrate the exact local User card shape for deterministic revisions."""

    manifest = dict(asset.manifest)
    return KnowledgeCardDraft(
        local_resource_id=asset.local_resource_id,
        owner_user_id=asset.owner_user_id,
        resource_type=asset.resource_type,
        title=str(manifest.get("title", "")),
        summary=str(manifest.get("summary", "")),
        work_domain=str(manifest.get("work_domain", "")),
        candidate_anchor=str(manifest.get("candidate_anchor", "")),
        candidate_identity=str(manifest.get("candidate_identity", "")),
        content_body=content,
        scope_applications=list(manifest.get("scope_applications", [])),
        evidence_refs=[str(item) for item in manifest.get("evidence_refs", [])],
        source_workspace_ids=[
            str(item) for item in manifest.get("source_workspace_ids", [])
        ],
        transferable_application_contexts=[
            str(item)
            for item in manifest.get(
                "transferable_application_contexts", []
            )
        ],
        origin_examples=[
            str(item) for item in manifest.get("origin_examples", [])
        ],
        person_specific_delta=str(
            manifest.get("person_specific_delta", "")
        ),
        domain_tags=[str(item) for item in manifest.get("domain_tags", [])],
        problem_types=[str(item) for item in manifest.get("problem_types", [])],
        question_types=[
            str(item) for item in manifest.get("question_types", [])
        ],
        future_use_questions=[
            str(item) for item in manifest.get("future_use_questions", [])
        ],
        relation_refs=[
            dict(item)
            for item in manifest.get("relation_refs", [])
            if isinstance(item, Mapping)
        ],
        method_components=method_components,
        claim_basis=str(manifest.get("claim_basis", "observed_pattern")),
        confirmation_state="inferred",
        maintenance_state=str(manifest.get("maintenance_state", "clean")),
        lifecycle_status=str(manifest.get("lifecycle_status", "active")),
        extraction_confidence=float(
            manifest.get("extraction_confidence", 0.0) or 0.0
        ),
        created_at=created_at,
    )


__all__ = [
    "knowledge_card_from_local_asset",
]
