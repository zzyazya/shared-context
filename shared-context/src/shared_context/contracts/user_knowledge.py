from __future__ import annotations


CARD_TYPES = frozenset(
    {
        "user_lexicon_entry",
        "user_judgment_lens",
        "user_method_playbook",
        "user_collaboration_protocol",
    }
)
WORK_DOMAINS = frozenset(
    {"product", "technology", "art", "production_collaboration"}
)
MAINTENANCE_STATES = frozenset({"clean", "conflict", "needs_refresh"})
EVIDENCE_MODES = frozenset(
    {
        "explicit_owner_statement",
        "owner_authored_material",
        "repeated_usage",
        "demonstrated_workflow",
        "outcome_artifact",
        "owner_correction",
    }
)
USER_SCOPE_APPLICATION_LIMIT = 20


__all__ = [
    "CARD_TYPES",
    "EVIDENCE_MODES",
    "MAINTENANCE_STATES",
    "USER_SCOPE_APPLICATION_LIMIT",
    "WORK_DOMAINS",
]
