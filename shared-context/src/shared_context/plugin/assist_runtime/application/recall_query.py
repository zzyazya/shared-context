from __future__ import annotations

from collections.abc import Iterable

from shared_context.contracts.query import (
    SearchQueryContract,
    compose_bounded_search_query,
)

from .contracts import (
    CheckpointDeclaration,
    SEMANTIC_CONTEXT_DEPENDENCIES,
)
from ..profiles.consumption_profiles import DIRECT_SEMANTIC_DEPENDENCIES


def declaration_search_fragments(
    declaration: CheckpointDeclaration,
    *,
    semantic_dependencies: Iterable[str] | None = None,
) -> tuple[str, ...]:
    """Return bounded-recall material in retrieval-value order.

    The primary Feature and Module identify the governed object more reliably
    than a broad natural-language goal, so they survive a tight term budget.
    Direct semantic dependencies are emitted once as central search hints;
    modifiers such as shared_resources never become stand-alone Route hints.
    The goal and natural context gap are reserved before secondary identity
    lists, preventing a large multi-object declaration from crowding them out.
    """

    control_terms = {
        item.casefold() for item in SEMANTIC_CONTEXT_DEPENDENCIES
    }
    declared_dependencies = (
        tuple(semantic_dependencies)
        if semantic_dependencies is not None
        else tuple(
            dict.fromkeys(
                (
                    *declaration.semantic_admission.context_dependencies,
                    *declaration.context_needs,
                )
            )
        )
    )
    direct_dependencies = tuple(
        item
        for item in declared_dependencies
        if item in DIRECT_SEMANTIC_DEPENDENCIES
    )
    natural_context_needs = tuple(
        item
        for item in declaration.context_needs
        if item.strip().casefold() not in control_terms
    )
    features = declaration.task_understanding.features
    modules = declaration.task_understanding.modules
    files = declaration.task_understanding.files
    uncertainties = declaration.uncertainties
    return (
        *features[:1],
        *modules[:1],
        *direct_dependencies,
        declaration.task_understanding.goal,
        *natural_context_needs[:4],
        *uncertainties[:2],
        *files[:2],
        *features[1:9],
        *modules[1:9],
        *files[2:9],
        *natural_context_needs[4:12],
        *uncertainties[2:8],
    )


def compose_declaration_search_query(
    declaration: CheckpointDeclaration,
    *,
    reason_prefix: str,
    semantic_dependencies: Iterable[str] | None = None,
) -> SearchQueryContract:
    return compose_bounded_search_query(
        declaration_search_fragments(
            declaration,
            semantic_dependencies=semantic_dependencies,
        ),
        reason_prefix=reason_prefix,
    )


__all__ = [
    "compose_declaration_search_query",
    "declaration_search_fragments",
]
