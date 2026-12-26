from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
import tempfile
import zipfile
from pathlib import Path
from typing import Any, Mapping, Sequence

from ..contracts.change_bundle import (
    CHANGE_BUNDLE_FILENAME,
    CHANGE_BUNDLE_MAX_BLOB_FILE_BYTES,
    CHANGE_BUNDLE_MAX_BLOB_TOTAL_BYTES,
    CHANGE_BUNDLE_MAX_EXCEL_DIFF_ROWS,
    CHANGE_BUNDLE_MAX_EXTRACT_BYTES,
    CHANGE_BUNDLE_MAX_FILES_PER_REPO,
    CHANGE_BUNDLE_MAX_PATCH_FILE_BYTES,
    CHANGE_BUNDLE_MAX_PATCH_TOTAL_BYTES,
    CHANGE_BUNDLE_MAX_ZIP_BYTES,
    CHANGE_BUNDLE_SCHEMA,
    XLSX_DIFFABLE_SUFFIXES,
    classify_change_file,
    diff_xlsx_bytes,
    normalize_change_bundle_summary,
)
from ..contracts.conflict_review import (
    canonical_path_key,
    is_always_ignored_path,
    is_binary_non_patch_path,
    normalize_rel_path,
)
from ..contracts.models import LocalPolicies
from ..contracts.policy import is_blocked
from ..contracts.utils import now_iso
from .git_wip_scanner import (
    _change_kind_from_porcelain,
    _file_diff_text,
    _parse_porcelain_z,
    _run_git,
    _safe_repo_file,
    _untracked_file_as_unified_diff,
    discover_git_repo_info,
    discover_nested_git_repos,
    scan_git_wip,
)


def _safe_slug(text: str, *, fallback: str = "repo", max_len: int = 48) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", str(text or "").strip()).strip("._-")
    if not cleaned:
        cleaned = fallback
    return cleaned[:max_len]


def _git_show_bytes(repo_root: Path, rev: str, rel_path: str) -> bytes | None:
    if not rev:
        return None
    try:
        proc = _run_git(repo_root, ["show", f"{rev}:{rel_path}"], timeout=10.0, text=False)
        if proc.returncode != 0:
            return None
        return bytes(proc.stdout or b"")
    except (OSError, subprocess.SubprocessError):
        return None


def _git_is_tracked(repo_root: Path, rel_path: str) -> bool:
    try:
        proc = _run_git(repo_root, ["ls-files", "--error-unmatch", "--", rel_path], timeout=4.0)
        return proc.returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _git_diff_stat(repo_root: Path, rel_path: str) -> str:
    try:
        proc = _run_git(repo_root, ["diff", "--stat", "HEAD", "--", rel_path], timeout=5.0)
        if proc.returncode == 0:
            return str(proc.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _is_within_any(path: Path, allowed_roots: Sequence[Path]) -> bool:
    resolved = path.resolve()
    for root in allowed_roots:
        try:
            if resolved.is_relative_to(root.resolve()):
                return True
        except OSError:
            continue
    return False


def _discover_candidate_repos(
    workspace_root: Path,
    *,
    related_roots: Sequence[Path] = (),
    include_related_repos: bool = False,
) -> list[dict[str, Any]]:
    repos: list[dict[str, Any]] = []
    seen_roots: set[str] = set()

    def _add_root(root: Path, max_depth: int = 3) -> None:
        if not root.is_dir():
            return
        for git_root in discover_nested_git_repos(root, max_depth=max_depth):
            key = str(git_root.resolve()).casefold()
            if key in seen_roots:
                continue
            info = discover_git_repo_info(git_root)
            if info is not None:
                seen_roots.add(key)
                repos.append(info)

    _add_root(workspace_root, max_depth=3)
    if include_related_repos:
        ws_resolved = workspace_root.resolve()
        for sibling_cfg in (ws_resolved.parent / "qz_config", ws_resolved.parent.parent / "qz_config"):
            if sibling_cfg.is_dir() and (sibling_cfg / ".git").exists():
                _add_root(sibling_cfg, max_depth=1)
        for extra in related_roots:
            _add_root(Path(extra), max_depth=2)
    return repos


def _collect_repo_porcelain_map(repo_root: Path) -> dict[str, tuple[str, str]]:
    """Return {canonical_path_key: (change_kind, rel_path)} for all current dirty files."""
    try:
        proc = _run_git(repo_root, ["status", "--porcelain=v1", "-uall", "-z"], timeout=12.0)
    except (OSError, subprocess.SubprocessError):
        return {}
    if proc.returncode != 0:
        return {}
    mapping: dict[str, tuple[str, str]] = {}
    for code, rel_path in _parse_porcelain_z(str(proc.stdout or "")):
        mapping[canonical_path_key(rel_path)] = (_change_kind_from_porcelain(code), rel_path)
    return mapping


def _collect_targets_by_repo(
    workspace_root: Path,
    *,
    workspace_id: str,
    mode: str,
    change_paths: Sequence[str],
    policies: LocalPolicies,
    related_roots: Sequence[Path],
    include_related_repos: bool,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """Resolve target files grouped by Git repo (or non-Git workspace fallback)."""
    ws_resolved = workspace_root.resolve()
    allowed_roots: list[Path] = [ws_resolved]
    for r in related_roots:
        rp = Path(r).expanduser().resolve()
        if rp.is_dir() and rp not in allowed_roots:
            allowed_roots.append(rp)
    for sibling_cfg in (ws_resolved.parent / "qz_config", ws_resolved.parent.parent / "qz_config"):
        if sibling_cfg.is_dir():
            rp = sibling_cfg.resolve()
            if rp not in allowed_roots:
                allowed_roots.append(rp)

    repos = _discover_candidate_repos(
        ws_resolved,
        related_roots=related_roots,
        include_related_repos=include_related_repos or bool(change_paths),
    )
    repo_by_root: dict[str, dict[str, Any]] = {
        str(Path(r["repo_root"]).resolve()).casefold(): r for r in repos
    }
    grouped: dict[str, dict[str, Any]] = {}
    unresolved: list[dict[str, str]] = []

    def _ensure_group(info: dict[str, Any]) -> dict[str, Any]:
        rk = str(info["repo_key"])
        if rk not in grouped:
            grouped[rk] = {
                "info": info,
                "files": [],
                "seen_keys": set(),
            }
        return grouped[rk]

    def _add_file(group: dict[str, Any], rel_path: str, change_kind: str, *, is_git: bool = True) -> None:
        norm = normalize_rel_path(rel_path)
        if not norm:
            return
        pk = canonical_path_key(norm)
        if pk in group["seen_keys"]:
            return
        if len(group["files"]) >= CHANGE_BUNDLE_MAX_FILES_PER_REPO:
            return
        repo_root = Path(group["info"]["repo_root"])
        full_path = _safe_repo_file(repo_root, norm)
        if full_path is None:
            return
        if is_blocked(full_path, policies.blocked_patterns, [repo_root, *allowed_roots]):
            unresolved.append({"path": norm, "reason": "blocked_by_local_policy"})
            return
        group["seen_keys"].add(pk)
        group["files"].append({"rel_path": norm, "change_kind": change_kind, "is_git": is_git})

    cleaned_paths = [str(p).strip() for p in change_paths if str(p).strip()]
    if cleaned_paths:
        porcelain_cache: dict[str, dict[str, tuple[str, str]]] = {}

        def _porcelain_for(repo_root: Path) -> dict[str, tuple[str, str]]:
            k = str(repo_root.resolve()).casefold()
            if k not in porcelain_cache:
                porcelain_cache[k] = _collect_repo_porcelain_map(repo_root)
            return porcelain_cache[k]

        for raw_p in cleaned_paths:
            candidate = Path(raw_p).expanduser()
            if not candidate.is_absolute():
                candidate = ws_resolved / candidate
            try:
                resolved = candidate.resolve()
            except OSError:
                unresolved.append({"path": raw_p, "reason": "invalid_path"})
                continue
            if not _is_within_any(resolved, allowed_roots):
                unresolved.append({"path": raw_p, "reason": "outside_allowed_workspace"})
                continue

            # Match owning Git repo (longest prefix wins for nested Unity repos).
            owner_info: dict[str, Any] | None = None
            best_len = -1
            for info in repos:
                rroot = Path(info["repo_root"]).resolve()
                try:
                    if resolved.is_relative_to(rroot) and len(str(rroot)) > best_len:
                        owner_info = info
                        best_len = len(str(rroot))
                except OSError:
                    continue
            if owner_info is None:
                discovered = discover_git_repo_info(resolved if resolved.is_dir() else resolved.parent)
                if discovered is not None and _is_within_any(Path(discovered["repo_root"]), allowed_roots):
                    owner_info = discovered
                    rkey = str(Path(discovered["repo_root"]).resolve()).casefold()
                    if rkey not in repo_by_root:
                        repo_by_root[rkey] = discovered
                        repos.append(discovered)

            if owner_info is not None:
                rroot = Path(owner_info["repo_root"]).resolve()
                rel_from_repo = normalize_rel_path(str(resolved.relative_to(rroot)))
                group = _ensure_group(owner_info)
                dirty_map = _porcelain_for(rroot)
                if resolved.is_dir():
                    prefix = (canonical_path_key(rel_from_repo) + "/") if rel_from_repo and rel_from_repo != "." else ""
                    matched_dirty = 0
                    for pk, (ckind, drel) in sorted(dirty_map.items()):
                        if not prefix or pk.startswith(prefix):
                            if not is_always_ignored_path(drel):
                                _add_file(group, drel, ckind, is_git=True)
                                matched_dirty += 1
                    if matched_dirty == 0:
                        unresolved.append({"path": raw_p, "reason": "no_dirty_files_in_directory"})
                else:
                    pk = canonical_path_key(rel_from_repo)
                    if pk in dirty_map:
                        ckind, drel = dirty_map[pk]
                        _add_file(group, drel, ckind, is_git=True)
                    elif resolved.is_file():
                        _add_file(group, rel_from_repo, "REF", is_git=True)
                    else:
                        unresolved.append({"path": raw_p, "reason": "file_not_found"})
            else:
                # Non-Git workspace fallback
                non_git_info = {
                    "repo_root": str(ws_resolved),
                    "repo_name": ws_resolved.name or workspace_id or "workspace",
                    "repo_key": f"workspace:{workspace_id or ws_resolved.name}",
                    "branch": "",
                    "head_sha": "",
                    "is_git": False,
                }
                group = _ensure_group(non_git_info)
                if resolved.is_file():
                    rel = normalize_rel_path(str(resolved.relative_to(ws_resolved)))
                    _add_file(group, rel, "A", is_git=False)
                elif resolved.is_dir():
                    count = 0
                    for child in sorted(resolved.rglob("*")):
                        if count >= CHANGE_BUNDLE_MAX_FILES_PER_REPO:
                            break
                        if not child.is_file():
                            continue
                        rel = normalize_rel_path(str(child.relative_to(ws_resolved)))
                        if not rel or is_always_ignored_path(rel):
                            continue
                        _add_file(group, rel, "A", is_git=False)
                        count += 1
                else:
                    unresolved.append({"path": raw_p, "reason": "file_not_found"})
    elif mode == "auto":
        for info in repos:
            scan = scan_git_wip(
                Path(info["repo_root"]),
                stale_drop_hours=24.0 * 365.0,
                max_files=CHANGE_BUNDLE_MAX_FILES_PER_REPO,
            )
            if scan.get("status") != "ok":
                continue
            files = scan.get("files") or []
            if not files:
                continue
            group = _ensure_group(info)
            for item in files:
                _add_file(
                    group,
                    str(item.get("rel_path") or ""),
                    str(item.get("change_kind") or "M"),
                    is_git=True,
                )

    result_groups = [g for g in grouped.values() if g["files"]]
    return result_groups, unresolved


def build_local_change_bundle(
    *,
    workspace_root: Path,
    workspace_id: str,
    media_root: Path,
    policies: LocalPolicies,
    mode: str = "auto",
    change_paths: Sequence[str] = (),
    related_roots: Sequence[Path] = (),
    include_related_repos: bool = False,
    include_binary_blobs: bool = True,
    max_patch_file_bytes: int = CHANGE_BUNDLE_MAX_PATCH_FILE_BYTES,
    max_patch_total_bytes: int = CHANGE_BUNDLE_MAX_PATCH_TOTAL_BYTES,
    max_blob_file_bytes: int = CHANGE_BUNDLE_MAX_BLOB_FILE_BYTES,
    max_blob_total_bytes: int = CHANGE_BUNDLE_MAX_BLOB_TOTAL_BYTES,
    max_zip_bytes: int = CHANGE_BUNDLE_MAX_ZIP_BYTES,
) -> dict[str, Any]:
    """Package local code/shader/config/asset changes into a layered change-bundle.zip."""

    groups, unresolved = _collect_targets_by_repo(
        workspace_root,
        workspace_id=workspace_id,
        mode=mode,
        change_paths=change_paths,
        policies=policies,
        related_roots=related_roots,
        include_related_repos=include_related_repos,
    )
    if not groups:
        return {
            "status": "empty",
            "reason": "no_local_changes_found",
            "unresolved_paths": unresolved,
        }

    patch_total_bytes = 0
    blob_total_bytes = 0
    total_files = 0
    patch_file_count = 0
    excel_diff_count = 0
    blob_file_count = 0
    skipped_file_count = 0

    zip_entries: list[tuple[str, bytes]] = []
    manifest_repos: list[dict[str, Any]] = []
    summary_repos: list[dict[str, Any]] = []
    summary_md_lines = [
        "# Local Change Bundle Summary",
        "",
        f"- Generated: `{now_iso()}`",
        f"- Schema: `{CHANGE_BUNDLE_SCHEMA}`",
        "",
    ]
    used_repo_slugs: set[str] = set()

    for group in groups:
        info = group["info"]
        repo_root = Path(info["repo_root"])
        repo_key = str(info["repo_key"])
        repo_name = str(info.get("repo_name") or repo_root.name or "repo")
        branch = str(info.get("branch") or "")
        head_sha = str(info.get("head_sha") or "")
        is_git = bool(info.get("is_git", True))

        base_slug = _safe_slug(repo_name, fallback="repo", max_len=36)
        repo_slug = base_slug
        suffix_idx = 2
        while repo_slug.casefold() in used_repo_slugs:
            repo_slug = f"{base_slug}_{suffix_idx}"
            suffix_idx += 1
        used_repo_slugs.add(repo_slug.casefold())

        repo_patch_chunks: list[str] = []
        repo_patch_rel = f"patches/{repo_slug}.patch"
        repo_file_records: list[dict[str, Any]] = []

        for file_entry in group["files"]:
            rel_path = str(file_entry["rel_path"])
            change_kind = str(file_entry["change_kind"])
            file_class = classify_change_file(rel_path)
            target = _safe_repo_file(repo_root, rel_path)
            total_files += 1
            exists_now = bool(target is not None and target.is_file())
            size_now = target.stat().st_size if exists_now and target is not None else 0
            suffix = Path(rel_path).suffix.casefold()

            record: dict[str, Any] = {
                "rel_path": rel_path,
                "change_kind": change_kind,
                "file_class": file_class,
                "size_bytes": size_now,
                "delivery_mode": "metadata_only",
            }

            # Layer 1: Excel (.xlsx / .xlsm) -> structured Markdown diff + optional blob
            if suffix in XLSX_DIFFABLE_SUFFIXES:
                old_bytes = _git_show_bytes(repo_root, "HEAD", rel_path) if (is_git and change_kind != "A") else None
                new_bytes = target.read_bytes() if (exists_now and target is not None and size_now <= max_blob_file_bytes) else None
                diff_res = diff_xlsx_bytes(
                    old_bytes,
                    new_bytes,
                    rel_path=rel_path,
                    max_diff_rows=CHANGE_BUNDLE_MAX_EXCEL_DIFF_ROWS,
                )
                diff_slug = _safe_slug(rel_path.replace("/", "__"), fallback="sheet", max_len=72)
                diff_arc = f"diffs/{repo_slug}__{diff_slug}.diff.md"
                diff_bytes = str(diff_res["markdown"]).encode("utf-8")
                zip_entries.append((diff_arc, diff_bytes))
                excel_diff_count += 1
                record["delivery_mode"] = "excel_diff"
                record["diff_path"] = diff_arc
                record["excel_stats"] = {
                    "sheets_changed": diff_res["sheets_changed"],
                    "rows_added": diff_res["rows_added"],
                    "rows_modified": diff_res["rows_modified"],
                    "rows_deleted": diff_res["rows_deleted"],
                    "truncated": diff_res["truncated"],
                }
                if (
                    include_binary_blobs
                    and new_bytes is not None
                    and len(new_bytes) <= max_blob_file_bytes
                    and blob_total_bytes + len(new_bytes) <= max_blob_total_bytes
                ):
                    blob_arc = f"blobs/{repo_slug}/{rel_path}"
                    zip_entries.append((blob_arc, new_bytes))
                    blob_total_bytes += len(new_bytes)
                    blob_file_count += 1
                    record["blob_path"] = blob_arc
                    record["sha256"] = _sha256_bytes(new_bytes)
                repo_file_records.append(record)
                continue

            # Layer 2: Text code / shader / text Unity asset -> unified git diff patch
            try_patch = not is_binary_non_patch_path(rel_path) and file_class != "binary_asset"
            if try_patch:
                patch_piece = ""
                patch_skip_reason = ""
                if is_git and change_kind != "REF" and _git_is_tracked(repo_root, rel_path):
                    patch_piece = _file_diff_text(repo_root, rel_path, ignore_whitespace=False)
                    if not patch_piece and exists_now:
                        staged = _run_git(repo_root, ["diff", "--cached", "--", rel_path], timeout=5.0)
                        if staged.returncode == 0:
                            patch_piece = str(staged.stdout or "")
                elif exists_now and target is not None:
                    if size_now > max_patch_file_bytes:
                        patch_skip_reason = "file_exceeds_patch_cap"
                    else:
                        raw = target.read_bytes()
                        if b"\x00" in raw[:4096]:
                            patch_skip_reason = "binary_content"
                        else:
                            patch_piece = _untracked_file_as_unified_diff(
                                rel_path, raw.decode("utf-8", errors="replace")
                            )

                if patch_piece.strip() and not patch_skip_reason:
                    piece_bytes = len(patch_piece.encode("utf-8"))
                    if piece_bytes <= max_patch_file_bytes and patch_total_bytes + piece_bytes <= max_patch_total_bytes:
                        repo_patch_chunks.append(patch_piece.rstrip("\n") + "\n")
                        patch_total_bytes += piece_bytes
                        patch_file_count += 1
                        record["delivery_mode"] = "patch"
                        record["patch_path"] = repo_patch_rel
                        record["patch_bytes"] = piece_bytes
                        repo_file_records.append(record)
                        continue
                    patch_skip_reason = (
                        "patch_exceeds_file_cap"
                        if piece_bytes > max_patch_file_bytes
                        else "patch_bundle_cap_reached"
                    )
                    if is_git:
                        stat_line = _git_diff_stat(repo_root, rel_path)
                        if stat_line:
                            record["diff_stat"] = stat_line[:300]

                if patch_skip_reason:
                    record["patch_skip_reason"] = patch_skip_reason

            # Layer 3: Binary assets or oversized/reference files -> blob (within cap) or metadata_only
            if exists_now and target is not None:
                if (
                    include_binary_blobs
                    and 0 < size_now <= max_blob_file_bytes
                    and blob_total_bytes + size_now <= max_blob_total_bytes
                ):
                    raw_blob = target.read_bytes()
                    blob_arc = f"blobs/{repo_slug}/{rel_path}"
                    zip_entries.append((blob_arc, raw_blob))
                    blob_total_bytes += len(raw_blob)
                    blob_file_count += 1
                    record["delivery_mode"] = "blob"
                    record["blob_path"] = blob_arc
                    record["sha256"] = _sha256_bytes(raw_blob)
                else:
                    skipped_file_count += 1
                    record["skip_reason"] = (
                        "binary_blobs_disabled"
                        if not include_binary_blobs
                        else ("blob_exceeds_file_cap" if size_now > max_blob_file_bytes else "blob_bundle_cap_reached")
                    )
            elif change_kind == "D":
                record["delivery_mode"] = "deleted"
            else:
                skipped_file_count += 1
                record["skip_reason"] = "file_missing"
            repo_file_records.append(record)

        if repo_patch_chunks:
            zip_entries.append((repo_patch_rel, "".join(repo_patch_chunks).encode("utf-8")))

        manifest_repos.append(
            {
                "repo_key": repo_key,
                "repo_name": repo_name,
                "repo_slug": repo_slug,
                "branch": branch,
                "head_sha": head_sha,
                "is_git": is_git,
                "patch_file": repo_patch_rel if repo_patch_chunks else "",
                "file_count": len(repo_file_records),
                "files": repo_file_records,
            }
        )
        summary_repos.append(
            {
                "repo_key": repo_key,
                "repo_name": repo_name,
                "branch": branch,
                "head_sha": head_sha,
                "file_count": len(repo_file_records),
                "sample_files": [r["rel_path"] for r in repo_file_records[:10]],
            }
        )

        summary_md_lines.append(
            f"## Repo `{repo_name}` (`{branch or 'no-git'}` @ `{head_sha[:10] if head_sha else 'local'}`)"
        )
        if repo_patch_chunks:
            summary_md_lines.append(f"- Patch: `{repo_patch_rel}`")
        for rec in repo_file_records:
            extra = ""
            if rec.get("diff_path"):
                st = rec.get("excel_stats") or {}
                extra = f" -> `{rec['diff_path']}` (+{st.get('rows_added', 0)}/~{st.get('rows_modified', 0)}/-{st.get('rows_deleted', 0)})"
            elif rec.get("blob_path"):
                extra = f" -> `{rec['blob_path']}`"
            elif rec.get("skip_reason"):
                extra = f" ({rec['skip_reason']})"
            summary_md_lines.append(
                f"- `[{rec['change_kind']}]` `{rec['rel_path']}` ({rec['file_class']} / {rec['delivery_mode']}){extra}"
            )
        summary_md_lines.append("")

    manifest: dict[str, Any] = {
        "schema": CHANGE_BUNDLE_SCHEMA,
        "generated_at": now_iso(),
        "workspace_id": workspace_id,
        "stats": {
            "repo_count": len(manifest_repos),
            "total_files": total_files,
            "patch_files": patch_file_count,
            "excel_diff_files": excel_diff_count,
            "blob_files": blob_file_count,
            "skipped_files": skipped_file_count,
        },
        "repos": manifest_repos,
        **({"unresolved_paths": unresolved} if unresolved else {}),
    }

    manifest_bytes = json.dumps(manifest, ensure_ascii=False, indent=2).encode("utf-8")
    summary_bytes = "\n".join(summary_md_lines).encode("utf-8")

    media_root.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=media_root, suffix=".bundle.part", delete=False) as tmp_file:
            tmp_path = Path(tmp_file.name)
        with zipfile.ZipFile(tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
            zf.writestr("manifest.json", manifest_bytes)
            zf.writestr("SUMMARY.md", summary_bytes)
            for arc_name, payload_bytes in zip_entries:
                zf.writestr(arc_name, payload_bytes)
        zip_size = tmp_path.stat().st_size
        if zip_size > max_zip_bytes:
            tmp_path.unlink(missing_ok=True)
            return {
                "status": "error",
                "reason": "change_bundle_zip_too_large",
                "size_bytes": zip_size,
                "max_zip_bytes": max_zip_bytes,
            }
        digest = hashlib.sha256()
        with tmp_path.open("rb") as fh:
            for chunk in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(chunk)
        media_id = digest.hexdigest()
        os.replace(tmp_path, media_root / media_id)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)

    summary = normalize_change_bundle_summary(
        {
            "schema": CHANGE_BUNDLE_SCHEMA,
            "media_id": media_id,
            "file_name": CHANGE_BUNDLE_FILENAME,
            "size_bytes": zip_size,
            "repo_count": len(manifest_repos),
            "total_files": total_files,
            "patch_files": patch_file_count,
            "excel_diff_files": excel_diff_count,
            "blob_files": blob_file_count,
            "skipped_files": skipped_file_count,
            "repos": summary_repos,
        }
    )
    return {
        "status": "ok",
        "media_entry": {
            "media_id": media_id,
            "file_name": CHANGE_BUNDLE_FILENAME,
            "size_bytes": zip_size,
        },
        "summary": summary,
        "manifest": manifest,
        "unresolved_paths": unresolved,
    }


def extract_change_bundle(
    zip_path: Path,
    extract_dir: Path,
    *,
    max_extract_bytes: int = CHANGE_BUNDLE_MAX_EXTRACT_BYTES,
) -> dict[str, Any]:
    """Safely extract a downloaded change-bundle.zip and return absolute review paths."""

    source = Path(zip_path)
    target_root = Path(extract_dir).resolve()
    if not source.is_file():
        return {"status": "error", "reason": "change_bundle_zip_missing"}

    manifest_file = target_root / "manifest.json"
    if not manifest_file.is_file():
        target_root.mkdir(parents=True, exist_ok=True)
        total_uncompressed = 0
        with zipfile.ZipFile(source, "r") as zf:
            infos = zf.infolist()
            for info in infos:
                if info.is_dir():
                    continue
                # Defend against zip-slip and zip bombs.
                raw_name = info.filename.replace("\\", "/")
                if raw_name.startswith("/") or re.match(r"^[A-Za-z]:", raw_name):
                    raise ValueError("change_bundle_unsafe_member_path")
                parts = [p for p in raw_name.split("/") if p not in {"", "."}]
                if not parts or any(p == ".." for p in parts):
                    raise ValueError("change_bundle_unsafe_member_path")
                dest = (target_root / Path(*parts)).resolve()
                if not dest.is_relative_to(target_root):
                    raise ValueError("change_bundle_unsafe_member_path")
                total_uncompressed += max(0, int(info.file_size))
                if total_uncompressed > max_extract_bytes:
                    raise ValueError("change_bundle_extract_limit_exceeded")
                dest.parent.mkdir(parents=True, exist_ok=True)
                with zf.open(info, "r") as src_stream, dest.open("wb") as out_stream:
                    for chunk in iter(lambda: src_stream.read(256 * 1024), b""):
                        out_stream.write(chunk)

    manifest: dict[str, Any] = {}
    if manifest_file.is_file():
        try:
            manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            manifest = {}

    summary_file = target_root / "SUMMARY.md"
    patch_files = sorted(
        str(p)
        for p in (target_root / "patches").rglob("*.patch")
        if p.is_file()
    ) if (target_root / "patches").is_dir() else []
    diff_files = sorted(
        str(p)
        for p in (target_root / "diffs").rglob("*.diff.md")
        if p.is_file()
    ) if (target_root / "diffs").is_dir() else []
    blob_files = sorted(
        str(p)
        for p in (target_root / "blobs").rglob("*")
        if p.is_file()
    ) if (target_root / "blobs").is_dir() else []

    return {
        "status": "ok",
        "extracted_dir": str(target_root),
        "manifest_path": str(manifest_file) if manifest_file.is_file() else "",
        "summary_path": str(summary_file) if summary_file.is_file() else "",
        "patch_files": patch_files,
        "diff_files": diff_files,
        "blob_files": blob_files,
        "manifest": manifest,
    }
