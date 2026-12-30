"""Zero-LLM Playbook repo-anchor health check & promotion to standard repo Skills/Rules (S4).

Design guarantees:
1. Checks repo-relative paths referenced in ``skills_used`` and ``tools_used`` (``cmd:`` scripts)
   using one fast ``git ls-tree -r --name-only <ref>`` against ``origin/HEAD`` (immune to
   stale local branches!), falling back to ``HEAD`` if no remote ref exists.
2. Throttled to once every 6 hours per workspace during background maintenance.
3. One-click promotion renders a Playbook into a clean ``SKILL.md`` or ``.cursor/rules/*.mdc``
   and enforces strict workspace root + allowed-directory path safety when writing to disk.
"""

from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess
import time
from typing import Any, Mapping, Sequence

from ...contracts.paths import ContextPaths
from ...contracts.playbooks import (
    render_markdown_document,
    safe_doc_slug,
    scrub_sensitive_text,
)
from ...contracts.storage import atomic_write_bytes
from ...contracts.utils import now_iso

ANCHOR_HEALTH_INTERVAL_SECONDS = 6 * 3600.0
_GIT_LS_TREE_TIMEOUT = 8.0
_SCRIPT_EXTS = frozenset({".py", ".ps1", ".bat", ".sh", ".js", ".ts", ".lua", ".cs", ".cmd"})
_SKILL_RULE_EXTS = frozenset({".md", ".mdc", ".txt", ".yaml", ".yml", ".json"})
_GLOBAL_AGENT_DIR_PREFIXES = (
    ".agents/",
    ".codex/",
    ".cursor/",
    ".claude/",
    ".gemini/",
    ".codemaker/",
)
_ALLOWED_EXPORT_PREFIXES = (
    ".agents/skills/",
    ".cursor/rules/",
    ".codex/skills/",
    "skills/",
    "rules/",
)


def _normalize_repo_rel_anchor(raw: str) -> str:
    text = str(raw or "").strip().strip('"').strip("'").replace("\\", "/")
    if not text:
        return ""
    if "://" in text or text.startswith(("~", "/", "<")):
        return ""
    if re.match(r"^[A-Za-z]:/", text):
        return ""
    while text.startswith("./"):
        text = text[2:]
    if ".." in text.split("/") or "*" in text or "?" in text:
        return ""
    return text.strip("/")


def extract_repo_anchor_paths(playbook: Mapping[str, Any]) -> list[str]:
    """Extract verifiable repo-relative file/script paths from a Playbook's frontmatter."""
    found: list[str] = []
    seen: set[str] = set()

    def _add(candidate: str) -> None:
        norm = _normalize_repo_rel_anchor(candidate)
        if not norm or "/" not in norm:
            # Bare filenames without directory are ambiguous (could be global skills or PATH tools)
            return
        suffix = Path(norm).suffix.casefold()
        if suffix not in (_SCRIPT_EXTS | _SKILL_RULE_EXTS):
            return
        key = norm.casefold()
        if key not in seen:
            seen.add(key)
            found.append(norm)

    for skill in list(playbook.get("skills_used") or []):
        _add(str(skill or ""))

    for tool in list(playbook.get("tools_used") or []):
        raw_t = str(tool or "").strip()
        if not raw_t.startswith("cmd:"):
            continue
        tokens = raw_t[4:].strip().split()
        for tok in tokens[:5]:
            cleaned = tok.strip("'\"`,;)")
            if "/" in cleaned or "\\" in cleaned:
                _add(cleaned)

    return found[:24]


def _run_git_stdout(repo_root: Path, args: list[str]) -> tuple[int, str]:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=_GIT_LS_TREE_TIMEOUT,
        )
        return proc.returncode, str(proc.stdout or "")
    except (OSError, subprocess.SubprocessError):
        return -1, ""


def _path_in_tree(anchor_lower: str, tree_paths: set[str]) -> bool:
    """Match exact repo-relative path or full path-segment suffix (for monorepo/sub-package commands)."""
    if not anchor_lower or not tree_paths:
        return False
    if anchor_lower in tree_paths:
        return True
    suffix = "/" + anchor_lower
    return any(p.endswith(suffix) for p in tree_paths)


def _is_user_global_skill_anchor(anchor: str, user_home: Path | None) -> bool:
    """Return True when ``anchor`` resolves to a user-global agent skill/rule outside the repo."""
    if user_home is None:
        return False
    lowered = anchor.casefold()
    if not lowered.startswith(_GLOBAL_AGENT_DIR_PREFIXES):
        return False
    try:
        candidate = (user_home / Path(*anchor.split("/"))).resolve()
        return candidate.is_relative_to(user_home.resolve()) and candidate.is_file()
    except OSError:
        return False


def _is_untracked_local_file(repo_root: Path, anchor: str, head_paths: set[str]) -> bool:
    """Return True when ``anchor`` is a brand-new local file not yet committed to HEAD."""
    anchor_lower = anchor.casefold()
    if _path_in_tree(anchor_lower, head_paths):
        return False
    try:
        candidate = (repo_root / Path(*anchor.split("/"))).resolve()
        if candidate.is_relative_to(repo_root) and candidate.is_file():
            return True
    except OSError:
        pass
    # Also check one-level subdirectories for nested packages (e.g. shared-context/scripts/foo.py)
    try:
        for child in repo_root.iterdir():
            if not child.is_dir() or child.name.startswith("."):
                continue
            nested = (child / Path(*anchor.split("/"))).resolve()
            if nested.is_relative_to(repo_root) and nested.is_file():
                return True
    except OSError:
        pass
    return False


def _list_tree_paths_for_ref(repo_root: Path, ref_name: str) -> set[str]:
    rc, tree_out = _run_git_stdout(repo_root, ["ls-tree", "-r", "--name-only", ref_name])
    if rc != 0:
        return set()
    return {
        line.strip().replace("\\", "/").strip("/").casefold()
        for line in tree_out.splitlines()
        if line.strip()
    }


def list_git_tree_paths(repo_root: Path) -> tuple[str, set[str]]:
    """Return ``(ref_name, casefolded_posix_paths)`` from ``origin/HEAD`` or ``HEAD``."""
    root = Path(repo_root).expanduser().resolve()
    if not root.is_dir():
        return "", set()

    chosen_ref = ""
    for candidate in ("origin/HEAD", "origin/main", "origin/master", "HEAD"):
        rc, out = _run_git_stdout(root, ["rev-parse", "--verify", "--quiet", candidate])
        if rc == 0 and out.strip():
            chosen_ref = candidate
            break
    if not chosen_ref:
        return "", set()

    paths = _list_tree_paths_for_ref(root, chosen_ref)
    if not paths:
        return "", set()
    return chosen_ref, paths


def evaluate_playbooks_anchor_health(
    repo_root: Path,
    playbooks: Sequence[Mapping[str, Any]],
    *,
    user_home: Path | None = None,
) -> dict[str, Any]:
    """Compare all repo-relative anchors in ``playbooks`` against ``origin/HEAD`` (0 LLM).

    Avoids false positives while staying immune to stale local checkouts:
    - Matches exact repo paths AND full segment suffixes (e.g. ``scripts/foo.py``
      executed inside ``shared-context/`` matches ``shared-context/scripts/foo.py``).
    - Skips user-global skills installed under ``~/.agents/``, ``~/.codex/``, etc.
    - Skips brand-new untracked files or files added in local commits strictly ahead
      of ``origin/HEAD`` (``git merge-base --is-ancestor <origin_ref> HEAD``), while
      still flagging anchors deleted on ``origin/HEAD`` on a stale local branch.
    """
    root = Path(repo_root).expanduser().resolve()
    ref_name, tree_paths = list_git_tree_paths(root)
    if not ref_name or not tree_paths:
        return {
            "status": "skipped",
            "reason": "git_tree_unavailable",
            "ref_name": "",
            "reports": [],
        }

    resolved_home = (
        Path(user_home).expanduser()
        if user_home is not None
        else Path.home()
    )
    head_paths: set[str] = tree_paths if ref_name == "HEAD" else _list_tree_paths_for_ref(root, "HEAD")
    local_ahead_of_origin = False
    if ref_name != "HEAD":
        rc_anc, _ = _run_git_stdout(root, ["merge-base", "--is-ancestor", ref_name, "HEAD"])
        local_ahead_of_origin = rc_anc == 0

    reports: list[dict[str, Any]] = []
    missing_total = 0
    present_total = 0
    skipped_total = 0
    for pb in playbooks:
        if not isinstance(pb, Mapping):
            continue
        pb_id = str(pb.get("id") or pb.get("playbook_id") or "").strip()
        if not pb_id:
            continue
        anchors = extract_repo_anchor_paths(pb)
        if not anchors:
            continue
        missing: list[str] = []
        present: list[str] = []
        global_anchors: list[str] = []
        for anchor in anchors:
            anchor_lower = anchor.casefold()
            if _path_in_tree(anchor_lower, tree_paths):
                present.append(anchor)
                present_total += 1
            elif _is_user_global_skill_anchor(anchor, resolved_home):
                global_anchors.append(anchor)
                skipped_total += 1
            elif local_ahead_of_origin and _path_in_tree(anchor_lower, head_paths):
                skipped_total += 1
            elif _is_untracked_local_file(root, anchor, head_paths):
                skipped_total += 1
            else:
                missing.append(anchor)
                missing_total += 1
        reports.append(
            {
                "playbook_id": pb_id,
                "ref_name": ref_name,
                "missing_anchors": missing,
                "present_anchors": present,
                "global_anchors": global_anchors,
            }
        )

    return {
        "status": "ok",
        "ref_name": ref_name,
        "tree_file_count": len(tree_paths),
        "evaluated_playbooks": len(reports),
        "missing_total": missing_total,
        "present_total": present_total,
        "skipped_total": skipped_total,
        "reports": reports,
    }


class AnchorHealthThrottleStore:
    """Persist last anchor-health check timestamp per workspace (6h default throttle)."""

    def __init__(self, paths: ContextPaths) -> None:
        self.path = paths.runtime / "playbooks" / "anchor-health-state.json"
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def should_run(
        self,
        workspace_key: str,
        *,
        interval_seconds: float = ANCHOR_HEALTH_INTERVAL_SECONDS,
        now_epoch: float | None = None,
    ) -> bool:
        now = time.time() if now_epoch is None else float(now_epoch)
        if not self.path.is_file():
            return True
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return True
        last = float((data.get("workspaces") or {}).get(workspace_key, 0.0) or 0.0)
        return (now - last) >= max(60.0, float(interval_seconds))

    def mark_ran(self, workspace_key: str, *, now_epoch: float | None = None) -> None:
        now = time.time() if now_epoch is None else float(now_epoch)
        data: dict[str, Any] = {"schema_version": 1, "workspaces": {}}
        if self.path.is_file():
            try:
                loaded = json.loads(self.path.read_text(encoding="utf-8"))
                if isinstance(loaded, dict):
                    data = loaded
            except (OSError, ValueError):
                pass
        workspaces = dict(data.get("workspaces") or {})
        workspaces[str(workspace_key)] = now
        data["workspaces"] = workspaces
        data["updated_at"] = now_iso()
        atomic_write_bytes(
            self.path,
            json.dumps(data, ensure_ascii=False, indent=2).encode("utf-8"),
        )


def render_playbook_as_repo_skill(
    playbook: Mapping[str, Any],
    *,
    target_format: str = "skill_md",
) -> dict[str, Any]:
    """Convert a team Playbook into a clean repository ``SKILL.md`` or ``.cursor/rules/*.mdc``."""
    fmt = str(target_format or "skill_md").strip().casefold()
    if fmt not in {"skill_md", "cursor_mdc"}:
        raise ValueError(f"unsupported_skill_export_format:{fmt}")

    title = scrub_sensitive_text(str(playbook.get("title") or "team-playbook").strip())
    summary = scrub_sensitive_text(str(playbook.get("summary") or title).strip())
    body = scrub_sensitive_text(str(playbook.get("body") or "").strip())
    triggers = [str(x).strip() for x in (playbook.get("triggers") or []) if str(x).strip()]
    tools_used = [str(x).strip() for x in (playbook.get("tools_used") or []) if str(x).strip()]
    skills_used = [str(x).strip() for x in (playbook.get("skills_used") or []) if str(x).strip()]
    touched = [str(x).strip() for x in (playbook.get("touched_patterns") or []) if str(x).strip()]
    err_sigs = [str(x).strip() for x in (playbook.get("error_signatures") or []) if str(x).strip()]
    pb_id = str(playbook.get("id") or playbook.get("playbook_id") or "").strip()

    slug_seed = re.sub(r"[^a-zA-Z0-9\u4e00-\u9fff]+", "-", title).strip("-").lower()
    slug = safe_doc_slug(slug_seed or pb_id or "team-playbook", fallback="team-playbook", max_len=40)
    # Prefer ASCII-safe directory slug when title is purely CJK + playbook_id exists
    if not re.search(r"[a-zA-Z0-9]", slug) and pb_id:
        slug = safe_doc_slug(pb_id, fallback="team-playbook", max_len=40)

    extra_sections: list[str] = []
    if triggers:
        extra_sections.append("## 触发场景\n" + "\n".join(f"- {t}" for t in triggers[:10]))
    if skills_used or tools_used:
        anchor_lines = [f"- 参考规范：`{s}`" for s in skills_used[:12]] + [
            f"- 工具/命令：`{t}`" for t in tools_used[:12]
        ]
        extra_sections.append("## 关联规范与工具链\n" + "\n".join(anchor_lines))
    if err_sigs:
        extra_sections.append(
            "## 对应报错指纹（避坑）\n" + "\n".join(f"- `{s}`" for s in err_sigs[:8])
        )
    full_body = f"# {title}\n\n{body}".strip()
    if extra_sections:
        full_body = full_body + "\n\n" + "\n\n".join(extra_sections)
    if pb_id:
        full_body += f"\n\n<!-- promoted-from: {pb_id} -->"

    if fmt == "cursor_mdc":
        globs = ", ".join(touched[:8]) if touched else ""
        fm: dict[str, Any] = {
            "description": summary[:240],
            "globs": globs,
            "alwaysApply": False,
        }
        suggested_rel = f".cursor/rules/{slug}.mdc"
    else:
        desc = summary[:240]
        if triggers:
            desc = f"{desc}（适用：{' / '.join(triggers[:3])}）"[:300]
        fm = {
            "name": slug,
            "description": desc,
        }
        suggested_rel = f".agents/skills/{slug}/SKILL.md"

    rendered = render_markdown_document(fm, full_body)
    return {
        "status": "ok",
        "format": fmt,
        "slug": slug,
        "suggested_rel_path": suggested_rel,
        "content": rendered,
        "source_playbook_id": pb_id,
    }


def write_promoted_skill(
    workspace_root: Path,
    relative_target: str,
    content: str,
    *,
    overwrite: bool = False,
) -> dict[str, Any]:
    """Safely write a promoted Skill/Rule file inside an enabled workspace's skill/rule directory."""
    root = Path(workspace_root).expanduser().resolve()
    if not root.is_dir():
        return {"status": "invalid_request", "reason": "workspace_not_found"}

    clean_rel = str(relative_target or "").strip().replace("\\", "/").lstrip("/")
    if not clean_rel or ".." in clean_rel.split("/"):
        return {"status": "invalid_request", "reason": "unsafe_target_path"}
    if not clean_rel.casefold().startswith(_ALLOWED_EXPORT_PREFIXES):
        return {
            "status": "forbidden",
            "reason": "target_must_be_inside_skill_or_rule_dir",
            "allowed_prefixes": list(_ALLOWED_EXPORT_PREFIXES),
        }
    suffix = Path(clean_rel).suffix.casefold()
    if suffix not in {".md", ".mdc"}:
        return {"status": "invalid_request", "reason": "target_must_be_md_or_mdc"}

    dest = (root / Path(*clean_rel.split("/"))).resolve()
    if not dest.is_relative_to(root):
        return {"status": "forbidden", "reason": "path_escapes_workspace"}
    if dest.exists() and not overwrite:
        return {
            "status": "conflict",
            "reason": "target_already_exists",
            "path": str(dest),
            "rel_path": clean_rel,
        }
    dest.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_bytes(dest, str(content or "").encode("utf-8"))
    return {
        "status": "ok",
        "path": str(dest),
        "rel_path": clean_rel,
        "bytes_written": len(str(content or "").encode("utf-8")),
    }


__all__ = [
    "ANCHOR_HEALTH_INTERVAL_SECONDS",
    "AnchorHealthThrottleStore",
    "evaluate_playbooks_anchor_health",
    "extract_repo_anchor_paths",
    "list_git_tree_paths",
    "render_playbook_as_repo_skill",
    "write_promoted_skill",
]
