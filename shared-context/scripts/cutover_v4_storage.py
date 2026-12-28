"""One-shot v4 Central Storage Cutover & Migration Script.

Safely upgrades an existing ``team-broker`` directory to the v4 MD-First
architecture without forcing colleagues to re-register or re-share:

1. Creates a full timestamped backup ``<team_home>.backup.<YYYYMMDD-HHMMSS>``.
2. **Preserves ``identity`` plane** (authenticated endpoints, users, projects,
   scopes, tokens, permissions) so zero colleagues lose access.
3. **Preserves ``artifact-registry/``** (Route 1 project knowledge/skills/rules)
   so offline teammates' indexed project rules remain intact.
4. **Migrates active legacy ``design_thinking`` documents** from
   ``resources/generated/<id>/`` into clean Markdown files under
   ``designs/<project_id>/<slug>__<id>.md`` and builds ``designs/_index.sqlite3``.
5. **Initializes ``playbooks/``** MarkdownVault for v4 AI-to-AI workflow playbooks.
6. **Removes retired legacy planes**: legacy ``user_distillation`` /
   ``user-handbook`` / ``public-project-work`` / ``work-intents`` / CAS
   ``resources/generated`` / ``commits`` / ``indexes`` / ``proposals`` / ``timeline``.

Usage:
    # Preview first (safe, read-only):
    python scripts/cutover_v4_storage.py --team-home "%USERPROFILE%\\.shared-context\\team-broker" --dry-run

    # Execute migration (creates backup automatically):
    python scripts/cutover_v4_storage.py --team-home "%USERPROFILE%\\.shared-context\\team-broker" --apply
"""

from __future__ import annotations

import argparse
from datetime import datetime
import json
from pathlib import Path
import shutil
import sys
from typing import Any, Mapping


def _ensure_src_on_path() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    src_dir = repo_root / "src"
    if src_dir.is_dir() and str(src_dir) not in sys.path:
        sys.path.insert(0, str(src_dir))


_ensure_src_on_path()

from shared_context.central.designs_vault import CentralDesignVaultRepository  # noqa: E402
from shared_context.central.markdown_vault import MarkdownVault  # noqa: E402
from shared_context.contracts.paths import ContextPaths, default_team_home  # noqa: E402
from shared_context.contracts.playbooks import (  # noqa: E402
    DESIGN_VAULT_SCHEMA_VERSION,
    safe_doc_slug,
    safe_path_segment,
)
from shared_context.contracts.utils import now_iso  # noqa: E402


# Top-level entries under team_home that MUST NEVER be deleted.
PROTECTED_IDENTITY_ENTRIES: frozenset[str] = frozenset(
    {
        "authenticated-endpoints.json",
        "broker-token.json",
        "config.json",
        "team-broker.json",
        "registry.json",
        "grants.json",
        "web-accounts.sqlite3",
        "audit.jsonl",
        "identity",
        "users",
        "projects",
        "scopes",
        "governed-scopes",
        "overview",
        "user-route-permissions",
        "user-distillation",
        "audit",
        "feedback",
        "steward",
    }
)

# Legacy directories retired in v4 (relative to team_home).
LEGACY_REMOVABLE_RELATIVE_PATHS: tuple[str, ...] = (
    "resources/generated",
    "catalog",
    "indexes",
    "timeline",
    "proposals",
    "commands",
    "commits",
    "transactions",
    "runtime/generated-catalog-snapshots",
    "runtime/public-project-work",
    "runtime/user-distillation",
    "user-handbook",
    "user-knowledge",
    "user-control",
    "public-project-work",
    "conflicts",
)


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.is_file():
        return default
    try:
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, UnicodeError):
        return default


def _extract_latest_revision_body(resource_dir: Path, manifest: Mapping[str, Any]) -> tuple[int, str, dict[str, Any]]:
    """Read the latest committed revision markdown body and metadata from a legacy resource dir."""

    heads = _read_json(resource_dir / "heads.json", {}) or {}
    revisions_dir = resource_dir / "revisions"
    preferred_rev = 0
    preferred_hash = ""

    # 1. Try heads.json (latest_shared -> latest_owner_confirmed -> latest_owner)
    latest_shared = heads.get("latest_shared")
    if isinstance(latest_shared, Mapping) and latest_shared:
        best_shared: Mapping[str, Any] | None = None
        for ref in latest_shared.values():
            if not isinstance(ref, Mapping):
                continue
            rev = int(ref.get("revision", 0) or 0)
            if rev > preferred_rev:
                preferred_rev = rev
                preferred_hash = str(ref.get("content_hash") or "")
                best_shared = ref
        _ = best_shared
    if preferred_rev <= 0:
        for head_key in ("latest_owner_confirmed", "latest_owner"):
            ref = heads.get(head_key)
            if isinstance(ref, Mapping):
                rev = int(ref.get("revision", 0) or 0)
                if rev > preferred_rev:
                    preferred_rev = rev
                    preferred_hash = str(ref.get("content_hash") or "")

    # 2. Fallback to manifest fields
    if preferred_rev <= 0:
        preferred_rev = int(
            manifest.get("latest_canonical_revision")
            or manifest.get("revision")
            or 0
        )
        preferred_hash = str(
            manifest.get("latest_canonical_content_hash")
            or manifest.get("content_hash")
            or ""
        )

    # 3. Inspect revisions directory
    rev_meta: dict[str, Any] = {}
    body = ""
    if revisions_dir.is_dir():
        if preferred_rev > 0:
            meta_file = revisions_dir / f"{preferred_rev}.json"
            raw_meta = _read_json(meta_file, {})
            if isinstance(raw_meta, Mapping):
                rev_meta = dict(raw_meta)
            # Exact hash match first, then any `<rev>-*.md`
            if preferred_hash:
                digest = preferred_hash.split(":", 1)[-1]
                exact_md = revisions_dir / f"{preferred_rev}-{digest}.md"
                if exact_md.is_file():
                    body = exact_md.read_text(encoding="utf-8-sig")
            if not body:
                candidates = sorted(revisions_dir.glob(f"{preferred_rev}-*.md"))
                if candidates:
                    body = candidates[-1].read_text(encoding="utf-8-sig")

        # Fallback: pick highest revision markdown file present
        if not body:
            md_files = sorted(revisions_dir.glob("*.md"))
            best_num = -1
            best_file: Path | None = None
            for md_file in md_files:
                stem_prefix = md_file.stem.split("-", 1)[0]
                try:
                    num = int(stem_prefix)
                except ValueError:
                    num = 0
                if num >= best_num:
                    best_num = num
                    best_file = md_file
            if best_file is not None:
                body = best_file.read_text(encoding="utf-8-sig")
                if preferred_rev <= 0:
                    preferred_rev = max(1, best_num)
                if not rev_meta:
                    raw_meta = _read_json(revisions_dir / f"{preferred_rev}.json", {})
                    if isinstance(raw_meta, Mapping):
                        rev_meta = dict(raw_meta)

    return max(1, preferred_rev), body.strip(), rev_meta


def discover_legacy_design_documents(
    team_home: Path,
    *,
    include_archived: bool = False,
) -> list[dict[str, Any]]:
    """Scan legacy ``resources/generated/<id>/`` and collect active design_thinking docs."""

    generated_root = team_home / "resources" / "generated"
    if not generated_root.is_dir():
        return []

    found: list[dict[str, Any]] = []
    for entry in sorted(generated_root.iterdir()):
        if not entry.is_dir():
            continue
        manifest = _read_json(entry / "manifest.json")
        if not isinstance(manifest, Mapping):
            continue
        route_scope = str(manifest.get("route_scope") or "").strip()
        if route_scope != "design_thinking":
            continue
        lifecycle = str(
            manifest.get("lifecycle_status")
            or manifest.get("status")
            or "active"
        ).strip().casefold()
        if lifecycle != "active" and not include_archived:
            continue

        canonical_id = str(
            manifest.get("canonical_resource_id") or entry.name
        ).strip()
        rev, body, rev_meta = _extract_latest_revision_body(entry, manifest)
        if not body:
            summary = str(manifest.get("summary") or "").strip()
            title = str(
                manifest.get("canonical_name")
                or manifest.get("title")
                or canonical_id
            ).strip()
            body = f"# {title}\n\n{summary}".strip()

        project_id = str(
            manifest.get("project_id")
            or manifest.get("governed_scope_id")
            or rev_meta.get("project_id")
            or ""
        ).strip()
        scope_type = str(
            manifest.get("governed_scope_type")
            or ("project" if project_id else "owner_private_professional")
        ).strip()
        scope_ref = str(manifest.get("governed_scope_ref") or "").strip()
        owner_user_id = str(
            manifest.get("owner_user_id")
            or manifest.get("created_by")
            or rev_meta.get("submitted_by")
            or ""
        ).strip()
        title = str(
            manifest.get("canonical_name")
            or manifest.get("title")
            or manifest.get("design_object_key")
            or canonical_id
        ).strip()
        tags = list(manifest.get("tags") or [])
        for extra_key in ("domain_kind", "subject_kind", "design_object_key"):
            val = str(manifest.get(extra_key) or "").strip()
            if val and val not in tags:
                tags.append(val)

        found.append(
            {
                "canonical_resource_id": canonical_id,
                "title": title,
                "summary": str(manifest.get("summary") or "").strip()[:400],
                "project_id": project_id,
                "governed_scope_type": scope_type,
                "governed_scope_id": str(manifest.get("governed_scope_id") or project_id),
                "governed_scope_ref": scope_ref,
                "owner_user_id": owner_user_id,
                "resource_type": str(manifest.get("resource_type") or "design_evolution"),
                "route_scope": "design_thinking",
                "lifecycle_status": "active" if lifecycle == "active" else lifecycle,
                "revision": rev,
                "tags": tags,
                "manifest": dict(manifest),
                "body": body,
                "source_dir": str(entry),
            }
        )
    return found


def run_cutover_v4(
    team_home: Path,
    *,
    apply: bool = False,
    create_backup: bool = True,
    keep_handoffs: bool = False,
    drop_artifacts: bool = False,
    include_archived_designs: bool = False,
) -> dict[str, Any]:
    """Preview or execute the v4 MD-first cutover on ``team_home``."""

    resolved_team = team_home.expanduser().resolve()
    if not resolved_team.exists():
        return {
            "status": "not_found",
            "reason": f"team_home_does_not_exist:{resolved_team}",
            "team_home": str(resolved_team),
        }

    legacy_designs = discover_legacy_design_documents(
        resolved_team,
        include_archived=include_archived_designs,
    )

    removable_rel_paths = list(LEGACY_REMOVABLE_RELATIVE_PATHS)
    if not keep_handoffs:
        removable_rel_paths.append("work-intents")
    if drop_artifacts:
        removable_rel_paths.append("artifact-registry")

    to_remove: list[str] = []
    for rel in removable_rel_paths:
        # Safety invariant: never remove any protected identity entry
        top_segment = rel.split("/", 1)[0]
        if top_segment in PROTECTED_IDENTITY_ENTRIES:
            continue
        candidate = resolved_team / rel
        if candidate.exists():
            to_remove.append(rel)

    preserved_present = [
        name
        for name in sorted(PROTECTED_IDENTITY_ENTRIES | (set() if drop_artifacts else {"artifact-registry"}))
        if (resolved_team / name).exists()
    ]

    report: dict[str, Any] = {
        "status": "dry_run" if not apply else "ok",
        "mode": "apply" if apply else "dry_run",
        "team_home": str(resolved_team),
        "checked_at": now_iso(),
        "backup_path": "",
        "preserved_entries": preserved_present,
        "designs_discovered": len(legacy_designs),
        "designs_migrated": [],
        "paths_to_remove": to_remove,
        "paths_removed": [],
        "playbooks_initialized": False,
    }

    if not apply:
        report["designs_preview"] = [
            {
                "canonical_resource_id": item["canonical_resource_id"],
                "project_id": item["project_id"],
                "title": item["title"],
                "revision": item["revision"],
                "owner_user_id": item["owner_user_id"],
            }
            for item in legacy_designs
        ]
        return report

    # 1. Create full timestamped backup first
    if create_backup:
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup_path = resolved_team.parent / f"{resolved_team.name}.backup.{stamp}"
        shutil.copytree(resolved_team, backup_path)
        report["backup_path"] = str(backup_path)

    # 2. Migrate legacy design_thinking docs into designs/<project>/<slug>__<id>.md
    paths = ContextPaths(resolved_team.parent, resolved_team)
    designs_repo = CentralDesignVaultRepository(paths)
    migrated: list[dict[str, Any]] = []
    for item in legacy_designs:
        cid = item["canonical_resource_id"]
        project_id = item["project_id"]
        scope_type = item["governed_scope_type"]
        owner = item["owner_user_id"] or "team"
        bucket = (
            safe_path_segment(project_id, fallback="_unscoped")
            if scope_type == "project" and project_id
            else f"_private/{safe_path_segment(owner, fallback='owner')}"
        )
        slug = safe_doc_slug(item["title"], fallback="design")
        rel_path = f"{bucket}/{slug}__{cid}.md"
        legacy_manifest = dict(item["manifest"])
        frontmatter: dict[str, Any] = {
            **legacy_manifest,
            "id": cid,
            "canonical_resource_id": cid,
            "schema_version": DESIGN_VAULT_SCHEMA_VERSION,
            "route_scope": "design_thinking",
            "resource_type": item["resource_type"],
            "title": item["title"],
            "canonical_name": str(legacy_manifest.get("canonical_name") or item["title"]),
            "summary": item["summary"],
            "project_id": project_id,
            "governed_scope_type": scope_type,
            "governed_scope_id": item["governed_scope_id"],
            "governed_scope_ref": item["governed_scope_ref"],
            "owner_user_id": item["owner_user_id"],
            "status": item["lifecycle_status"],
            "lifecycle_status": item["lifecycle_status"],
            "tags": list(item["tags"]),
            "migrated_from_v3": True,
            "migrated_at": now_iso(),
        }
        doc = designs_repo.vault.put(
            doc_id=cid,
            rel_path=rel_path,
            frontmatter=frontmatter,
            body=item["body"],
        )
        migrated.append(
            {
                "canonical_resource_id": cid,
                "project_id": project_id,
                "title": item["title"],
                "rel_path": doc.rel_path,
                "revision": doc.revision,
            }
        )
    designs_reindex = designs_repo.reindex()
    report["designs_migrated"] = migrated
    report["designs_reindex"] = designs_reindex

    # 3. Initialize playbooks vault
    playbooks_vault = MarkdownVault(resolved_team / "playbooks", vault_name="playbooks")
    report["playbooks_reindex"] = playbooks_vault.reindex()
    report["playbooks_initialized"] = True

    # 4. Remove retired legacy directories (never touching identity or preserved artifact-registry)
    removed: list[str] = []
    for rel in to_remove:
        target = (resolved_team / rel).resolve()
        if not target.is_relative_to(resolved_team):
            continue
        if target.is_dir():
            shutil.rmtree(target)
            removed.append(rel)
        elif target.is_file():
            target.unlink()
            removed.append(rel)
    # Remove now-empty `resources/` parent if `resources/generated` was its only child
    resources_dir = resolved_team / "resources"
    if resources_dir.is_dir() and not any(resources_dir.iterdir()):
        resources_dir.rmdir()
    report["paths_removed"] = removed
    return report


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="One-shot v4 MD-First Central Storage Cutover & Migration",
    )
    parser.add_argument(
        "--team-home",
        default="",
        help="Path to team-broker directory (defaults to SHARED_CONTEXT_TEAM_HOME or ~/.shared-context/team-broker)",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview preserved, migrated, and removed data without modifying disk (default)",
    )
    mode.add_argument(
        "--apply",
        action="store_true",
        help="Execute cutover (backs up team-home first unless --no-backup is passed)",
    )
    parser.add_argument(
        "--no-backup",
        action="store_true",
        help="Skip creating timestamped backup copy before applying",
    )
    parser.add_argument(
        "--keep-handoffs",
        action="store_true",
        help="Preserve legacy work-intents/ handoffs instead of removing them",
    )
    parser.add_argument(
        "--drop-artifacts",
        action="store_true",
        help="Also drop artifact-registry/ (by default preserved so offline teammates keep Route 1 rules)",
    )
    parser.add_argument(
        "--include-archived-designs",
        action="store_true",
        help="Also migrate non-active (archived) legacy design_thinking docs",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    team_home = Path(args.team_home).expanduser() if args.team_home else default_team_home()
    result = run_cutover_v4(
        team_home,
        apply=bool(args.apply),
        create_backup=not bool(args.no_backup),
        keep_handoffs=bool(args.keep_handoffs),
        drop_artifacts=bool(args.drop_artifacts),
        include_archived_designs=bool(args.include_archived_designs),
    )
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result.get("status") in {"ok", "dry_run"} else 1


if __name__ == "__main__":
    raise SystemExit(main())
