from __future__ import annotations


ASSIST_OUTPUT_USES = frozenset(
    {
        "plan",
        "implementation",
        "debug",
        "testing",
        "review",
        "explanation",
        "generation",
        "collaboration",
        "question_ordering",
        "decision_support",
        "verification",
    }
)

# A teammate method can help testing, but it can never serve as formal
# verification or completion evidence.
PROFESSIONAL_LENS_ALLOWED_USES = frozenset(
    ASSIST_OUTPUT_USES.difference({"verification"})
)


__all__ = ["ASSIST_OUTPUT_USES", "PROFESSIONAL_LENS_ALLOWED_USES"]
