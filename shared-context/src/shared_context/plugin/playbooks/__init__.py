"""v4 Personal Workflow Playbooks plugin package.

Replaces the legacy 20k-line ``plugin/user_distillation`` pipeline with a lean,
high-signal workflow-trace extractor and single-pass anti-fluff distiller.
"""

from .engine import PlaybookCursorStore, PlaybooksRouteEngine, passes_fast_filter
from .llm import PlaybookDistillerLLM
from .trace_extractor import (
    discover_workspace_transcript_files,
    extract_trace_from_inbox_events,
    extract_trace_from_jsonl,
)

__all__ = [
    "PlaybookCursorStore",
    "PlaybookDistillerLLM",
    "PlaybooksRouteEngine",
    "discover_workspace_transcript_files",
    "extract_trace_from_inbox_events",
    "extract_trace_from_jsonl",
    "passes_fast_filter",
]
