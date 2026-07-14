from __future__ import annotations

import os
import re
from pathlib import Path, PurePosixPath
from typing import Iterable

from ..contracts.models import (
    AccessPolicy,
    ContentIndex,
    ContentStrategy,
    Identity,
    LocalPolicies,
    ReadResult,
    ResourceManifest,
    ResourceSource,
    WorkspaceRecord,
)
from ..contracts.policy import PolicyError, PolicyGate
from ..contracts.utils import sha256_file, stable_id, text_summary
from .plugin_llm import LocalExtractionHints, build_local_extraction_hints
from .state import repo_fingerprint_for_path

SOURCE_IDENTITY_SCHEMA_VERSION = "source_identity.v1"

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


class LocalSourceReader:
    def __init__(self, policies: LocalPolicies):
        self.policies = policies
        self.gate = PolicyGate(policies)

    def discover_workspace_assets(
        self,
        workspace: WorkspaceRecord,
        identity: Identity,
        limit: int = 300,
    ) -> list[ResourceManifest]:
        root = Path(workspace.root_path).resolve()
        manifests: list[ResourceManifest] = []
        for path in discover_context_files(root, self.policies, limit=limit):
            manifests.append(self.manifest_for_file(path, root, identity, workspace, space="workspace"))
        return manifests

    def discover_personal_assets(
        self,
        roots: Iterable[Path],
        identity: Identity,
        limit: int = 300,
    ) -> list[ResourceManifest]:
        manifests: list[ResourceManifest] = []
        for raw_root in roots:
            root = raw_root.expanduser().resolve()
            if not root.exists() or not root.is_dir():
                continue
            for path in discover_context_files(root, self.policies, limit=limit):
                manifests.append(self.manifest_for_file(path, root, identity, None, space="personal"))
                if len(manifests) >= limit:
                    return manifests
        return manifests

    def manifest_for_file(
        self,
        path: Path,
        root: Path,
        identity: Identity,
        workspace: WorkspaceRecord | None,
        space: str,
        explicit_artifact: bool = False,
        resource_type_override: str = "",
        local_hints: LocalExtractionHints | None = None,
    ) -> ResourceManifest:
        self.gate.validate_local_path(
            path,
            roots=[root, *[Path(item).expanduser() for item in self.policies.allowed_personal_asset_roots]],
            workspace=workspace,
        )
        text = read_text_limited(path, self.policies.max_read_bytes)
        rel = display_path(path, root)
        asset_kind = str(resource_type_override or resource_type_for_path(path, rel, explicit_artifact))
        source_hash = sha256_file(path, self.policies.max_read_bytes)
        repo_fingerprint = repo_fingerprint_for_path(root)
        source_identity = source_identity_for_resource(
            owner_user_id=identity.user_id,
            space=space,
            repo_fingerprint=repo_fingerprint,
            relative_path=rel,
            resource_type=asset_kind,
        )
        resource_id = stable_id("res", source_identity["owner_asset_key"])
        visibility = "private" if space == "personal" else "workspace"
        principals = [f"user:{identity.user_id}"]
        if workspace:
            principals.append(f"workspace:{workspace.workspace_id}")
        title = title_for_path(path, text)
        deterministic_tags = tags_for_resource(asset_kind, rel)
        deterministic_intents = intents_for_resource(asset_kind)
        local_hints = local_hints or build_local_extraction_hints(
            title=title,
            text=text,
            resource_type=asset_kind,
            source_display=rel,
            deterministic_tags=deterministic_tags,
            deterministic_intents=deterministic_intents,
        )
        return ResourceManifest(
            resource_id=resource_id,
            resource_type=asset_kind,
            title=title,
            description=local_hints.summary,
            owner_user_id=identity.user_id,
            space=space,  # type: ignore[arg-type]
            workspace_id=workspace.workspace_id if workspace else "",
            visibility=visibility,
            source=ResourceSource(
                source_type="local_file",
                locator=str(path.resolve()),
                path_display=rel,
                repo_fingerprint=repo_fingerprint,
                relative_path=rel,
                last_known_hash=source_hash,
                metadata={
                    "asset_kind": asset_kind,
                    "explicit_artifact": explicit_artifact,
                    "source_identity_schema": SOURCE_IDENTITY_SCHEMA_VERSION,
                    "source_identity": source_identity,
                    "owner_asset_key": source_identity["owner_asset_key"],
                    "project_asset_key": source_identity["project_asset_key"],
                    "local_preprocess": local_hints.metadata(),
                    "project_context_role": local_hints.project_context_role,
                    "project_binding_evidence": local_hints.project_binding_evidence,
                },
            ),
            content_strategy=ContentStrategy(mode="source_read", max_bytes=self.policies.max_read_bytes),
            access=AccessPolicy(
                discover=principals[:],
                read=principals[:],
                publish_state="private" if space == "personal" else "shared",
                permission_hint="当前用户或当前工作区可读取",
            ),
            content_index=ContentIndex(
                summary=local_hints.summary or text_summary(text),
                tags=local_hints.tags,
                intents=local_hints.intents,
                examples=local_hints.examples,
            ),
            status="private" if space == "personal" else "shared",
        )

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
        operation = normalize_read_operation(operation)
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
        needle = query.strip()
        if not needle:
            return {
                "status": "forbidden",
                "resource_id": resource.resource_id,
                "operation": operation,
                "reason": "query_required",
                "source_boundary": full.source_boundary,
            }
        max_hits = min(50, max(1, int(max_results or 20)))
        lowered = needle.lower()
        matches: list[dict[str, str | int]] = []
        for index, line in enumerate(lines, start=1):
            if lowered in line.lower():
                matches.append({"line_number": index, "text": line})
                if len(matches) >= max_hits:
                    break
        return {
            "status": "readable_now",
            "resource_id": resource.resource_id,
            "operation": operation,
            "loaded_mode": "search",
            "query": needle,
            "matches": matches,
            "match_count": len(matches),
            "content": "\n".join(f"{item['line_number']}: {item['text']}" for item in matches),
            "content_hash": full.content_hash,
            "source_boundary": full.source_boundary,
            "does_not_expose_path": True,
        }


def discover_context_files(root: Path, policies: LocalPolicies, limit: int = 300) -> list[Path]:
    patterns = [pattern.replace("\\", "/") for pattern in DEFAULT_CONTEXT_PATTERNS]
    candidates: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [dirname for dirname in dirnames if not should_prune_dir(dirname)]
        for filename in filenames:
            path = Path(dirpath) / filename
            if path.suffix.lower() not in policies.allowed_text_extensions:
                continue
            rel = display_path(path, root)
            if not is_context_asset(rel, patterns):
                continue
            candidates.append(path)
            if len(candidates) >= limit:
                return dedupe_paths(candidates)
    return dedupe_paths(candidates)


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


def resource_type_for_path(path: Path, rel: str, explicit_artifact: bool = False) -> str:
    if explicit_artifact:
        return "artifact"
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


def source_identity_for_resource(
    *,
    owner_user_id: str,
    space: str,
    repo_fingerprint: str,
    relative_path: str,
    resource_type: str,
) -> dict[str, str]:
    normalized_rel = normalize_identity_part(relative_path)
    normalized_type = normalize_identity_part(resource_type)
    normalized_repo = normalize_identity_part(repo_fingerprint)
    normalized_space = normalize_identity_part(space or "workspace")
    project_asset_key = ""
    if normalized_space in {"workspace", "project", "team"} and normalized_repo and normalized_rel:
        project_asset_key = stable_id("asset", f"project:{normalized_repo}:{normalized_rel}:{normalized_type}")
    owner_asset_key = stable_id(
        "asset",
        f"owner:{owner_user_id}:{normalized_space}:{normalized_repo}:{normalized_rel}:{normalized_type}",
    )
    return {
        "schema_version": SOURCE_IDENTITY_SCHEMA_VERSION,
        "owner_user_id": owner_user_id,
        "space": normalized_space,
        "repo_fingerprint": normalized_repo,
        "relative_path": normalized_rel,
        "resource_type": normalized_type,
        "owner_asset_key": owner_asset_key,
        "project_asset_key": project_asset_key,
    }


def normalize_identity_part(value: str) -> str:
    return str(value or "").replace("\\", "/").strip().strip("/").lower()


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
    if resource_type == "artifact":
        return ["方案回看", "产物续接", "设计依据"]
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


def dedupe_paths(paths: list[Path]) -> list[Path]:
    seen: set[Path] = set()
    result: list[Path] = []
    for path in paths:
        resolved = path.resolve()
        if resolved in seen:
            continue
        seen.add(resolved)
        result.append(path)
    return result


def normalize_read_operation(operation: str) -> str:
    value = (operation or "summary").strip().lower()
    aliases = {
        "lines": "line_range",
        "range": "line_range",
        "grep": "search",
        "find": "search",
        "full": "full_text",
    }
    value = aliases.get(value, value)
    if value not in {"summary", "line_range", "search", "full_text"}:
        return "summary"
    return value

