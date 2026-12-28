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

from pathlib import Path
from typing import Any, Callable, Mapping

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
)
from ..contracts.paths import ContextPaths
from ..contracts.playbooks import (
    PLAYBOOK_KINDS,
    PLAYBOOK_STATUSES,
    PLAYBOOK_VISIBILITIES,
    make_playbook_id,
    normalize_playbook_payload,
    safe_doc_slug,
    safe_path_segment,
    validate_doc_id,
)
from .feedback_store import CentralFeedbackStore
from .markdown_vault import (
    MarkdownVault,
    VaultConflictError,
    VaultDocument,
    VaultNotFoundError,
)
from .user_route_permissions import UserDistillationRoutePermissionStore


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
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.scope_directory = scope_directory
        self.route_permissions = route_permissions or UserDistillationRoutePermissionStore(
            self.paths
        )
        self.member_profile_getter = member_profile_getter
        self.vault = MarkdownVault(
            self.paths.team_root / "playbooks",
            vault_name="playbooks",
        )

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
            "action": "updated" if existing is not None else "created",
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
        include_archived: bool = False,
        include_body: bool = False,
        feedback_store: CentralFeedbackStore | None = None,
    ) -> dict[str, Any]:
        authorized_projects = self._authorized_project_ids(principal)
        target_project = str(project_id or "").strip()
        target_owner = str(owner_user_id or "").strip()
        target_kind = str(kind or "").strip().casefold()
        target_status = str(status or "").strip().casefold()

        def _predicate(meta: dict[str, Any]) -> bool:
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
            if target_kind and str(meta.get("kind") or "") != target_kind:
                return False
            if target_status and str(meta.get("status") or "") != target_status:
                return False
            return True

        items = self.vault.list_docs(filter_fn=_predicate, include_body=include_body)
        if feedback_store is not None and items:
            fb_map = feedback_store.get_signals(
                principal.team_id,
                [str(i["id"]) for i in items],
                viewer_user_id=principal.user_id,
            )
            for item in items:
                stats = fb_map.get(str(item["id"]), {})
                item["feedback"] = stats
                helpful = int(stats.get("helpful", 0) or 0)
                negative = int(stats.get("outdated", 0) or 0) + int(
                    stats.get("inaccurate", 0) or 0
                )
                item["needs_review"] = negative >= 2 and negative > helpful
        for item in items:
            item["is_owner"] = str(item.get("owner_user_id") or "") == principal.user_id
        return {
            "status": "ok",
            "count": len(items),
            "playbooks": items,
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
        if feedback_store is not None:
            all_visible = self.vault.list_docs(filter_fn=_predicate, include_body=False)
            if all_visible:
                fb_cache = feedback_store.get_signals(
                    principal.team_id,
                    [str(i["id"]) for i in all_visible],
                    viewer_user_id=principal.user_id,
                )

        def _boost(meta: dict[str, Any]) -> float:
            score = 0.0
            if str(meta.get("status") or "") == "confirmed":
                score += 0.12
            if str(meta.get("kind") or "") == "workflow":
                score += 0.04
            if meta.get("tools_used") or meta.get("skills_used"):
                score += 0.05
            fb = fb_cache.get(str(meta.get("id") or ""), {})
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
            hit["feedback"] = fb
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
        data["is_owner"] = str(doc.frontmatter.get("owner_user_id") or "") == principal.user_id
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
        else:
            raise ValueError(f"playbook_action_invalid:{op}")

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
        return {
            "status": "ok",
            "action": op,
            "playbook": updated_doc.as_dict(include_body=True),
        }

    def stats(self) -> dict[str, Any]:
        return self.vault.stats()

    def reindex(self) -> dict[str, Any]:
        return self.vault.reindex()

    def reset(self, *, project_id: str | None = None) -> dict[str, Any]:
        return self.vault.reset(project_id=project_id)


__all__ = [
    "CentralPlaybooksService",
    "PlaybookAuthorizationError",
    "VaultConflictError",
    "VaultNotFoundError",
]
