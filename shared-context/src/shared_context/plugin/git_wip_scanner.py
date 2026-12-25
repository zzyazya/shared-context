from __future__ import annotations

import fnmatch
import os
import re
import subprocess
import tempfile
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts.conflict_review import (
    CONFLICT_MAX_BUNDLE_BYTES,
    CONFLICT_MAX_FILES_PER_REPO,
    CONFLICT_MAX_PATCH_BYTES,
    CONFLICT_STALE_DROP_HOURS,
    canonical_path_key,
    classify_hotness,
    classify_unity_meta_diff,
    conflict_diff_hash,
    is_always_ignored_path,
    is_binary_non_patch_path,
    is_empty_folder_unity_meta,
    is_excel_config_path,
    normalize_git_origin_url,
    normalize_rel_path,
    repo_key_from_git_origin,
)
from .state import find_vcs_root, git_origin_url

_GIT_SUBPROCESS_TIMEOUT = 15.0
_HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)
_NESTED_SCAN_SKIP_DIRS = frozenset(
    {
        ".git",
        ".svn",
        ".vs",
        ".idea",
        "__pycache__",
        "node_modules",
        ".venv",
        "venv",
        "library",
        "temp",
        "obj",
        "logs",
        "usersettings",
        "res_ab",
        "build",
        "builds",
    }
)


def discover_nested_git_repos(
    root: Path,
    *,
    max_depth: int = 3,
    max_repos: int = 64,
) -> list[Path]:
    """Discover one Git repo (if inside one) or all independent nested Git repos under a container dir.

    Handles Unity multi-repo layouts like `qz_unity_chengxu/Assets/{Game,Editors,Res_UI,...}`
    without descending into build/cache directories (`Library`, `Temp`, `Res_AB`, etc.).
    """
    resolved = Path(root).expanduser().resolve()
    if not resolved.is_dir():
        return []
    if (resolved / ".git").exists():
        return [resolved]

    found: list[Path] = []
    seen: set[str] = set()

    def _walk(current: Path, depth: int) -> None:
        if len(found) >= max_repos:
            return
        if (current / ".git").exists():
            key = str(current.resolve()).casefold()
            if key not in seen:
                seen.add(key)
                found.append(current.resolve())
            return  # Do not descend inside an already-found Git repo.
        if depth >= max_depth:
            return
        try:
            children = sorted(current.iterdir(), key=lambda p: p.name.casefold())
        except OSError:
            return
        for child in children:
            if len(found) >= max_repos:
                break
            try:
                if not child.is_dir() or child.is_symlink():
                    continue
            except OSError:
                continue
            cname = child.name.casefold()
            if cname in _NESTED_SCAN_SKIP_DIRS or cname.startswith(("_resconflict_backup", ".")):
                continue
            if cname.endswith("_link"):
                continue
            _walk(child, depth + 1)

    _walk(resolved, 0)
    if found:
        return found
    direct = find_vcs_root(resolved)
    if direct is not None and (direct / ".git").exists():
        return [direct]
    return []


def _run_git(
    repo_root: Path,
    args: Sequence[str],
    *,
    timeout: float = _GIT_SUBPROCESS_TIMEOUT,
    text: bool = True,
) -> subprocess.CompletedProcess[Any]:
    kwargs: dict[str, Any] = {
        "cwd": str(repo_root),
        "stdin": subprocess.DEVNULL,
        "capture_output": True,
        "timeout": timeout,
    }
    if text:
        kwargs["text"] = True
        kwargs["encoding"] = "utf-8"
        kwargs["errors"] = "replace"
    if os.name == "nt":
        kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0)
    return subprocess.run(
        ["git", "-c", "core.quotepath=false", *args],
        **kwargs,
    )


def _read_git_head_fast(vcs_root: Path) -> tuple[str, str, float, float]:
    """Read branch name, HEAD sha, index mtime, and HEAD mtime without spawning git."""
    git_entry = vcs_root / ".git"
    git_dir = git_entry
    if git_entry.is_file():
        try:
            raw_ptr = git_entry.read_text(encoding="utf-8", errors="replace").strip()
            if raw_ptr.lower().startswith("gitdir:"):
                ptr = raw_ptr.split(":", 1)[1].strip()
                git_dir = (vcs_root / ptr).resolve() if not Path(ptr).is_absolute() else Path(ptr)
        except OSError:
            return "", "", 0.0, 0.0
    if not git_dir.is_dir():
        return "", "", 0.0, 0.0

    index_mtime = 0.0
    head_mtime = 0.0
    branch = ""
    head_sha = ""
    try:
        idx = git_dir / "index"
        hd = git_dir / "HEAD"
        index_mtime = idx.stat().st_mtime if idx.exists() else 0.0
        head_mtime = hd.stat().st_mtime if hd.exists() else 0.0
        head_text = hd.read_text(encoding="utf-8", errors="replace").strip() if hd.is_file() else ""
        if head_text.startswith("ref:"):
            ref_name = head_text.split(":", 1)[1].strip()
            if ref_name.startswith("refs/heads/"):
                branch = ref_name[len("refs/heads/"):]
            else:
                branch = ref_name
            ref_file = git_dir / ref_name
            if ref_file.is_file():
                head_sha = ref_file.read_text(encoding="utf-8", errors="replace").strip()
            else:
                packed = git_dir / "packed-refs"
                if packed.is_file():
                    for line in packed.read_text(encoding="utf-8", errors="replace").splitlines():
                        if not line or line.startswith(("#", "^")):
                            continue
                        parts = line.split(" ", 1)
                        if len(parts) == 2 and parts[1].strip() == ref_name:
                            head_sha = parts[0].strip()
                            break
        elif len(head_text) >= 7:
            head_sha = head_text
    except OSError:
        pass
    return branch, head_sha, index_mtime, head_mtime


def discover_git_repo_info(path: Path) -> dict[str, Any] | None:
    """Return normalized Git repository identity and HEAD/branch metadata."""
    resolved = Path(path).resolve()
    vcs_root = find_vcs_root(resolved)
    if vcs_root is None or not (vcs_root / ".git").exists():
        return None
    origin = git_origin_url(vcs_root)
    if not origin:
        try:
            proc = _run_git(vcs_root, ["remote", "get-url", "origin"], timeout=5.0)
            if proc.returncode == 0:
                origin = str(proc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            origin = ""
    branch, head_sha, index_mtime, head_mtime = _read_git_head_fast(vcs_root)
    if not head_sha:
        try:
            if not branch:
                bproc = _run_git(vcs_root, ["symbolic-ref", "--short", "HEAD"], timeout=5.0)
                if bproc.returncode == 0:
                    branch = str(bproc.stdout or "").strip()
            hproc = _run_git(vcs_root, ["rev-parse", "HEAD"], timeout=5.0)
            if hproc.returncode == 0:
                head_sha = str(hproc.stdout or "").strip()
        except (OSError, subprocess.SubprocessError):
            pass

    repo_key = repo_key_from_git_origin(origin, fallback_name=vcs_root.name)
    return {
        "repo_root": str(vcs_root),
        "repo_name": vcs_root.name,
        "origin_url": normalize_git_origin_url(origin),
        "repo_key": repo_key,
        "branch": branch or "HEAD",
        "head_sha": head_sha,
        "upstream_ref": "",
        "index_mtime": index_mtime,
        "head_mtime": head_mtime,
    }


def _matches_ignore_pattern(rel_path: str, patterns: Sequence[str]) -> bool:
    if not patterns:
        return False
    lowered = rel_path.casefold()
    for pat in patterns:
        cleaned = str(pat or "").strip().casefold()
        if not cleaned:
            continue
        if fnmatch.fnmatch(lowered, cleaned) or fnmatch.fnmatch(
            Path(lowered).name, cleaned
        ):
            return True
    return False


def _parse_porcelain_z(raw_stdout: str) -> list[tuple[str, str]]:
    """Parse `git status --porcelain=v1 -uall -z` into (status_code, rel_path)."""
    entries: list[tuple[str, str]] = []
    tokens = raw_stdout.split("\0")
    i = 0
    while i < len(tokens):
        token = tokens[i]
        i += 1
        if len(token) < 4:
            continue
        code = token[:2]
        path = token[3:]
        if code[0] in {"R", "C"} or code[1] in {"R", "C"}:
            # Rename/copy emits two NUL-separated paths: new_path then old_path.
            if i < len(tokens):
                i += 1
        norm = normalize_rel_path(path)
        if norm:
            entries.append((code, norm))
    return entries


def _change_kind_from_porcelain(code: str) -> str:
    if code == "??":
        return "A"
    for ch in (code[1], code[0]):
        if ch in {"D", "A", "R", "C", "U"}:
            return ch
        if ch == "M":
            return "M"
    return "M"


def _file_diff_text(
    repo_root: Path,
    rel_path: str,
    *,
    ignore_whitespace: bool = False,
) -> str:
    args = ["diff"]
    if ignore_whitespace:
        args.append("-w")
    args.extend(["HEAD", "--", rel_path])
    try:
        proc = _run_git(repo_root, args, timeout=8.0)
        if proc.returncode == 0:
            return str(proc.stdout or "")
        # Repos without an initial HEAD commit fall back to working-tree diff.
        fallback_args = ["diff", "-w", "--", rel_path] if ignore_whitespace else ["diff", "--", rel_path]
        proc2 = _run_git(repo_root, fallback_args, timeout=8.0)
        return str(proc2.stdout or "") if proc2.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _batched_file_diffs(
    repo_root: Path,
    rel_paths: Sequence[str],
    *,
    ignore_whitespace: bool = False,
    chunk_size: int = 50,
) -> dict[str, str]:
    """Fetch unified diffs for many modified paths in minimal git subprocess calls."""
    if not rel_paths:
        return {}
    result: dict[str, str] = {}
    unique_paths = list(dict.fromkeys(rel_paths))
    for offset in range(0, len(unique_paths), chunk_size):
        chunk = unique_paths[offset : offset + chunk_size]
        args = ["diff"]
        if ignore_whitespace:
            args.append("-w")
        args.extend(["HEAD", "--", *chunk])
        try:
            proc = _run_git(repo_root, args, timeout=12.0)
            text = str(proc.stdout or "") if proc.returncode == 0 else ""
            if not text and proc.returncode != 0:
                fallback = ["diff", "-w", "--", *chunk] if ignore_whitespace else ["diff", "--", *chunk]
                proc2 = _run_git(repo_root, fallback, timeout=12.0)
                text = str(proc2.stdout or "") if proc2.returncode == 0 else ""
        except (OSError, subprocess.SubprocessError):
            text = ""
        if text:
            result.update(_split_patch_by_file(text))
    return result


def scan_git_wip(
    path: Path,
    *,
    agent_touched_paths: Mapping[str, float] | None = None,
    ignore_patterns: Sequence[str] = (),
    stale_drop_hours: float = CONFLICT_STALE_DROP_HOURS,
    max_files: int = CONFLICT_MAX_FILES_PER_REPO,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Scan local Git dirty files with Unity .meta noise filtering and staleness eviction."""
    info = discover_git_repo_info(path)
    if info is None:
        return {"status": "not_git_repo", "repo_root": str(Path(path).resolve())}
    repo_root = Path(info["repo_root"])
    now = time.time() if now_ts is None else float(now_ts)

    touched_lookup: dict[str, float] = {}
    for raw_key, ts in (agent_touched_paths or {}).items():
        norm = canonical_path_key(raw_key)
        if norm:
            touched_lookup[norm] = max(touched_lookup.get(norm, 0.0), float(ts or 0.0))

    try:
        proc = _run_git(repo_root, ["status", "--porcelain=v1", "-uall", "-z"])
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "git_error", "reason": str(exc), **info}
    if proc.returncode != 0:
        return {
            "status": "git_error",
            "reason": str(proc.stderr or proc.stdout or "git_status_failed").strip()[:240],
            **info,
        }

    raw_entries = _parse_porcelain_z(str(proc.stdout or ""))
    dirty_non_meta_keys: set[str] = {
        canonical_path_key(rel)
        for _, rel in raw_entries
        if not rel.casefold().endswith(".meta")
    }
    prelim: list[dict[str, Any]] = []
    meta_diff_targets: list[str] = []
    text_diff_targets: list[str] = []
    filtered_noise_count = 0
    dropped_stale_count = 0
    ignored_count = 0

    for code, rel_path in raw_entries:
        if is_always_ignored_path(rel_path) or _matches_ignore_pattern(rel_path, ignore_patterns):
            ignored_count += 1
            continue
        path_key = canonical_path_key(rel_path)
        change_kind = _change_kind_from_porcelain(code)
        full_path = repo_root / rel_path
        is_agent = path_key in touched_lookup
        try:
            st = full_path.stat() if full_path.exists() else None
            mtime_epoch = st.st_mtime if st is not None else now
            size_bytes = st.st_size if st is not None else 0
        except OSError:
            mtime_epoch = now
            size_bytes = 0
        if is_agent:
            mtime_epoch = max(mtime_epoch, touched_lookup[path_key])

        age_seconds = max(0.0, now - mtime_epoch)
        hotness = classify_hotness(age_seconds, stale_drop_hours=stale_drop_hours)
        if hotness == "drop" and not is_agent:
            dropped_stale_count += 1
            continue
        if hotness == "drop":
            hotness = "stale"

        is_meta = rel_path.casefold().endswith(".meta")
        if is_meta and change_kind == "M":
            meta_diff_targets.append(rel_path)
        elif change_kind == "M" and not is_binary_non_patch_path(rel_path) and size_bytes <= 256 * 1024:
            text_diff_targets.append(rel_path)

        prelim.append(
            {
                "rel_path": rel_path,
                "path_key": path_key,
                "change_kind": change_kind,
                "hotness": hotness,
                "is_agent": is_agent,
                "is_meta": is_meta,
                "mtime_epoch": mtime_epoch,
                "size_bytes": size_bytes,
            }
        )

    meta_diffs = _batched_file_diffs(repo_root, meta_diff_targets, ignore_whitespace=True)
    text_diffs = _batched_file_diffs(repo_root, text_diff_targets, ignore_whitespace=False)

    candidates: list[dict[str, Any]] = []
    for entry in prelim:
        rel_path = entry["rel_path"]
        path_key = entry["path_key"]
        change_kind = entry["change_kind"]
        is_agent = entry["is_agent"]
        meta_tag = ""
        diff_hash = ""
        if entry["is_meta"] and change_kind == "M":
            diff_text = meta_diffs.get(path_key, "")
            companion_key = canonical_path_key(rel_path[:-5])
            companion_dirty = companion_key in dirty_non_meta_keys
            is_substantive, reason_tag = classify_unity_meta_diff(
                diff_text,
                companion_asset_changed=companion_dirty,
            )
            if not is_substantive and not is_agent:
                filtered_noise_count += 1
                continue
            meta_tag = reason_tag if is_substantive else "meta:agent"
            diff_hash = conflict_diff_hash(diff_text)
        elif entry["is_meta"] and change_kind == "A" and not is_agent:
            companion_key = canonical_path_key(rel_path[:-5])
            folder_prefix = f"{companion_key}/" if companion_key else ""
            has_dirty_companion = (
                companion_key in dirty_non_meta_keys
                or (
                    bool(folder_prefix)
                    and any(k.startswith(folder_prefix) for k in dirty_non_meta_keys)
                )
            )
            if not has_dirty_companion:
                meta_fp = repo_root / rel_path
                try:
                    if meta_fp.is_file() and meta_fp.stat().st_size <= 4096:
                        if is_empty_folder_unity_meta(meta_fp.read_text(encoding="utf-8", errors="ignore")):
                            filtered_noise_count += 1
                            continue
                except OSError:
                    pass
        elif change_kind == "M" and path_key in text_diffs:
            diff_hash = conflict_diff_hash(text_diffs[path_key])

        candidates.append(
            {
                "rel_path": rel_path,
                "path_key": path_key,
                "change_kind": change_kind,
                "hotness": entry["hotness"],
                "provenance": "agent_touched" if is_agent else "substantive_local",
                "mtime_epoch": round(entry["mtime_epoch"], 3),
                "size_bytes": int(entry["size_bytes"]),
                "diff_hash": diff_hash,
                "meta_tag": meta_tag,
                "is_excel": is_excel_config_path(rel_path),
            }
        )

    candidates.sort(
        key=lambda item: (
            0 if item["provenance"] == "agent_touched" else 1,
            -float(item["mtime_epoch"]),
            item["rel_path"],
        )
    )
    total_dirty = len(candidates)
    cap = max(1, int(max_files))
    truncated = total_dirty > cap
    kept = candidates[:cap]

    return {
        "status": "ok",
        **info,
        "files": kept,
        "total_dirty_count": total_dirty,
        "truncated": truncated,
        "filtered_noise_count": filtered_noise_count,
        "dropped_stale_count": dropped_stale_count,
        "ignored_count": ignored_count,
        "scanned_at_epoch": round(now, 3),
    }


def check_remote_drift(
    path: Path,
    target_rel_paths: Sequence[str],
) -> dict[str, Any]:
    """Check whether local remote-tracking ref has unseen commits touching target files."""
    info = discover_git_repo_info(path)
    if info is None:
        return {"status": "not_git_repo", "drifted_files": []}
    repo_root = Path(info["repo_root"])
    upstream = str(info.get("upstream_ref") or "").strip()
    if not upstream:
        uproc = _run_git(
            repo_root,
            ["rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}"],
            timeout=4.0,
        )
        if uproc.returncode == 0:
            upstream = str(uproc.stdout or "").strip()
    if not upstream and info.get("branch") and info["branch"] != "HEAD":
        probe = _run_git(repo_root, ["rev-parse", "--verify", f"origin/{info['branch']}"], timeout=4.0)
        if probe.returncode == 0:
            upstream = f"origin/{info['branch']}"
    if not upstream or not info.get("head_sha"):
        return {"status": "no_upstream", "upstream_ref": "", "drifted_files": []}

    try:
        proc = _run_git(repo_root, ["diff", "--name-status", f"HEAD..{upstream}"], timeout=8.0)
    except (OSError, subprocess.SubprocessError) as exc:
        return {"status": "git_error", "reason": str(exc), "drifted_files": []}
    if proc.returncode != 0:
        return {"status": "git_error", "reason": str(proc.stderr or "").strip()[:200], "drifted_files": []}

    target_keys = {canonical_path_key(p) for p in target_rel_paths if normalize_rel_path(p)}
    drifted: list[dict[str, str]] = []
    for line in str(proc.stdout or "").splitlines():
        parts = line.split("\t")
        if len(parts) < 2:
            continue
        status_code = parts[0].strip()
        rel_path = normalize_rel_path(parts[-1])
        if not rel_path:
            continue
        if target_keys and canonical_path_key(rel_path) not in target_keys:
            continue
        drifted.append({"rel_path": rel_path, "remote_change": status_code})
    return {
        "status": "ok",
        "upstream_ref": upstream,
        "drifted_files": drifted,
    }


def _safe_repo_file(repo_root: Path, rel_path: str) -> Path | None:
    norm = normalize_rel_path(rel_path)
    if not norm:
        return None
    resolved_root = repo_root.resolve()
    candidate = (resolved_root / norm).resolve()
    try:
        candidate.relative_to(resolved_root)
    except ValueError:
        return None
    return candidate


def _untracked_file_as_unified_diff(rel_path: str, content_text: str) -> str:
    lines = content_text.splitlines()
    count = len(lines)
    body = "\n".join(f"+{line}" for line in lines)
    header = (
        f"diff --git a/{rel_path} b/{rel_path}\n"
        f"new file mode 100644\n"
        f"--- /dev/null\n"
        f"+++ b/{rel_path}\n"
        f"@@ -0,0 +1,{count} @@\n"
    )
    return header + body + ("\n" if body else "")


def build_bundled_git_diff_patch(
    path: Path,
    rel_paths: Sequence[str],
    *,
    max_file_bytes: int = CONFLICT_MAX_PATCH_BYTES,
    max_total_bytes: int = CONFLICT_MAX_BUNDLE_BYTES,
) -> dict[str, Any]:
    """Bundle git unified diffs for requested overlapping text files within byte caps."""
    info = discover_git_repo_info(path)
    if info is None:
        return {"status": "not_git_repo", "reason": "not_a_git_repository"}
    repo_root = Path(info["repo_root"])

    chunks: list[str] = []
    files_included: list[str] = []
    files_skipped: list[dict[str, str]] = []
    total_bytes = 0
    truncated = False

    seen: set[str] = set()
    for raw_rel in rel_paths:
        rel = normalize_rel_path(raw_rel)
        key = canonical_path_key(rel)
        if not rel or key in seen:
            continue
        seen.add(key)
        target = _safe_repo_file(repo_root, rel)
        if target is None:
            files_skipped.append({"rel_path": rel, "reason": "invalid_path"})
            continue
        if is_binary_non_patch_path(rel):
            files_skipped.append({"rel_path": rel, "reason": "binary_file_use_ai_summary"})
            continue

        # Check whether tracked in HEAD or untracked.
        tracked_proc = _run_git(repo_root, ["ls-files", "--error-unmatch", "--", rel], timeout=4.0)
        is_tracked = tracked_proc.returncode == 0
        patch_piece = ""
        if is_tracked:
            patch_piece = _file_diff_text(repo_root, rel, ignore_whitespace=False)
            if not patch_piece and target.is_file():
                # Could be staged-only or newly added via git add
                staged = _run_git(repo_root, ["diff", "--cached", "--", rel], timeout=5.0)
                if staged.returncode == 0:
                    patch_piece = str(staged.stdout or "")
        elif target.is_file():
            try:
                raw_bytes = target.read_bytes()
            except OSError:
                files_skipped.append({"rel_path": rel, "reason": "read_failed"})
                continue
            if b"\x00" in raw_bytes[:4096]:
                files_skipped.append({"rel_path": rel, "reason": "binary_content"})
                continue
            if len(raw_bytes) > max_file_bytes:
                files_skipped.append({"rel_path": rel, "reason": "file_too_large"})
                truncated = True
                continue
            patch_piece = _untracked_file_as_unified_diff(
                rel, raw_bytes.decode("utf-8", errors="replace")
            )

        if not patch_piece.strip():
            files_skipped.append({"rel_path": rel, "reason": "no_local_diff"})
            continue

        piece_bytes = len(patch_piece.encode("utf-8"))
        if piece_bytes > max_file_bytes:
            files_skipped.append({"rel_path": rel, "reason": "patch_exceeds_file_cap"})
            truncated = True
            continue
        if total_bytes + piece_bytes > max_total_bytes:
            files_skipped.append({"rel_path": rel, "reason": "bundle_size_cap_reached"})
            truncated = True
            continue

        chunks.append(patch_piece.rstrip("\n") + "\n")
        files_included.append(rel)
        total_bytes += piece_bytes

    bundle_text = "".join(chunks)
    return {
        "status": "ok",
        "repo_key": info["repo_key"],
        "branch": info["branch"],
        "head_sha": info["head_sha"],
        "patch_text": bundle_text,
        "patch_bytes": total_bytes,
        "patch_sha256": conflict_diff_hash(bundle_text),
        "files_included": files_included,
        "files_skipped": files_skipped,
        "truncated": truncated,
    }


def _split_patch_by_file(patch_text: str) -> dict[str, str]:
    """Split a multi-file unified git diff into per-file patch snippets keyed by canonical_path_key."""
    sections: dict[str, str] = {}
    current_lines: list[str] = []
    current_path = ""

    def flush() -> None:
        if current_path and current_lines:
            sections[canonical_path_key(current_path)] = "\n".join(current_lines) + "\n"

    for line in str(patch_text or "").splitlines():
        if line.startswith("diff --git "):
            flush()
            current_lines = [line]
            current_path = ""
            parts = line.split(" ")
            if len(parts) >= 4:
                b_part = parts[-1]
                if b_part.startswith("b/"):
                    current_path = normalize_rel_path(b_part[2:])
            continue
        if line.startswith("+++ b/") and not current_path:
            current_path = normalize_rel_path(line[6:])
        if current_lines:
            current_lines.append(line)
    flush()
    return sections


def _apply_unified_diff_to_text(base_text: str, file_patch: str) -> str | None:
    """Apply a single-file unified diff cleanly in memory (no working-tree touch)."""
    base_lines = base_text.splitlines(keepends=True)
    patch_lines = file_patch.splitlines(keepends=True)
    if not patch_lines:
        return base_text

    out: list[str] = []
    src_idx = 0
    i = 0
    saw_hunk = False
    while i < len(patch_lines):
        line = patch_lines[i]
        m = _HUNK_HEADER_RE.match(line)
        if not m:
            i += 1
            continue
        saw_hunk = True
        old_start = int(m.group(1))
        target_idx = max(0, old_start - 1) if old_start > 0 else 0
        if target_idx < src_idx or target_idx > len(base_lines):
            return None
        out.extend(base_lines[src_idx:target_idx])
        src_idx = target_idx
        i += 1
        while i < len(patch_lines):
            hline = patch_lines[i]
            if hline.startswith("@@ ") or hline.startswith("diff --git "):
                break
            if hline.startswith("\\ "):
                i += 1
                continue
            if hline.startswith(" "):
                expected = hline[1:]
                if src_idx >= len(base_lines):
                    return None
                if base_lines[src_idx].rstrip("\r\n") != expected.rstrip("\r\n"):
                    return None
                out.append(base_lines[src_idx])
                src_idx += 1
            elif hline.startswith("-"):
                expected = hline[1:]
                if src_idx >= len(base_lines):
                    return None
                if base_lines[src_idx].rstrip("\r\n") != expected.rstrip("\r\n"):
                    return None
                src_idx += 1
            elif hline.startswith("+"):
                out.append(hline[1:])
            i += 1

    if not saw_hunk:
        return None
    out.extend(base_lines[src_idx:])
    return "".join(out)


def _git_show_text(repo_root: Path, rev: str, rel_path: str) -> str | None:
    if not rev:
        return None
    proc = _run_git(repo_root, ["show", f"{rev}:{rel_path}"], timeout=5.0)
    if proc.returncode != 0:
        return None
    return str(proc.stdout or "")


def probe_patch_merge_conflicts(
    local_path: Path,
    *,
    peer_head_sha: str,
    peer_patch_text: str,
    overlap_paths: Sequence[str],
) -> dict[str, Any]:
    """Run zero-pollution three-way merge probe (`git merge-file`) in temp files."""
    info = discover_git_repo_info(local_path)
    if info is None:
        return {"status": "not_git_repo", "files": []}
    repo_root = Path(info["repo_root"])
    local_head = str(info.get("head_sha") or "")
    peer_head = str(peer_head_sha or "").strip()

    # Resolve common base commit when peer_head_sha is known locally; else fall back to local HEAD.
    base_rev = local_head
    if peer_head and local_head and peer_head != local_head:
        mb = _run_git(repo_root, ["merge-base", local_head, peer_head], timeout=5.0)
        if mb.returncode == 0 and str(mb.stdout or "").strip():
            base_rev = str(mb.stdout or "").strip()

    peer_sections = _split_patch_by_file(peer_patch_text)
    results: list[dict[str, Any]] = []
    conflict_count = 0
    auto_mergeable_count = 0

    with tempfile.TemporaryDirectory(prefix="sc-merge-probe-") as tmpdir:
        tmp = Path(tmpdir)
        for raw_rel in overlap_paths:
            rel = normalize_rel_path(raw_rel)
            if not rel:
                continue
            key = canonical_path_key(rel)
            file_patch = peer_sections.get(key, "")
            if not file_patch:
                results.append(
                    {
                        "rel_path": rel,
                        "merge_status": "no_peer_patch",
                        "conflict_hunks": 0,
                    }
                )
                continue

            local_file = _safe_repo_file(repo_root, rel)
            if local_file is None or is_binary_non_patch_path(rel):
                results.append(
                    {
                        "rel_path": rel,
                        "merge_status": "binary_or_unprobed",
                        "conflict_hunks": 0,
                    }
                )
                continue

            base_text = _git_show_text(repo_root, base_rev, rel)
            if base_text is None:
                base_text = ""
            peer_base_text = (
                _git_show_text(repo_root, peer_head, rel)
                if peer_head and peer_head != base_rev
                else None
            )
            if peer_base_text is None:
                peer_base_text = base_text

            theirs_text = _apply_unified_diff_to_text(peer_base_text, file_patch)
            if theirs_text is None:
                results.append(
                    {
                        "rel_path": rel,
                        "merge_status": "base_diverged_manual_check",
                        "conflict_hunks": 0,
                    }
                )
                continue

            ours_text = (
                local_file.read_text(encoding="utf-8", errors="replace")
                if local_file.is_file()
                else ""
            )

            ours_f = tmp / "ours.txt"
            base_f = tmp / "base.txt"
            theirs_f = tmp / "theirs.txt"
            ours_f.write_text(ours_text, encoding="utf-8", newline="\n")
            base_f.write_text(base_text, encoding="utf-8", newline="\n")
            theirs_f.write_text(theirs_text, encoding="utf-8", newline="\n")

            mproc = _run_git(
                tmp,
                [
                    "merge-file",
                    "-p",
                    "-L",
                    "local",
                    "-L",
                    "base",
                    "-L",
                    "peer",
                    str(ours_f),
                    str(base_f),
                    str(theirs_f),
                ],
                timeout=8.0,
            )
            if mproc.returncode == 0:
                auto_mergeable_count += 1
                results.append(
                    {
                        "rel_path": rel,
                        "merge_status": "auto_mergeable",
                        "conflict_hunks": 0,
                    }
                )
            elif mproc.returncode > 0:
                conflict_count += 1
                # Extract only the conflict marker blocks for compact reporting.
                merged_lines = str(mproc.stdout or "").splitlines()
                snippets: list[str] = []
                in_block = False
                block: list[str] = []
                for mline in merged_lines:
                    if mline.startswith("<<<<<<<"):
                        in_block = True
                        block = [mline]
                    elif in_block:
                        block.append(mline)
                        if mline.startswith(">>>>>>>"):
                            in_block = False
                            snippets.append("\n".join(block[:24]))
                            if len(snippets) >= 3:
                                break
                results.append(
                    {
                        "rel_path": rel,
                        "merge_status": "text_conflict",
                        "conflict_hunks": int(mproc.returncode),
                        "conflict_snippets": snippets,
                    }
                )
            else:
                results.append(
                    {
                        "rel_path": rel,
                        "merge_status": "probe_failed",
                        "conflict_hunks": 0,
                    }
                )

    return {
        "status": "ok",
        "base_rev": base_rev,
        "conflict_file_count": conflict_count,
        "auto_mergeable_count": auto_mergeable_count,
        "files": results,
    }
