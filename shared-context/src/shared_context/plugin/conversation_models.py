from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any


@dataclass
class TranscriptSource:
    source_id: str
    agent_name: str
    locator: str
    workspace_id: str
    end_cursor: int
    binding_evidence: list[str] = field(default_factory=list)
    modified_at_ns: int = 0
    size_bytes: int = 0
    access_status: str = "readable"
    unavailable_reason: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass
class TranscriptMessage:
    cursor: int
    role: str
    text: str
    content_hash: str
    timestamp: str = ""
    actor_user_id: str = ""
    authenticated_endpoint_id: str = ""
    attribution_status: str = ""
    quoted_or_forwarded: bool = False
    captured_at_epoch: int = 0


@dataclass
class TranscriptChunk:
    source: TranscriptSource
    cursor_from: int
    cursor_to: int
    messages: list[TranscriptMessage]
    content_hash: str
    truncated: bool = False
    coverage: dict[str, Any] = field(default_factory=dict)

    @property
    def text(self) -> str:
        return "\n\n".join(f"[{message.role}] {message.text}" for message in self.messages)


@dataclass
class ResolverCoverage:
    agent_name: str
    status: str
    source_count: int = 0
    unavailable_reason: str = ""
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class SourceInventory:
    sources: list[TranscriptSource] = field(default_factory=list)
    coverage: list[ResolverCoverage] = field(default_factory=list)
    inventory_hash: str = ""
