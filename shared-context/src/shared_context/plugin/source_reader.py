from __future__ import annotations

import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Callable

from ..contracts.models import (
    LocalPolicies,
    ReadResult,
    ResourceManifest,
    WorkspaceRecord,
)
from ..contracts.policy import PolicyError, PolicyGate
from ..contracts.query import validate_search_query
from ..contracts.utils import sha256_file, text_summary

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
ALLOWED_HIDDEN_CONTEXT_DIRS = {".agents", ".claude", ".codex", ".cursor", ".github"}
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


@dataclass(frozen=True)
class ContextFileInventory:
    paths: tuple[Path, ...]
    complete: bool
    error_codes: tuple[str, ...]
    error_count: int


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
        path = Path(locator)
        roots: list[Path] = []
        if workspace:
            roots.append(Path(workspace.root_path))
        roots.extend(Path(item).expanduser() for item in self.policies.allowed_personal_asset_roots)
        if not roots and resource.space in {"personal", "workspace"}:
            roots.append(path.parent)
        try:
            self.gate.validate_local_path(path, roots=roots, workspace=workspace)
            content = read_text_limited(path, min(resource.content_strategy.max_bytes, self.policies.max_read_bytes))
        except (OSError, UnicodeError, PolicyError) as exc:
            return ReadResult("needs_permission", resource.resource_id, reason=str(exc), loaded_mode=load_mode)
        if contains_secret(content):
            return ReadResult("forbidden", resource.resource_id, reason="sensitive_content_detected", loaded_mode=load_mode)
        return ReadResult(
            "readable_now",
            resource.resource_id,
            content=content,
            content_hash=sha256_file(path, resource.content_strategy.max_bytes),
            loaded_mode="full_text",
            source_boundary="local_sidecar_source_read",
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
        full = self.read_source_resource(resource, workspace, load_mode="full_text")
        if full.status != "readable_now":
            return {
                "status": full.status,
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": full.reason or full.status,
                "loaded_mode": full.loaded_mode,
                "source_boundary": full.source_boundary,
                "content_hash": full.content_hash,
            }
        if operation == "full_text":
            return {
                "status": "readable_now",
                "resource_id": resource.resource_id,
                "operation": operation,
                "loaded_mode": full.loaded_mode,
                "content": full.content,
                "content_hash": full.content_hash,
                "source_boundary": full.source_boundary,
                "does_not_expose_path": True,
            }
        lines = full.content.splitlines()
        if operation == "line_range":
            start = max(1, int(start_line or 1))
            count = min(500, max(1, int(line_count or 80)))
            end = min(len(lines), start + count - 1)
            selected = [
                {"line_number": line_number, "text": lines[line_number - 1]}
                for line_number in range(start, end + 1)
            ]
            return {
                "status": "readable_now",
                "resource_id": resource.resource_id,
                "operation": operation,
                "loaded_mode": "line_range",
                "start_line": start,
                "end_line": end,
                "line_count": len(selected),
                "lines": selected,
                "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in selected),
                "content_hash": full.content_hash,
                "source_boundary": full.source_boundary,
                "does_not_expose_path": True,
            }
        assert query_contract is not None
        max_hits = min(50, max(1, int(max_results or 20)))
        matches: list[dict[str, str | int]] = []
        for index, line in enumerate(lines, start=1):
            folded = line.casefold()
            score = sum(
                1 for term in query_contract.terms if term in folded
            )
            if score:
                matches.append({"line_number": index, "text": line})
                if len(matches) >= max_hits:
                    break
        return {
            "status": "readable_now",
            "resource_id": resource.resource_id,
            "operation": operation,
            "loaded_mode": "search",
            "query": query_contract.normalized,
            "matches": matches,
            "match_count": len(matches),
            "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in matches),
            "content_hash": full.content_hash,
            "source_boundary": full.source_boundary,
            "does_not_expose_path": True,
        }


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
    rel_parts = [part.lower() for part in rel_path.parts]
    name = rel_path.name.lower()
    if name in {"agents.md", "claude.md"}:
        return True
    if ".cursor" in rel_parts and any(part in rel_parts for part in {"rules", "skills", "workflows"}):
        return True
    if ".codex" in rel_parts and any(part in rel_parts for part in {"skills", "workflows"}):
        return True
    if ".agents" in rel_parts:
        return True
    if ".claude" in rel_parts and any(part in rel_parts for part in {"commands", "agents"}):
        return True
    if rel.lower().endswith(".github/copilot-instructions.md"):
        return True
    return any(rel_path.match(pattern) for pattern in patterns)


def resource_type_for_path(path: Path, rel: str) -> str:
    parts = [part.lower() for part in PurePosixPath(rel).parts]
    name = path.name.lower()
    if name == "agents.md" or name == "claude.md" or rel.lower().endswith(".github/copilot-instructions.md"):
        return "project_rule"
    if ".cursor" in parts and "rules" in parts:
        return "cursor_rule"
    if ".cursor" in parts and "skills" in parts:
        return "cursor_skill"
    if ".codex" in parts and "skills" in parts:
        return "codex_skill"
    if "workflows" in parts:
        return "workflow"
    if ".claude" in parts and "commands" in parts:
        return "claude_command"
    if ".claude" in parts and "agents" in parts:
        return "claude_agent"
    if ".agents" in parts:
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

