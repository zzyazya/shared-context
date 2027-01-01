"""Central Playbooks service (v4 replacement for heavyweight user_distillation).

Stores every playbook as a human-readable Markdown file under
``team-broker/playbooks/`` via ``MarkdownVault``. Supports:
- ACL-first cross-member scenario recall (no member_id required!)
- Optional member_id filtering (backwards compatible)
- Draft playbooks immediately discoverable by same-project teammates' AI
- Owner edit / confirm / archive / restore / visibility switch / physical delete
- Feedback-weighted ranking (helpful boosts; outdated/unhelpful demotes)
"""

from __future__ import annotations

from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
import time
from typing import Any, Callable, Mapping, Sequence

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from ..contracts.paths import ContextPaths
from ..contracts.playbooks import (
    MAX_ACTIVE_GUARDRAILS_PER_PROJECT,
    PITFALL_COLD_ARCHIVE_DAYS,
    PLAYBOOK_KINDS,
    PLAYBOOK_STATUSES,
    PLAYBOOK_VISIBILITIES,
    clean_error_signatures,
    infer_playbook_lifecycle_stage,
    make_playbook_id,
    normalize_error_signature,
    normalize_playbook_payload,
    safe_doc_slug,
    safe_path_segment,
    validate_doc_id,
)
from ..contracts.sqlite_runtime import (
    initialize_runtime_sqlite,
    open_runtime_sqlite,
    runtime_sqlite_transaction,
)
from .feedback_store import CentralFeedbackStore
from .markdown_vault import (
    MarkdownVault,
    VaultConflictError,
    VaultDocument,
    VaultNotFoundError,
)
from .user_route_permissions import UserDistillationRoutePermissionStore


ANCHOR_HEALTH_SCHEMA_VERSION = "playbook_anchor_health.v1"
ANCHOR_HEALTH_CONSENSUS_MIN_REPORTERS = 2
_ANCHOR_HEALTH_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS anchor_health_meta (
        key TEXT PRIMARY KEY,
        value TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS playbook_anchor_reports (
        playbook_id TEXT NOT NULL,
        anchor_path TEXT NOT NULL,
        reporter_user_id TEXT NOT NULL,
        is_maintainer INTEGER NOT NULL DEFAULT 0,
        missing INTEGER NOT NULL DEFAULT 1,
        ref_name TEXT NOT NULL DEFAULT '',
        updated_at_epoch REAL NOT NULL,
        PRIMARY KEY (playbook_id, anchor_path, reporter_user_id)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_playbook_anchor_reports_lookup
        ON playbook_anchor_reports(playbook_id, missing)
    """,
)


class PlaybookAuthorizationError(PermissionError):
    """Caller is not authorized to view or modify the requested playbook."""


class CentralPlaybooksService:
    """MD-First personal workflow playbooks service with ACL & hybrid recall."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        scope_directory: GovernedScopeDirectory,
        route_permissions: UserDistillationRoutePermissionStore | None = None,
        member_profile_getter: Callable[[str, str], Mapping[str, Any]] | None = None,
        max_active_guardrails_per_project: int = MAX_ACTIVE_GUARDRAILS_PER_PROJECT,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.scope_directory = scope_directory
        self.route_permissions = route_permissions or UserDistillationRoutePermissionStore(
            self.paths
        )
        self.member_profile_getter = member_profile_getter
        self.max_active_guardrails_per_project = max(1, int(max_active_guardrails_per_project))
        self.vault = MarkdownVault(
            self.paths.team_root / "playbooks",
            vault_name="playbooks",
        )
        self.anchor_health_db_path = self.paths.team_root / "playbooks" / "_anchor_health.sqlite3"
        self._ensure_anchor_health_db()

    def _ensure_anchor_health_db(self) -> None:
        self.anchor_health_db_path.parent.mkdir(parents=True, exist_ok=True)
        initialize_runtime_sqlite(
            self.anchor_health_db_path,
            schema_statements=_ANCHOR_HEALTH_STATEMENTS,
            meta_table="anchor_health_meta",
            schema_version=ANCHOR_HEALTH_SCHEMA_VERSION,
            reset_required_error="playbook_anchor_health_schema_reset_required",
        )

    def _stale_anchors_map(self, playbook_ids: Sequence[str]) -> dict[str, list[str]]:
        clean_ids = [str(pid).strip() for pid in playbook_ids if str(pid).strip()]
        if not clean_ids or not self.anchor_health_db_path.is_file():
            return {}
        placeholders = ",".join("?" for _ in clean_ids)
        with closing(open_runtime_sqlite(self.anchor_health_db_path)) as db:
            rows = db.execute(
                f"""
                SELECT playbook_id, anchor_path, reporter_user_id, is_maintainer, missing
                FROM playbook_anchor_reports
                WHERE playbook_id IN ({placeholders})
                """,
                tuple(clean_ids),
            ).fetchall()
        grouped: dict[tuple[str, str], list[tuple[str, int, int]]] = {}
        for r in rows:
            key = (str(r["playbook_id"]), str(r["anchor_path"]))
            grouped.setdefault(key, []).append(
                (str(r["reporter_user_id"]), int(r["is_maintainer"] or 0), int(r["missing"] or 0))
            )
        out: dict[str, list[str]] = {}
        for (pb_id, anchor), reports in grouped.items():
            if anchor.startswith("~/"):
                continue
            # missing == 2 marks an anchor proven to live under a user's home directory
            # (e.g. ~/.agents/skills/popo-doc/*), NOT a repository path — never flag stale
            # just because another teammate or maintainer doesn't have that personal skill.
            if any(miss == 2 for _u, _m, miss in reports):
                continue
            missing_reporters = {u for u, _m, miss in reports if miss == 1}
            present_reporters = {u for u, _m, miss in reports if miss == 0}
            maintainer_missing = any(m == 1 and miss == 1 for _u, m, miss in reports)
            maintainer_present = any(m == 1 and miss == 0 for _u, m, miss in reports)
            if maintainer_present:
                continue
            if maintainer_missing or (
                len(missing_reporters) >= ANCHOR_HEALTH_CONSENSUS_MIN_REPORTERS
                and len(missing_reporters) > len(present_reporters)
            ):
                out.setdefault(pb_id, []).append(anchor)
        for pb_id in out:
            out[pb_id].sort()
        return out

    def _clear_anchor_reports(self, playbook_id: str) -> None:
        if not self.anchor_health_db_path.is_file():
            return
        with runtime_sqlite_transaction(self.anchor_health_db_path) as db:
            db.execute("DELETE FROM playbook_anchor_reports WHERE playbook_id=?", (str(playbook_id),))

    def report_anchor_health(
        self,
        principal: AuthenticatedPrincipal,
        reports: Sequence[Mapping[str, Any]],
        *,
        maintainer_project_ids: set[str] | None = None,
        is_admin: bool = False,
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Record zero-LLM repo-anchor existence reports verified against origin/HEAD (S4)."""
        self._ensure_anchor_health_db()
        authorized_projects = self._authorized_project_ids(principal)
        maint_set = set(maintainer_project_ids or ())
        now = time.time() if now_epoch is None else float(now_epoch)
        accepted = 0
        touched_ids: set[str] = set()
        submitted_ids: set[str] = set()
        rows_to_write: list[tuple[str, str, str, int, int, str, float]] = []

        for item in list(reports or [])[:200]:
            if not isinstance(item, Mapping):
                continue
            raw_pid = str(item.get("playbook_id") or "").strip()
            if not raw_pid:
                continue
            try:
                pb_id = validate_doc_id(raw_pid, field_name="playbook_id")
            except ValueError:
                continue
            doc = self.vault.get(pb_id)
            if doc is None:
                continue
            if not self._can_read_meta(principal, doc.frontmatter, authorized_projects):
                continue
            submitted_ids.add(pb_id)
            doc_proj = str(doc.frontmatter.get("project_id") or "")
            is_maint = int(bool(is_admin or (doc_proj and doc_proj in maint_set)))
            ref_name = str(item.get("ref_name") or "origin/HEAD").strip()[:64]
            for anchor in list(item.get("missing_anchors") or [])[:24]:
                clean_a = str(anchor or "").strip().replace("\\", "/")[:200]
                if clean_a and not clean_a.startswith("~/"):
                    rows_to_write.append((pb_id, clean_a, principal.user_id, is_maint, 1, ref_name, now))
                    accepted += 1
                    touched_ids.add(pb_id)
            for anchor in list(item.get("present_anchors") or [])[:24]:
                clean_a = str(anchor or "").strip().replace("\\", "/")[:200]
                if clean_a:
                    rows_to_write.append((pb_id, clean_a, principal.user_id, is_maint, 0, ref_name, now))
                    accepted += 1
                    touched_ids.add(pb_id)
            for anchor in list(item.get("global_anchors") or [])[:24]:
                clean_a = str(anchor or "").strip().replace("\\", "/")[:200]
                if clean_a:
                    rows_to_write.append((pb_id, clean_a, principal.user_id, is_maint, 2, ref_name, now))
                    accepted += 1
                    touched_ids.add(pb_id)

        if submitted_ids:
            with runtime_sqlite_transaction(self.anchor_health_db_path) as db:
                db.executemany(
                    "DELETE FROM playbook_anchor_reports WHERE playbook_id=? AND reporter_user_id=?",
                    [(pb_id, principal.user_id) for pb_id in sorted(submitted_ids)],
                )
                if rows_to_write:
                    db.executemany(
                        """
                        INSERT OR REPLACE INTO playbook_anchor_reports(
                            playbook_id, anchor_path, reporter_user_id, is_maintainer, missing, ref_name, updated_at_epoch
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        rows_to_write,
                    )

        eval_ids = sorted(submitted_ids | touched_ids)
        stale_map = self._stale_anchors_map(eval_ids) if eval_ids else {}
        return {
            "status": "ok",
            "accepted_reports": accepted,
            "playbooks_evaluated": len(eval_ids),
            "confirmed_stale_playbooks": len(stale_map),
            "stale_anchors_by_playbook": stale_map,
        }

    def stale_summary(
        self,
        principal: AuthenticatedPrincipal,
        *,
        project_id: str = "",
        limit: int = 10,
        feedback_store: CentralFeedbackStore | None = None,
    ) -> dict[str, Any]:
        """Return maintainer-facing Top N stale/downvoted playbooks for manual review (S4)."""
        listed = self.list_playbooks(
            principal,
            project_id=project_id,
            include_archived=False,
            include_body=False,
            feedback_store=feedback_store,
        )
        flagged: list[dict[str, Any]] = []
        for item in listed.get("playbooks", []):
            stale = list(item.get("stale_anchors") or [])
            fb = item.get("feedback") if isinstance(item.get("feedback"), Mapping) else {}
            negative = int(fb.get("outdated", 0) or 0) + int(fb.get("inaccurate", 0) or 0)
            helpful = int(fb.get("helpful", 0) or 0)
            if not stale and negative < 2:
                continue
            reasons: list[str] = []
            if stale:
                reasons.append(f"锚点缺失({len(stale)}): {', '.join(stale[:3])}")
            if negative >= 2:
                reasons.append(f"负面反馈 {negative} 次（有用 {helpful} 次）")
            flagged.append(
                {
                    "playbook_id": str(item.get("id") or ""),
                    "title": str(item.get("title") or ""),
                    "kind": str(item.get("kind") or "workflow"),
                    "status": str(item.get("status") or "draft"),
                    "owner_user_id": str(item.get("owner_user_id") or ""),
                    "owner_name": str(item.get("owner_name") or ""),
                    "stale_anchors": stale,
                    "negative_votes": negative,
                    "helpful_votes": helpful,
                    "reasons": reasons,
                    "updated_at": str(item.get("updated_at") or ""),
                }
            )
        flagged.sort(
            key=lambda x: (len(x["stale_anchors"]) > 0, x["negative_votes"], len(x["stale_anchors"])),
            reverse=True,
        )
        capped = flagged[: max(1, min(int(limit), 50))]
        return {
            "status": "ok",
            "project_id": str(project_id or ""),
            "count": len(capped),
            "total_flagged": len(flagged),
            "items": capped,
        }

    def archive_cold_guardrails(
        self,
        project_id: str,
        *,
        cold_days: int = PITFALL_COLD_ARCHIVE_DAYS,
        feedback_store: CentralFeedbackStore | None = None,
        team_id: str = "",
        now_epoch: float | None = None,
    ) -> dict[str, Any]:
        """Auto-archive unconfirmed draft guardrails untouched for >= cold_days with zero hits (S3 Gate 5)."""
        now = time.time() if now_epoch is None else float(now_epoch)
        cutoff = now - max(1, int(cold_days)) * 86400.0
        target_proj = str(project_id or "").strip()

        def _pred(meta: dict[str, Any]) -> bool:
            if target_proj and str(meta.get("project_id") or "") != target_proj:
                return False
            return (
                str(meta.get("kind") or "") == "guardrail"
                and str(meta.get("status") or "draft") == "draft"
            )

        candidates = self.vault.list_docs(filter_fn=_pred, include_body=False)
        if not candidates:
            return {"status": "ok", "archived_count": 0, "archived_ids": []}
        fb_map = (
            feedback_store.get_signals(team_id, [str(c["id"]) for c in candidates])
            if (feedback_store is not None and team_id)
            else {}
        )
        archived_ids: list[str] = []
        for item in candidates:
            pb_id = str(item.get("id") or "")
            fb = fb_map.get(pb_id, {})
            if int(fb.get("hit_count", 0) or 0) > 0 or int(fb.get("helpful", 0) or 0) > 0:
                continue
            updated_raw = str(item.get("updated_at") or item.get("created_at") or "").strip()
            ts_epoch = 0.0
            if updated_raw:
                try:
                    dt = datetime.fromisoformat(updated_raw.replace("Z", "+00:00"))
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    ts_epoch = dt.timestamp()
                except ValueError:
                    ts_epoch = 0.0
            if ts_epoch <= 0.0 or ts_epoch > cutoff:
                continue
            doc = self.vault.get(pb_id)
            if doc is None:
                continue
            fm = dict(doc.frontmatter)
            fm["status"] = "archived"
            self.vault.put(doc_id=pb_id, rel_path=doc.rel_path, frontmatter=fm, body=doc.body)
            archived_ids.append(pb_id)
        return {"status": "ok", "archived_count": len(archived_ids), "archived_ids": archived_ids}

    def _authorized_project_ids(self, principal: AuthenticatedPrincipal) -> set[str]:
        snapshot = self.scope_directory.collect_authorized_governed_scopes(
            principal, "read"
        )
        items = (
            snapshot.get("items", [])
            if isinstance(snapshot, Mapping)
            else list(snapshot)
        )
        project_ids: set[str] = set()
        for scope in items:
            if isinstance(scope, Mapping):
                scope_type = str(scope.get("scope_type") or "")
                pid = str(scope.get("subject_id") or scope.get("scope_id") or "")
            else:
                scope_type = str(getattr(scope, "scope_type", "") or "")
                pid = str(
                    getattr(scope, "subject_id", "")
                    or getattr(scope, "scope_id", "")
                    or ""
                )
            if scope_type == "project" and pid:
                project_ids.add(pid)
        return project_ids

    def _sharing_enabled(self, owner_user_id: str, team_id: str) -> bool:
        try:
            return bool(self.route_permissions.is_enabled(owner_user_id, team_id))
        except Exception:
            return False

    def _can_read_meta(
        self,
        principal: AuthenticatedPrincipal,
        meta: Mapping[str, Any],
        authorized_projects: set[str],
        *,
        include_archived: bool = False,
        include_draft: bool = True,
    ) -> bool:
        owner = str(meta.get("owner_user_id") or "")
        status = str(meta.get("status") or "draft").casefold()
        visibility = str(meta.get("visibility") or "project").casefold()
        project_id = str(meta.get("project_id") or "")
        is_owner = owner == principal.user_id

        if status == "archived" and not (is_owner and include_archived):
            return False
        if is_owner:
            return True
        if not include_draft and status != "confirmed":
            return False
        if visibility == "private":
            return False
        if not self._sharing_enabled(owner, principal.team_id):
            return False
        if visibility == "team":
            return True
        if visibility == "project" and project_id and project_id in authorized_projects:
            return True
        return False

    def _rel_path_for(
        self,
        *,
        playbook_id: str,
        owner_user_id: str,
        project_id: str,
        visibility: str,
        title: str,
    ) -> str:
        bucket = (
            "_team"
            if visibility == "team"
            else safe_path_segment(project_id, fallback="_personal")
        )
        owner_seg = safe_path_segment(owner_user_id, fallback="unknown")
        slug = safe_doc_slug(title, fallback="playbook")
        return f"{bucket}/{owner_seg}/{slug}__{playbook_id}.md"

    def _owner_profile(self, principal: AuthenticatedPrincipal) -> tuple[str, str]:
        if self.member_profile_getter is None:
            return "", ""
        try:
            profile = self.member_profile_getter(principal.team_id, principal.user_id) or {}
            return (
                str(profile.get("display_name") or "").strip(),
                str(profile.get("job_title") or "").strip(),
            )
        except Exception:
            return "", ""

    def upsert(
        self,
        principal: AuthenticatedPrincipal,
        payload: Mapping[str, Any],
        *,
        feedback_store: CentralFeedbackStore | None = None,
    ) -> dict[str, Any]:
        profile_name, profile_role = self._owner_profile(principal)
        normalized = normalize_playbook_payload(
            payload,
            owner_user_id=principal.user_id,
            owner_name=str(payload.get("owner_name") or profile_name),
            owner_role=str(payload.get("owner_role") or profile_role),
        )
        fm = dict(normalized["frontmatter"])
        body = normalized["body"]
        requested_id = normalized["id"]

        # Verify project membership if scoped to a project
        project_id = str(fm.get("project_id") or "")
        if project_id:
            authorized = self._authorized_project_ids(principal)
            if project_id not in authorized:
                raise PlaybookAuthorizationError(
                    f"playbook_project_not_authorized:{project_id}"
                )

        existing: VaultDocument | None = None
        merged_by_signature = False
        if requested_id:
            existing = self.vault.get(requested_id)
            if existing is not None:
                if str(existing.frontmatter.get("owner_user_id") or "") != principal.user_id:
                    raise PlaybookAuthorizationError("playbook_owner_required")
                # Never let upsert silently downgrade a human-confirmed playbook back to draft
                # (explicit lifecycle transitions go through apply_action archive/restore).
                if existing.frontmatter.get("status") == "confirmed" and fm.get("status") == "draft":
                    fm["status"] = "confirmed"
                fm["source_session_count"] = max(
                    int(existing.frontmatter.get("source_session_count", 1) or 1),
                    int(fm.get("source_session_count", 1) or 1),
                )
        elif str(fm.get("kind") or "") == "guardrail" and fm.get("error_signatures"):
            # S3 Gate 5: deduplicate same-owner guardrail with overlapping error_signatures in-place
            incoming_sigs = {s.casefold() for s in (fm.get("error_signatures") or []) if s}
            owner_guardrails = self.vault.list_docs(
                filter_fn=lambda m: (
                    str(m.get("owner_user_id") or "") == principal.user_id
                    and str(m.get("project_id") or "") == project_id
                    and str(m.get("kind") or "") == "guardrail"
                    and str(m.get("status") or "draft") != "archived"
                ),
                include_body=False,
            )
            for cand in owner_guardrails:
                cand_sigs = {
                    str(s).casefold()
                    for s in (cand.get("error_signatures") or [])
                    if str(s).strip()
                }
                if incoming_sigs & cand_sigs:
                    existing = self.vault.get(str(cand["id"]))
                    if existing is not None:
                        requested_id = existing.doc_id
                        merged_by_signature = True
                        if existing.frontmatter.get("status") == "confirmed":
                            fm["status"] = "confirmed"
                            if existing.frontmatter.get("title"):
                                fm["title"] = str(existing.frontmatter["title"])
                        fm["error_signatures"] = clean_error_signatures(
                            [
                                *(existing.frontmatter.get("error_signatures") or []),
                                *(fm.get("error_signatures") or []),
                            ]
                        )
                        fm["confirmed_fixes"] = (
                            int(existing.frontmatter.get("confirmed_fixes", 0) or 0) + 1
                        )
                        fm["source_session_count"] = (
                            int(existing.frontmatter.get("source_session_count", 1) or 1) + 1
                        )
                        break

        # S3 Gate 5: hard active guardrail cap per project (auto-archive 90d cold drafts first)
        if existing is None and str(fm.get("kind") or "") == "guardrail" and project_id:
            active_guardrails = self.vault.list_docs(
                filter_fn=lambda m: (
                    str(m.get("project_id") or "") == project_id
                    and str(m.get("kind") or "") == "guardrail"
                    and str(m.get("status") or "draft") != "archived"
                ),
                include_body=False,
            )
            if len(active_guardrails) >= self.max_active_guardrails_per_project:
                self.archive_cold_guardrails(
                    project_id,
                    feedback_store=feedback_store,
                    team_id=principal.team_id,
                )
                active_after = self.vault.list_docs(
                    filter_fn=lambda m: (
                        str(m.get("project_id") or "") == project_id
                        and str(m.get("kind") or "") == "guardrail"
                        and str(m.get("status") or "draft") != "archived"
                    ),
                    include_body=False,
                )
                if len(active_after) >= self.max_active_guardrails_per_project:
                    return {
                        "status": "quota_exceeded",
                        "reason": "project_guardrail_cap_reached",
                        "project_id": project_id,
                        "cap": self.max_active_guardrails_per_project,
                    }

        playbook_id = requested_id or make_playbook_id(
            principal.user_id,
            project_id,
            str(fm["title"]),
        )
        fm["id"] = playbook_id
        rel_path = self._rel_path_for(
            playbook_id=playbook_id,
            owner_user_id=principal.user_id,
            project_id=project_id,
            visibility=str(fm["visibility"]),
            title=str(fm["title"]),
        )
        expected_revision = payload.get("expected_revision")
        doc = self.vault.put(
            doc_id=playbook_id,
            rel_path=rel_path,
            frontmatter=fm,
            body=body,
            expected_revision=(
                int(expected_revision) if expected_revision is not None else None
            ),
        )
        return {
            "status": "ok",
            "action": "merged" if merged_by_signature else ("updated" if existing is not None else "created"),
            "playbook_id": playbook_id,
            "playbook": doc.as_dict(include_body=True),
        }

    def list_playbooks(
        self,
        principal: AuthenticatedPrincipal,
        *,
        project_id: str = "",
        owner_user_id: str = "",
        kind: str = "",
        status: str = "",
        query: str = "",
        mine_only: bool = False,
        offset: int = 0,
        limit: int = 0,
        summary_only: bool = False,
        include_archived: bool = False,
        include_body: bool = False,
        feedback_store: CentralFeedbackStore | None = None,
    ) -> dict[str, Any]:
        authorized_projects = self._authorized_project_ids(principal)
        target_project = str(project_id or "").strip()
        target_owner = principal.user_id if mine_only else str(owner_user_id or "").strip()
        target_kind = str(kind or "").strip().casefold()
        target_status = str(status or "").strip().casefold()
        clean_query = str(query or "").strip().casefold()
        safe_offset = max(0, int(offset or 0))
        safe_limit = max(0, min(int(limit or 0), 200))

        def _base_predicate(meta: dict[str, Any]) -> bool:
            if not self._can_read_meta(
                principal,
                meta,
                authorized_projects,
                include_archived=include_archived,
            ):
                return False
            if target_owner and str(meta.get("owner_user_id") or "") != target_owner:
                return False
            if target_project:
                doc_proj = str(meta.get("project_id") or "")
                doc_vis = str(meta.get("visibility") or "project")
                if doc_proj != target_project and doc_vis != "team":
                    return False
            if target_status and str(meta.get("status") or "").casefold() != target_status:
                return False
            return True

        def _matches_query(item: dict[str, Any]) -> bool:
            if not clean_query:
                return True
            haystack = " ".join(
                [
                    str(item.get("title") or ""),
                    str(item.get("summary") or ""),
                    str(item.get("owner_name") or ""),
                    str(item.get("owner_user_id") or ""),
                    str(item.get("owner_role") or ""),
                    " ".join(str(v) for v in (item.get("tools_used") or []) if v),
                    " ".join(str(v) for v in (item.get("skills_used") or []) if v),
                    " ".join(str(v) for v in (item.get("triggers") or []) if v),
                    " ".join(str(v) for v in (item.get("error_signatures") or []) if v),
                    " ".join(str(v) for v in (item.get("touched_patterns") or []) if v),
                    str(item.get("body") or "")[:2000] if include_body else "",
                ]
            ).casefold()
            tokens = [tok for tok in clean_query.split() if tok]
            return all(tok in haystack for tok in tokens)

        base_items = self.vault.list_docs(
            filter_fn=_base_predicate,
            include_body=bool(include_body and not summary_only),
            project_id=target_project,
            include_team_visibility=bool(target_project),
            owner_user_id=target_owner,
            status=target_status,
            exclude_archived=not include_archived,
        )

        kind_counts: dict[str, int] = {}
        confirmed_count = 0
        for item in base_items:
            k = str(item.get("kind") or "workflow")
            kind_counts[k] = kind_counts.get(k, 0) + 1
            if str(item.get("status") or "").casefold() == "confirmed":
                confirmed_count += 1

        filtered = [
            item
            for item in base_items
            if (not target_kind or str(item.get("kind") or "").casefold() == target_kind)
            and _matches_query(item)
        ]
        total = len(filtered)
        if summary_only:
            page = filtered[:safe_limit] if safe_limit > 0 else []
            has_more = total > len(page)
        elif safe_limit > 0:
            page = filtered[safe_offset : safe_offset + safe_limit]
            has_more = (safe_offset + len(page)) < total
        else:
            page = filtered[safe_offset:] if safe_offset else filtered
            has_more = False

        if feedback_store is not None and page:
            fb_map = feedback_store.get_signals(
                principal.team_id,
                [str(i["id"]) for i in page],
                viewer_user_id=principal.user_id,
            )
            for item in page:
                stats = fb_map.get(str(item["id"]), {})
                item["feedback"] = stats
                helpful = int(stats.get("helpful", 0) or 0)
                negative = int(stats.get("outdated", 0) or 0) + int(
                    stats.get("inaccurate", 0) or 0
                )
                item["needs_review"] = negative >= 2 and negative > helpful
        stale_map = self._stale_anchors_map([str(i["id"]) for i in page]) if page else {}
        for item in page:
            item["is_owner"] = str(item.get("owner_user_id") or "") == principal.user_id
            item["stale_anchors"] = stale_map.get(str(item["id"]), [])
            item.setdefault("needs_review", False)
        return {
            "status": "ok",
            "count": len(page),
            "total": total,
            "total_all": len(base_items),
            "confirmed_count": confirmed_count,
            "kind_counts": kind_counts,
            "offset": safe_offset,
            "limit": safe_limit,
            "has_more": has_more,
            "playbooks": page,
        }

    def search(
        self,
        principal: AuthenticatedPrincipal,
        *,
        query: str = "",
        project_id: str = "",
        owner_user_id: str = "",
        kind: str = "",
        include_draft: bool = True,
        limit: int = 6,
        include_body: bool = False,
        feedback_store: CentralFeedbackStore | None = None,
    ) -> dict[str, Any]:
        """Cross-member scenario search (owner_user_id is optional!)."""

        authorized_projects = self._authorized_project_ids(principal)
        target_project = str(project_id or "").strip()
        target_owner = str(owner_user_id or "").strip()
        target_kind = str(kind or "").strip().casefold()

        def _predicate(meta: dict[str, Any]) -> bool:
            if not self._can_read_meta(
                principal,
                meta,
                authorized_projects,
                include_archived=False,
                include_draft=include_draft,
            ):
                return False
            if target_owner and str(meta.get("owner_user_id") or "") != target_owner:
                return False
            if target_project:
                doc_proj = str(meta.get("project_id") or "")
                doc_vis = str(meta.get("visibility") or "project")
                if doc_proj != target_project and doc_vis != "team":
                    return False
            if target_kind and str(meta.get("kind") or "") != target_kind:
                return False
            return True

        fb_cache: dict[str, dict[str, Any]] = {}
        stale_cache: dict[str, list[str]] = {}
        all_visible = self.vault.list_docs(filter_fn=_predicate, include_body=False)
        visible_ids = [str(i["id"]) for i in all_visible]
        if visible_ids:
            stale_cache = self._stale_anchors_map(visible_ids)
            if feedback_store is not None:
                fb_cache = feedback_store.get_signals(
                    principal.team_id,
                    visible_ids,
                    viewer_user_id=principal.user_id,
                )

        norm_query_cf = normalize_error_signature(query).casefold()
        raw_query_cf = str(query or "").casefold()

        def _boost(meta: dict[str, Any]) -> float:
            score = 0.0
            pb_id = str(meta.get("id") or "")
            if str(meta.get("status") or "") == "confirmed":
                score += 0.12
            if str(meta.get("kind") or "") == "workflow":
                score += 0.04
            if meta.get("tools_used") or meta.get("skills_used"):
                score += 0.05
            # S3 exact error_signature boost for pitfall recall
            err_sigs = [str(s) for s in (meta.get("error_signatures") or []) if str(s).strip()]
            if err_sigs and raw_query_cf:
                for sig in err_sigs:
                    sig_cf = sig.casefold()
                    if (norm_query_cf and sig_cf in norm_query_cf) or sig_cf in raw_query_cf:
                        score += 0.55
                        break
                    sig_parts = [p.strip() for p in sig_cf.split("|") if len(p.strip()) >= 4]
                    if len(sig_parts) >= 2 and sum(1 for p in sig_parts if p in raw_query_cf) >= 2:
                        score += 0.40
                        break
            # S4 gentle demotion when >=2 peers (or maintainer) confirmed stale anchors
            if stale_cache.get(pb_id):
                score -= 0.18
            fb = fb_cache.get(pb_id, {})
            helpful = int(fb.get("helpful", 0) or 0)
            negative = int(fb.get("outdated", 0) or 0) + int(fb.get("inaccurate", 0) or 0)
            score += min(0.25, helpful * 0.05)
            if negative >= 3 and negative > helpful * 2:
                score -= 0.60
            elif negative > 0:
                score -= min(0.30, negative * 0.08)
            return score

        hits = self.vault.search(
            query,
            filter_fn=_predicate,
            limit=limit,
            boost_fn=_boost,
            include_body=include_body,
        )
        filtered_hits: list[dict[str, Any]] = []
        for hit in hits:
            fb = fb_cache.get(str(hit["id"]), {})
            helpful = int(fb.get("helpful", 0) or 0)
            negative = int(fb.get("outdated", 0) or 0) + int(fb.get("inaccurate", 0) or 0)
            # Heavily downvoted fluff drops out of default non-owner AI recall
            if (
                str(hit.get("owner_user_id") or "") != principal.user_id
                and negative >= 3
                and negative > helpful * 2
            ):
                continue
            hit["playbook_id"] = str(hit["id"])
            hit["lifecycle_stage"] = infer_playbook_lifecycle_stage(
                title=str(hit.get("title") or ""),
                summary=str(hit.get("summary") or ""),
                triggers=list(hit.get("triggers") or []),
                body=str(hit.get("body") or ""),
                explicit=hit.get("lifecycle_stage", ""),
            )
            hit["feedback"] = fb
            hit["stale_anchors"] = stale_cache.get(str(hit["id"]), [])
            hit["is_owner"] = str(hit.get("owner_user_id") or "") == principal.user_id
            filtered_hits.append(hit)

        return {
            "status": "ok",
            "search_scope": "owner" if target_owner else "authorized_team",
            "owner_user_id": target_owner,
            "project_id": target_project,
            "count": len(filtered_hits),
            "results": filtered_hits,
        }

    def read(
        self,
        principal: AuthenticatedPrincipal,
        playbook_id: str,
    ) -> dict[str, Any]:
        clean_id = validate_doc_id(playbook_id, field_name="playbook_id")
        doc = self.vault.get(clean_id)
        if doc is None:
            raise VaultNotFoundError(f"playbook_not_found:{clean_id}")
        authorized_projects = self._authorized_project_ids(principal)
        if not self._can_read_meta(
            principal,
            doc.frontmatter,
            authorized_projects,
            include_archived=True,
        ):
            raise PlaybookAuthorizationError("playbook_read_forbidden")
        data = doc.as_dict(include_body=True)
        data["lifecycle_stage"] = infer_playbook_lifecycle_stage(
            title=str(data.get("title") or ""),
            summary=str(data.get("summary") or ""),
            triggers=list(data.get("triggers") or []),
            body=str(data.get("body") or ""),
            explicit=data.get("lifecycle_stage", ""),
        )
        data["is_owner"] = str(doc.frontmatter.get("owner_user_id") or "") == principal.user_id
        data["stale_anchors"] = self._stale_anchors_map([clean_id]).get(clean_id, [])
        return {
            "status": "ok",
            "playbook": data,
        }

    def apply_action(
        self,
        principal: AuthenticatedPrincipal,
        playbook_id: str,
        action: str,
        *,
        updates: Mapping[str, Any] | None = None,
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        clean_id = validate_doc_id(playbook_id, field_name="playbook_id")
        doc = self.vault.get(clean_id)
        if doc is None:
            raise VaultNotFoundError(f"playbook_not_found:{clean_id}")
        if str(doc.frontmatter.get("owner_user_id") or "") != principal.user_id:
            raise PlaybookAuthorizationError("playbook_owner_required")

        op = str(action or "").strip().casefold()
        if op == "delete":
            deleted = self.vault.delete(clean_id)
            self._clear_anchor_reports(clean_id)
            return {
                "status": "ok",
                "action": "deleted",
                "playbook_id": clean_id,
                "deleted": deleted,
            }

        fm = dict(doc.frontmatter)
        body = doc.body
        patch = dict(updates or {})

        if op == "confirm":
            fm["status"] = "confirmed"
        elif op in {"archive", "revoke"}:
            fm["status"] = "archived"
        elif op == "restore":
            fm["status"] = "draft"
        elif op == "set_visibility":
            vis = str(patch.get("visibility") or "").strip().casefold()
            if vis not in PLAYBOOK_VISIBILITIES:
                raise ValueError("playbook_visibility_invalid")
            fm["visibility"] = vis
        elif op == "edit":
            merged_input = {
                **fm,
                "body": body,
                **{
                    k: v
                    for k, v in patch.items()
                    if k not in {"id", "playbook_id", "owner_user_id", "revision", "created_at"}
                },
                "id": clean_id,
            }
            normalized = normalize_playbook_payload(
                merged_input,
                owner_user_id=principal.user_id,
                owner_name=str(fm.get("owner_name") or ""),
                owner_role=str(fm.get("owner_role") or ""),
            )
            fm = normalized["frontmatter"]
            body = normalized["body"]
        elif op == "append":
            addition = str(
                patch.get("body")
                if patch.get("body") is not None
                else patch.get("text")
                or ""
            ).strip()
            if not addition:
                raise ValueError("playbook_append_content_required")
            next_body = f"{body.rstrip()}\n\n{addition}" if body.strip() else addition
            merged_input: dict[str, Any] = {
                **fm,
                "body": next_body,
                "id": clean_id,
            }
            if patch.get("title"):
                merged_input["title"] = str(patch["title"]).strip()
            if patch.get("summary"):
                merged_input["summary"] = str(patch["summary"]).strip()
            if patch.get("visibility") in PLAYBOOK_VISIBILITIES:
                merged_input["visibility"] = patch["visibility"]
            for list_key in ("triggers", "tools_used", "skills_used", "touched_patterns", "error_signatures"):
                if isinstance(patch.get(list_key), list):
                    existing_vals = [str(v).strip() for v in (fm.get(list_key) or []) if str(v).strip()]
                    extra_vals = [str(v).strip() for v in patch[list_key] if str(v).strip()]
                    merged_input[list_key] = list(dict.fromkeys([*existing_vals, *extra_vals]))
            normalized = normalize_playbook_payload(
                merged_input,
                owner_user_id=principal.user_id,
                owner_name=str(fm.get("owner_name") or ""),
                owner_role=str(fm.get("owner_role") or ""),
            )
            fm = normalized["frontmatter"]
            body = normalized["body"]
        else:
            raise ValueError(f"playbook_action_invalid:{op}")

        previous_revision = int(doc.revision)
        rel_path = self._rel_path_for(
            playbook_id=clean_id,
            owner_user_id=principal.user_id,
            project_id=str(fm.get("project_id") or ""),
            visibility=str(fm.get("visibility") or "project"),
            title=str(fm.get("title") or clean_id),
        )
        updated_doc = self.vault.put(
            doc_id=clean_id,
            rel_path=rel_path,
            frontmatter=fm,
            body=body,
            expected_revision=expected_revision,
        )
        if op in {"edit", "append"}:
            self._clear_anchor_reports(clean_id)
        return {
            "status": "ok",
            "action": op,
            "previous_revision": previous_revision,
            "playbook": updated_doc.as_dict(include_body=True),
        }

    def stats(self) -> dict[str, Any]:
        return self.vault.stats()

    def reindex(self) -> dict[str, Any]:
        return self.vault.reindex()

    def reset(self, *, project_id: str | None = None) -> dict[str, Any]:
        if project_id is None and self.anchor_health_db_path.is_file():
            try:
                self.anchor_health_db_path.unlink()
            except OSError:
                pass
        res = self.vault.reset(project_id=project_id)
        self._ensure_anchor_health_db()
        return res

    def migrate_user(self, old_user_id: str, new_user_id: str) -> dict[str, int]:
        old_id = str(old_user_id or "").strip()
        new_id = str(new_user_id or "").strip()
        if not old_id or not new_id or old_id == new_id:
            return {"playbooks": 0, "anchor_reports": 0}
        migrated_docs = self.vault.migrate_user(old_id, new_id)
        migrated_reports = 0
        if self.anchor_health_db_path.is_file():
            with runtime_sqlite_transaction(self.anchor_health_db_path) as db:
                rows = db.execute(
                    "SELECT playbook_id, anchor_path, is_maintainer, missing, ref_name, updated_at_epoch "
                    "FROM playbook_anchor_reports WHERE reporter_user_id=?",
                    (old_id,),
                ).fetchall()
                for row in rows:
                    db.execute(
                        "INSERT OR REPLACE INTO playbook_anchor_reports("
                        "playbook_id, anchor_path, reporter_user_id, is_maintainer, missing, ref_name, updated_at_epoch"
                        ") VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (
                            row["playbook_id"],
                            row["anchor_path"],
                            new_id,
                            row["is_maintainer"],
                            row["missing"],
                            row["ref_name"],
                            row["updated_at_epoch"],
                        ),
                    )
                    migrated_reports += 1
                if rows:
                    db.execute(
                        "DELETE FROM playbook_anchor_reports WHERE reporter_user_id=?",
                        (old_id,),
                    )
        return {"playbooks": migrated_docs, "anchor_reports": migrated_reports}


__all__ = [
    "CentralPlaybooksService",
    "PlaybookAuthorizationError",
    "VaultConflictError",
    "VaultNotFoundError",
]
