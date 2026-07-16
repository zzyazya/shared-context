from __future__ import annotations

from pathlib import Path
from typing import Any

from ..contracts.utils import stable_id


LOGICAL_CONVERSATION_CLUSTER_PREFIX = "logical-conversation-cluster"
CORRELATION_BASES = ("native_transcript", "session", "window")
CORRELATION_REF_PREFIXES = {
    "native_transcript": "transcript_",
    "session": "session_",
    "window": "window_",
}


def normalize_conversation_agent(value: str) -> str:
    normalized = str(value or "unknown").strip().lower().replace("_", "-")
    return {
        "claude": "claude-code",
        "claudecode": "claude-code",
    }.get(normalized, normalized)


def native_transcript_ref_id(agent_name: str, path: Path) -> str:
    """Return an opaque, path-stable transcript identity.

    Callers must validate the path before accepting this as a cross-surface
    association.  The raw locator is never returned or persisted here.
    """

    resolved = path.expanduser().resolve()
    return stable_id(
        "transcript",
        f"{normalize_conversation_agent(agent_name)}:{resolved}",
    )


def session_ref_id(agent_name: str, native_session_id: str) -> str:
    if not str(native_session_id).strip():
        return ""
    return stable_id(
        "session",
        f"{normalize_conversation_agent(agent_name)}:{native_session_id}",
    )


def window_ref_id(agent_name: str, native_window_id: str) -> str:
    if not str(native_window_id).strip():
        return ""
    return stable_id(
        "window",
        f"{normalize_conversation_agent(agent_name)}:{native_window_id}",
    )


def validated_identity_refs(value: Any) -> dict[str, str]:
    """Accept only closed, opaque correlation fields.

    Equality of these refs is the sole cross-surface merge signal.  Content
    hashes, timestamps and text are deliberately not accepted.
    """

    if not isinstance(value, dict):
        return {}
    result: dict[str, str] = {}
    for basis in CORRELATION_BASES:
        ref = str(value.get(basis, ""))
        if ref.startswith(CORRELATION_REF_PREFIXES[basis]):
            result[basis] = ref
    return result


def logical_conversation_cluster_ref(
    agent_name: str,
    basis: str,
    correlation_ref: str,
) -> str:
    expected_prefix = CORRELATION_REF_PREFIXES.get(str(basis), "")
    if not expected_prefix or not str(correlation_ref).startswith(expected_prefix):
        raise ValueError("logical_conversation_correlation_ref_invalid")
    return stable_id(
        LOGICAL_CONVERSATION_CLUSTER_PREFIX,
        (
            f"logical-conversation.v1:"
            f"{normalize_conversation_agent(agent_name)}:"
            f"{basis}:{correlation_ref}"
        ),
    )


def isolated_source_cluster_ref(source_ref_id: str) -> str:
    if not str(source_ref_id).strip():
        raise ValueError("logical_conversation_source_ref_required")
    return stable_id(
        LOGICAL_CONVERSATION_CLUSTER_PREFIX,
        f"logical-conversation.v1:isolated-source:{source_ref_id}",
    )
