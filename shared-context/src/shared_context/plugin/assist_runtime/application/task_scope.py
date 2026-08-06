from __future__ import annotations

import json

from shared_context.contracts.utils import sha256_text

from ..domain.evidence_binding import BindingApplicabilityScope
from .contracts import CheckpointDeclaration


def _canonical_json(value: object) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _normalized_entity_values(
    declaration: CheckpointDeclaration,
) -> dict[str, list[str]]:
    understanding = declaration.task_understanding
    return {
        "files": sorted(
            {
                item.replace("\\", "/").casefold()
                for item in understanding.files
            }
        ),
        "modules": sorted({item.casefold() for item in understanding.modules}),
        "features": sorted(
            {item.casefold() for item in understanding.features}
        ),
        "users": sorted({item.casefold() for item in understanding.users}),
    }


def declaration_applicability_scope(
    declaration: CheckpointDeclaration,
) -> BindingApplicabilityScope:
    """Build the one closed scope used by every Binding consumer.

    Every declaration input currently read by ``candidate_applicability`` is
    fenced here.  Entity collections use normalized set semantics so a mere
    ordering change cannot invalidate evidence.  Goal, ordered actions, and
    output target are separately digested so a change in an anti/tool fence
    can never reuse evidence accepted under an earlier task meaning.
    """

    return BindingApplicabilityScope(
        workspace_id=declaration.workspace_ref.workspace_id,
        project_id=declaration.workspace_ref.project_id,
        entity_fingerprint=sha256_text(
            _canonical_json(_normalized_entity_values(declaration))
        ),
        goal_fingerprint=sha256_text(
            declaration.task_understanding.goal.casefold()
        ),
        planned_actions_fingerprint=sha256_text(
            _canonical_json(
                [item.casefold() for item in declaration.planned_actions]
            )
        ),
        # output_use is a consumption-authorization key, not a fact-source
        # applicability input.  Including it here would make every legal
        # plan/review -> verification transition invalidate the very evidence
        # that formal verification must check.
        output_target_fingerprint=sha256_text(
            declaration.consumption_request.output_target.casefold()
        ),
        required_subjects_fingerprint=sha256_text(
            _canonical_json(
                [
                    item.to_dict()
                    for item in declaration.consumption_request.required_subjects
                ]
            )
        ),
        task_phase=declaration.task_understanding.task_phase,
    )


def declaration_entity_fingerprint(
    declaration: CheckpointDeclaration,
) -> str:
    return declaration_applicability_scope(declaration).entity_fingerprint


def applicability_scope_digest(scope: BindingApplicabilityScope) -> str:
    return sha256_text(_canonical_json(scope.to_dict()))


__all__ = [
    "applicability_scope_digest",
    "declaration_applicability_scope",
    "declaration_entity_fingerprint",
]
