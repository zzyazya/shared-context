from __future__ import annotations


def canonical_agent_name(value: object) -> str:
    """Return the single storage and routing spelling for an Agent host.

    Host integrations must send their installed product identifier (for
    example ``claude-code``). Unknown spellings remain unknown instead of
    being guessed into another host's identity partition.
    """

    return str(value or "unknown").strip().casefold()


__all__ = ["canonical_agent_name"]
