from __future__ import annotations

import os
import re
import stat
from collections import OrderedDict
from dataclasses import dataclass
from heapq import nsmallest
from pathlib import Path, PurePosixPath
from sys import getsizeof
from threading import Lock
from typing import Callable

from ..contracts.models import (
    LocalPolicies,
    ReadResult,
    ResourceManifest,
    WorkspaceRecord,
)
from ..contracts.policy import PolicyError, PolicyGate
from ..contracts.query import validate_search_query
from ..contracts.utils import sha256_bytes, text_summary

DISCOVERY_EXCLUDE_DIRS = {
    ".git",
    ".hg",
    ".svn",
    ".ctx",
    ".share-context",
    ".shared-context",
    ".pytest_cache",
    ".venv",
    "__pycache__",
    "bin",
    "build",
    "bundles",
    "dist",
    "library",
    "logs",
    "node_modules",
    "obj",
    "target",
    "temp",
    "tmp",
    "venv",
}
AGENT_CONTEXT_DIRS = {".agents", ".codemaker"}
ALLOWED_HIDDEN_CONTEXT_DIRS = AGENT_CONTEXT_DIRS | {".claude", ".codex", ".cursor", ".github"}
CONTEXT_DIRECTORY_TYPES = {
    "rule": "project_rule",
    "rules": "project_rule",
    "skill": "project_skill",
    "skills": "project_skill",
    "workflow": "workflow",
    "workflows": "workflow",
}
DEFAULT_CONTEXT_PATTERNS = [
    "AGENTS.md",
    "**/AGENTS.md",
    "CLAUDE.md",
    "**/CLAUDE.md",
    ".cursor/rules/**/*.mdc",
    "**/.cursor/rules/**/*.mdc",
    ".cursor/skills/**/*",
    "**/.cursor/skills/**/*",
    ".cursor/workflows/**/*",
    "**/.cursor/workflows/**/*",
    ".codex/skills/*/SKILL.md",
    "**/.codex/skills/*/SKILL.md",
    ".codex/workflows/**/*",
    "**/.codex/workflows/**/*",
    ".agents/**/*",
    "**/.agents/**/*",
    ".codemaker/**/*",
    "**/.codemaker/**/*",
    ".claude/commands/**/*.md",
    ".claude/agents/**/*.md",
    "**/.claude/commands/**/*.md",
    "**/.claude/agents/**/*.md",
    ".github/copilot-instructions.md",
    "**/.github/copilot-instructions.md",
]
SECRET_PATTERNS = [
    re.compile(r"(?i)(api[_-]?key|secret|token|password)\s*[:=]\s*['\"]?[A-Za-z0-9_\-]{16,}"),
    re.compile(r"sk-[A-Za-z0-9]{20,}"),
]
MAX_PROGRESSIVE_SOURCE_BYTES = 64 * 1024 * 1024
MAX_PROGRESSIVE_PAGE_LINES = 500
MAX_PROGRESSIVE_SOURCE_LINES = 1_000_000
MAX_TEXT_SNAPSHOT_CACHE_BYTES = 96 * 1024 * 1024


@dataclass(frozen=True)
class ContextFileInventory:
    paths: tuple[Path, ...]
    complete: bool
    error_codes: tuple[str, ...]
    error_count: int


@dataclass(frozen=True)
class SourceTextSnapshot:
    text: str
    lines: tuple[str, ...]
    total_bytes: int
    content_digest: str = ""


_snapshot_cache: OrderedDict[str, tuple[SourceTextSnapshot, int]] = OrderedDict()
_snapshot_cache_lock = Lock()
_snapshot_cache_bytes = 0


class SourceReadError(RuntimeError):
    pass


class SensitiveSourceError(SourceReadError):
    pass


class LocalSourceReader:
    def __init__(self, policies: LocalPolicies):
        self.policies = policies
        self.gate = PolicyGate(policies)

    def read_source_resource(
        self,
        resource: ResourceManifest,
        workspace: WorkspaceRecord | None,
        load_mode: str = "full_text",
    ) -> ReadResult:
        if resource.content_strategy.mode == "reference_only":
            return ReadResult("summary_only", resource.resource_id, reason="reference_only", loaded_mode="summary")
        if load_mode == "summary" or "full_text" not in resource.content_strategy.allowed_load_modes:
            return ReadResult(
                "readable_now",
                resource.resource_id,
                content=resource.content_index.summary,
                content_hash=resource.source.last_known_hash,
                loaded_mode="summary",
                source_boundary="manifest_summary",
            )
        if resource.content_strategy.mode != "source_read" and resource.content_strategy.mode != "snapshot_authorized":
            return ReadResult("needs_permission", resource.resource_id, reason="requires_broker", loaded_mode=load_mode)
        locator = resource.source.locator
        if not locator:
            return ReadResult("missing", resource.resource_id, reason="locator_missing", loaded_mode=load_mode)
        try:
            snapshot = self._read_snapshot(resource, workspace)
            page = progressive_line_page(
                snapshot,
                start_line=1,
                line_count=MAX_PROGRESSIVE_PAGE_LINES,
                max_bytes=self._response_limit(resource),
            )
        except SensitiveSourceError:
            return ReadResult(
                "forbidden",
                resource.resource_id,
                reason="sensitive_content_detected",
                loaded_mode=load_mode,
            )
        except (OSError, UnicodeError, PolicyError, SourceReadError) as exc:
            return ReadResult("needs_permission", resource.resource_id, reason=str(exc), loaded_mode=load_mode)
        return ReadResult(
            "readable_now",
            resource.resource_id,
            content=page["content"],
            content_hash=(
                resource.source.last_known_hash
                or snapshot.content_digest
            ),
            loaded_mode="full_text",
            source_boundary="local_sidecar_source_read",
            truncated=bool(page["truncated"]),
            source_complete=True,
            content_complete=bool(page["content_complete"]),
            at_source_end=bool(page["at_source_end"]),
            start_line=int(page["start_line"]),
            end_line=int(page["end_line"]),
            total_lines=int(page["total_lines"]),
            next_start_line=int(page["next_start_line"]),
            returned_bytes=int(page["returned_bytes"]),
            source_total_bytes=snapshot.total_bytes,
            reason=(
                ""
                if page["content_complete"]
                else "source_content_partial_use_next_start_line"
            ),
        )

    def read_source_resource_slice(
        self,
        resource: ResourceManifest,
        workspace: WorkspaceRecord | None,
        operation: str = "summary",
        query: str = "",
        start_line: int = 1,
        line_count: int = 80,
        max_results: int = 20,
    ) -> dict:
        try:
            operation = normalize_read_operation(operation)
        except ValueError:
            return {
                "status": "forbidden",
                "resource_id": resource.resource_id,
                "operation": str(operation or ""),
                "reason": "unsupported_read_operation",
                "does_not_expose_path": True,
            }
        if operation == "summary":
            return {
                "status": "readable_now",
                "resource_id": resource.resource_id,
                "operation": operation,
                "loaded_mode": "summary",
                "content": resource.content_index.summary,
                "content_hash": resource.source.last_known_hash,
                "source_boundary": "manifest_summary",
                "does_not_expose_path": True,
            }
        query_contract = None
        if operation == "search":
            try:
                query_contract = validate_search_query(
                    query,
                    allow_empty=False,
                    reason_prefix="resource_read_query",
                )
            except ValueError as exc:
                return {
                    "status": "forbidden",
                    "resource_id": resource.resource_id,
                    "operation": operation,
                    "reason": str(exc),
                    "source_boundary": "query_validation",
                }
        try:
            snapshot = self._read_snapshot(resource, workspace)
        except SensitiveSourceError:
            return {
                "status": "forbidden",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "sensitive_content_detected",
                "loaded_mode": operation,
                "source_boundary": "local_sidecar_source_read",
                "content_hash": resource.source.last_known_hash,
            }
        except (OSError, UnicodeError, PolicyError, SourceReadError) as exc:
            return {
                "status": "needs_permission",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": str(exc),
                "loaded_mode": operation,
                "source_boundary": "local_sidecar_source_read",
                "content_hash": resource.source.last_known_hash,
            }
        content_hash = (
            resource.source.last_known_hash
            or snapshot.content_digest
        )
        if operation == "full_text":
            page = progressive_line_page(
                snapshot,
                start_line=start_line,
                line_count=line_count,
                max_bytes=self._response_limit(resource),
            )
            return {
                "status": "readable_now",
                "resource_id": resource.resource_id,
                "operation": operation,
                "loaded_mode": "full_text",
                "content": page["content"],
                "content_hash": content_hash,
                "source_boundary": "local_sidecar_source_read",
                "does_not_expose_path": True,
                **page,
                "source_complete": True,
                "source_total_bytes": snapshot.total_bytes,
                "must_not_infer_source_end": not bool(
                    page["at_source_end"]
                ),
            }
        if operation == "line_range":
            page = progressive_line_page(
                snapshot,
                start_line=start_line,
                line_count=line_count,
                max_bytes=self._response_limit(resource),
            )
            selected = [
                {
                    "line_number": line_number,
                    "text": snapshot.lines[line_number - 1],
                }
                for line_number in range(
                    int(page["start_line"]),
                    int(page["end_line"]) + 1,
                )
            ]
            return {
                "status": "readable_now",
                "resource_id": resource.resource_id,
                "operation": operation,
                "loaded_mode": "line_range",
                "start_line": page["start_line"],
                "end_line": page["end_line"],
                "line_count": len(selected),
                "lines": selected,
                "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in selected),
                "content_hash": content_hash,
                "source_boundary": "local_sidecar_source_read",
                "does_not_expose_path": True,
                "truncated": page["truncated"],
                "source_complete": True,
                "content_complete": page["content_complete"],
                "at_source_end": page["at_source_end"],
                "total_lines": page["total_lines"],
                "next_start_line": page["next_start_line"],
                "returned_bytes": len(
                    "\n".join(
                        f"{item['line_number']}: {item['text']}"
                        for item in selected
                    ).encode("utf-8")
                ),
                "source_total_bytes": snapshot.total_bytes,
                "range_complete": page["range_complete"],
                "must_not_infer_source_end": not bool(
                    page["at_source_end"]
                ),
            }
        assert query_contract is not None
        max_hits = min(50, max(1, int(max_results or 20)))
        match_count = 0

        def scored_lines():
            nonlocal match_count
            for index, line in enumerate(snapshot.lines, start=1):
                folded = line.casefold()
                score = sum(1 for term in query_contract.terms if term in folded)
                if score:
                    match_count += 1
                    yield -score, index

        best_matches = nsmallest(max_hits, scored_lines())
        matches: list[dict[str, str | int]] = []
        response_bytes = 0
        response_limit = self._response_limit(resource)
        for _, line_number in best_matches:
            item = {"line_number": line_number, "text": snapshot.lines[line_number - 1]}
            rendered = f"{item['line_number']}: {item['text']}"
            item_bytes = len(rendered.encode("utf-8")) + (
                1 if matches else 0
            )
            if response_bytes + item_bytes > response_limit:
                break
            matches.append(item)
            response_bytes += item_bytes
        matches.sort(key=lambda item: int(item["line_number"]))
        truncated = len(matches) < match_count
        return {
            "status": "readable_now",
            "resource_id": resource.resource_id,
            "operation": operation,
            "loaded_mode": "search",
            "query": query_contract.normalized,
            "matches": matches,
            "match_count": len(matches),
            "total_match_count": match_count,
            "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in matches),
            "content_hash": content_hash,
            "source_boundary": "local_sidecar_source_read",
            "does_not_expose_path": True,
            "truncated": truncated,
            "source_complete": True,
            "content_complete": not truncated,
            "at_source_end": True,
            "total_lines": len(snapshot.lines),
            "next_start_line": 0,
            "returned_bytes": response_bytes,
            "source_total_bytes": snapshot.total_bytes,
            "search_complete": True,
            "must_not_infer_no_more_matches": truncated,
        }

    def _read_snapshot(
        self,
        resource: ResourceManifest,
        workspace: WorkspaceRecord | None,
    ) -> SourceTextSnapshot:
        locator = resource.source.locator
        if not locator:
            raise SourceReadError("locator_missing")
        path = Path(locator)
        roots: list[Path] = []
        if workspace:
            roots.append(Path(workspace.root_path))
        roots.extend(
            Path(item).expanduser()
            for item in self.policies.allowed_personal_asset_roots
        )
        if not roots and resource.space in {"personal", "workspace"}:
            roots.append(path.parent)
        self.gate.validate_local_path(
            path,
            roots=roots,
            workspace=workspace,
        )
        with path.open("rb") as stream:
            before = os.fstat(stream.fileno())
            if before.st_size > MAX_PROGRESSIVE_SOURCE_BYTES:
                raise SourceReadError("source_exceeds_progressive_read_limit")
            raw = stream.read(before.st_size + 1)
            after = os.fstat(stream.fileno())
        if len(raw) != before.st_size or before.st_mtime_ns != after.st_mtime_ns:
            raise SourceReadError("source_changed_during_read")
        return _parsed_snapshot(raw)

    def _response_limit(self, resource: ResourceManifest) -> int:
        return max(
            1,
            min(
                int(resource.content_strategy.max_bytes or 1),
                int(self.policies.max_read_bytes or 1),
            ),
        )


def _parsed_snapshot(raw: bytes) -> SourceTextSnapshot:
    global _snapshot_cache_bytes
    digest = sha256_bytes(raw)
    with _snapshot_cache_lock:
        existing = _snapshot_cache.get(digest)
        if existing is not None:
            _snapshot_cache.move_to_end(digest)
            return existing[0]

    original = raw.decode("utf-8", errors="replace")
    text = original.replace("\r\n", "\n").replace("\r", "\n") if "\r" in original else original
    if contains_secret(text):
        raise SensitiveSourceError("sensitive_content_detected")
    line_separators = "\n\v\f\x1c\x1d\x1e\x85\u2028\u2029"
    line_count = sum(text.count(separator) for separator in line_separators)
    line_count += int(bool(text) and text[-1] not in line_separators)
    if line_count > MAX_PROGRESSIVE_SOURCE_LINES:
        raise SourceReadError("source_exceeds_progressive_line_limit")
    snapshot = SourceTextSnapshot(text, tuple(text.splitlines()), len(raw), digest)
    weight = getsizeof(text) + getsizeof(snapshot.lines) + sum(map(getsizeof, snapshot.lines))
    if weight <= MAX_TEXT_SNAPSHOT_CACHE_BYTES:
        with _snapshot_cache_lock:
            if digest not in _snapshot_cache:
                while _snapshot_cache and _snapshot_cache_bytes + weight > MAX_TEXT_SNAPSHOT_CACHE_BYTES:
                    _, (_, removed_weight) = _snapshot_cache.popitem(last=False)
                    _snapshot_cache_bytes -= removed_weight
                _snapshot_cache[digest] = (snapshot, weight)
                _snapshot_cache_bytes += weight
    return snapshot


def discover_context_inventory(
    root: Path,
    policies: LocalPolicies,
    limit: int = 300,
    cancel_check: Callable[[], None] | None = None,
) -> ContextFileInventory:
    check = cancel_check or (lambda: None)
    check()
    errors: list[str] = []
    try:
        root_stat = root.stat()
    except OSError as exc:
        return ContextFileInventory(
            paths=(),
            complete=False,
            error_codes=(f"root_stat:{type(exc).__name__}",),
            error_count=1,
        )
    if not stat.S_ISDIR(root_stat.st_mode):
        return ContextFileInventory(
            paths=(),
            complete=False,
            error_codes=("root_not_directory",),
            error_count=1,
        )
    patterns = [pattern.replace("\\", "/") for pattern in DEFAULT_CONTEXT_PATTERNS]
    candidates: list[Path] = []

    def record_walk_error(exc: OSError) -> None:
        check()
        errors.append(f"walk:{type(exc).__name__}")

    try:
        walker = os.walk(root, onerror=record_walk_error)
        for dirpath, dirnames, filenames in walker:
            check()
            dirnames[:] = sorted(
                dirname
                for dirname in dirnames
                if not should_prune_dir(dirname)
            )
            for filename in sorted(filenames):
                check()
                path = Path(dirpath) / filename
                if (
                    path.suffix.lower()
                    not in policies.allowed_text_extensions
                ):
                    continue
                rel = display_path(path, root)
                if not is_context_asset(rel, patterns):
                    continue
                candidates.append(path)
    except OSError as exc:
        errors.append(f"walk_iteration:{type(exc).__name__}")

    seen: set[Path] = set()
    keyed: list[tuple[str, str, Path]] = []
    for path in candidates:
        check()
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        display = display_path(path, root)
        keyed.append((display.casefold(), display, path))
    check()
    keyed.sort(key=lambda item: (item[0], item[1]))
    check()
    ordered = [item[2] for item in keyed]
    selected = ordered[:limit] if int(limit) > 0 else ordered
    return ContextFileInventory(
        paths=tuple(selected),
        complete=not errors,
        error_codes=tuple(sorted(set(errors))),
        error_count=len(errors),
    )


def should_prune_dir(dirname: str) -> bool:
    lowered = dirname.lower()
    if lowered in DISCOVERY_EXCLUDE_DIRS:
        return True
    if dirname.startswith(".") and lowered not in ALLOWED_HIDDEN_CONTEXT_DIRS:
        return True
    return False


def is_context_asset(rel: str, patterns: list[str]) -> bool:
    rel_path = PurePosixPath(rel)
    rel_parts = [part.lower() for part in rel_path.parts[:-1]]
    name = rel_path.name.lower()
    if name in {"agents.md", "claude.md"}:
        return True
    if ".cursor" in rel_parts and any(part in rel_parts for part in {"rules", "skills", "workflows"}):
        return True
    if ".codex" in rel_parts and any(part in rel_parts for part in {"skills", "workflows"}):
        return True
    if AGENT_CONTEXT_DIRS.intersection(rel_parts):
        return True
    if ".claude" in rel_parts and any(part in rel_parts for part in {"commands", "agents"}):
        return True
    if rel.lower().endswith(".github/copilot-instructions.md"):
        return True
    if context_directory_resource_type(rel_parts):
        return True
    return any(rel_path.match(pattern) for pattern in patterns)


def context_directory_resource_type(directory_parts: list[str]) -> str:
    for index, part in enumerate(directory_parts):
        if part in AGENT_CONTEXT_DIRS:
            candidates = directory_parts[index + 1 :]
            break
    else:
        candidates = directory_parts[:2]
    for part in candidates:
        if part in CONTEXT_DIRECTORY_TYPES:
            return CONTEXT_DIRECTORY_TYPES[part]
    return ""


def resource_type_for_path(path: Path, rel: str) -> str:
    parts = [part.lower() for part in PurePosixPath(rel).parts[:-1]]
    name = path.name.lower()
    if name == "agents.md" or name == "claude.md" or rel.lower().endswith(".github/copilot-instructions.md"):
        return "project_rule"
    if ".cursor" in parts and "rules" in parts:
        return "cursor_rule"
    if ".cursor" in parts and "skills" in parts:
        return "cursor_skill"
    if ".codex" in parts and "skills" in parts:
        return "codex_skill"
    directory_type = context_directory_resource_type(parts)
    if directory_type:
        return directory_type
    if "workflows" in parts:
        return "workflow"
    if ".claude" in parts and "commands" in parts:
        return "claude_command"
    if ".claude" in parts and "agents" in parts:
        return "claude_agent"
    if AGENT_CONTEXT_DIRS.intersection(parts):
        return "agent_asset"
    return "context_asset"


def tags_for_resource(resource_type: str, rel: str) -> list[str]:
    tags = [resource_type.replace("_", "-")]
    lowered = rel.lower()
    for keyword in ["plan", "review", "test", "deploy", "mcp", "context", "agent", "workflow", "skill"]:
        if keyword in lowered:
            tags.append(keyword)
    return sorted(set(tags))


def intents_for_resource(resource_type: str) -> list[str]:
    if "rule" in resource_type:
        return ["项目规则", "工作约束", "代码风格"]
    if "skill" in resource_type:
        return ["能力复用", "专门流程", "任务执行"]
    if "workflow" in resource_type:
        return ["流程编排", "方案整理", "任务拆解"]
    return ["上下文参考"]


def read_text_limited(path: Path, max_bytes: int) -> str:
    data = path.read_bytes()[:max_bytes]
    return data.decode("utf-8", errors="replace")


def progressive_line_page(
    snapshot: SourceTextSnapshot,
    *,
    start_line: int,
    line_count: int,
    max_bytes: int,
) -> dict[str, object]:
    """Return one bounded whole-line page from a fully addressable source."""

    start = max(1, int(start_line or 1))
    count = min(
        MAX_PROGRESSIVE_PAGE_LINES,
        max(1, int(line_count or MAX_PROGRESSIVE_PAGE_LINES)),
    )
    total_lines = len(snapshot.lines)
    requested_end = min(total_lines, start + count - 1)
    selected: list[str] = []
    returned_bytes = 0
    if start <= total_lines:
        for line_number in range(start, requested_end + 1):
            line = snapshot.lines[line_number - 1]
            encoded_bytes = len(line.encode("utf-8")) + (
                1 if selected else 0
            )
            if returned_bytes + encoded_bytes > max_bytes:
                if not selected:
                    raise SourceReadError(
                        "source_line_exceeds_read_chunk_limit"
                    )
                break
            selected.append(line)
            returned_bytes += encoded_bytes
    end = start + len(selected) - 1 if selected else min(
        total_lines,
        start - 1,
    )
    at_source_end = total_lines == 0 or end >= total_lines
    next_start_line = 0 if at_source_end else end + 1
    return {
        "content": "\n".join(selected),
        "truncated": not at_source_end,
        "content_complete": start == 1 and at_source_end,
        "at_source_end": at_source_end,
        "start_line": start,
        "end_line": end,
        "total_lines": total_lines,
        "next_start_line": next_start_line,
        "returned_bytes": returned_bytes,
        "range_complete": end >= requested_end,
        "continuation_required": not at_source_end,
    }


def contains_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern in SECRET_PATTERNS)


def title_for_path(path: Path, text: str) -> str:
    for line in text.splitlines()[:20]:
        stripped = line.strip()
        if stripped.startswith("#"):
            return stripped.lstrip("#").strip() or path.stem
    return path.stem


def display_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.name


def normalize_read_operation(operation: str) -> str:
    value = str(operation or "")
    if value not in {"summary", "line_range", "search", "full_text"}:
        raise ValueError("unsupported_read_operation")
    return value

