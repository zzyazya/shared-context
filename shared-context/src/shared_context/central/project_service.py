from __future__ import annotations

from dataclasses import replace
from typing import Any, Callable, Iterable

from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernedScopeProjector,
)
from ..contracts.identity import validate_user_id
from ..contracts.models import (
    ContextEvent,
    Identity,
    LocalPolicies,
    ProjectMaintainer,
    ProjectRecord,
    ResourceManifest,
)
from ..contracts.policy import PolicyError, PolicyGate
from ..contracts.utils import now_iso, to_plain
from .registry import (
    CentralRegistry,
    merge_project_governance_state,
    merge_unique,
    project_path,
    project_for_repo_from_projects,
)


class CentralProjectScopeService:
    """The only central mutation boundary for Project + GovernedScope.

    Every successful mutation writes both the Project and its exact governed
    scope under one central lock. Projection failures roll the Project back;
    a process crash can only leave an unprojected Project, which grants no
    access and is repaired by ``rebuild``.
    """

    def __init__(
        self,
        registry: CentralRegistry,
        scope_directory: GovernedScopeDirectory,
        *,
        team_admin_user_ids: Callable[[], list[str]] | None = None,
        effective_admin_user_ids: Callable[[], list[str]] | None = None,
    ) -> None:
        self.registry = registry
        self.scope_directory = scope_directory
        self.scope_projector = GovernedScopeProjector(scope_directory)
        self._team_admin_user_ids = team_admin_user_ids or (lambda: [])
        self._effective_admin_user_ids = effective_admin_user_ids or self._team_admin_user_ids
        self.registry.bind_project_service(self)

    def is_admin_user(self, user_id: str, roles: Iterable[str] = ()) -> bool:
        if "admin" in set(roles):
            return True
        clean = str(user_id or "").strip()
        if not clean:
            return False
        return clean in set(self._effective_admin_user_ids())

    def can_manage_project(
        self,
        project: ProjectRecord,
        user_id: str,
        roles: Iterable[str] = (),
    ) -> bool:
        if self.is_admin_user(user_id, roles=roles):
            return True
        return str(user_id or "").strip() in self._project_owners(project)

    def rebuild(self) -> list[Any]:
        return self.scope_projector.rebuild_projects(self.registry.list_projects())

    def upsert_explicit(
        self,
        project: ProjectRecord,
        actor: Identity,
    ) -> dict[str, Any]:
        existing = self.registry.find_project(project.project_id)
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_view",
                    "team_broker",
                    payload={
                        "confirmed_by_user": True,
                        "maintainer_user_ids": [
                            item.user_id for item in project.maintainers
                        ],
                    },
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "project_id": project.project_id,
                "reason": str(exc),
            }

        candidate = replace(project)
        if existing is not None:
            candidate.created_at = existing.created_at
            candidate.created_by = existing.created_by
            candidate.status = existing.status
            candidate.aliases = merge_unique(existing.aliases, candidate.aliases)
            candidate.workspace_ids = merge_unique(
                existing.workspace_ids, candidate.workspace_ids
            )
            candidate.repo_fingerprints = merge_unique(
                existing.repo_fingerprints, candidate.repo_fingerprints
            )
            candidate.official_resource_ids = merge_unique(
                existing.official_resource_ids, candidate.official_resource_ids
            )
            # Membership and maintainer changes have dedicated, separately
            # authorized operations. A view upsert cannot smuggle either.
            candidate.maintainers = list(existing.maintainers)
            candidate.member_user_ids = list(existing.member_user_ids)
            candidate.access_principals = list(existing.access_principals)
            candidate.governance_state = merge_project_governance_state(
                existing.governance_state, candidate.governance_state
            )
        else:
            candidate.created_by = actor.user_id
            candidate.maintainers = [
                ProjectMaintainer(
                    user_id=actor.user_id,
                    role="maintainer",
                    added_by=actor.user_id,
                )
            ]
            candidate.member_user_ids = [actor.user_id]
            candidate.access_principals = [f"team:{actor.team_id}"]
        self.registry.upsert_user(actor)
        saved, scope = self._commit(candidate)
        return {
            "status": "ok",
            "action": "updated" if existing is not None else "created",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def ensure_workspace_project(
        self,
        principal: AuthenticatedPrincipal,
        *,
        workspace_id: str,
        display_name: str,
        aliases: Iterable[str] = (),
        repo_fingerprints: Iterable[str] = (),
        target_project_id: str = "",
        access_mode: str = "",
        _already_locked: bool = False,
    ) -> dict[str, Any]:
        workspace_key = str(workspace_id).strip()
        if not workspace_key:
            return {"status": "invalid_request", "reason": "workspace_id_required"}
        fingerprints = self._strings(repo_fingerprints)
        explicit_target_id = str(target_project_id or "").strip()
        matched_by_repo_only = False
        existing: ProjectRecord | None = None

        if explicit_target_id:
            existing = self.registry.find_project(explicit_target_id)
            if existing is None or existing.status != "active":
                return {
                    "status": "not_found",
                    "project_id": explicit_target_id,
                    "reason": "target_project_not_found",
                }
            if not (
                self.is_admin_user(principal.user_id, roles=principal.roles)
                or self._can_access_project(existing, principal)
                or principal.user_id in self._project_owners(existing)
            ):
                return {
                    "status": "forbidden",
                    "project_id": explicit_target_id,
                    "reason": "workspace_project_access_required",
                }
            candidate = replace(existing)
            candidate.workspace_ids = merge_unique(existing.workspace_ids, [workspace_key])
            candidate.repo_fingerprints = merge_unique(existing.repo_fingerprints, fingerprints)
            candidate.member_user_ids = sorted(
                set(existing.member_user_ids) | {principal.user_id} - {""}
            )
            saved, scope = self._commit(candidate, already_locked=_already_locked)
            return {
                "status": "ok",
                "action": "workspace_project_bound",
                "project": to_plain(saved),
                "governed_scope": to_plain(scope),
            }

        existing = self.registry.find_project_for_workspace(
            workspace_key,
            active_only=True,
        )
        if existing is None:
            all_projects = self.registry.list_projects()
            for fingerprint in fingerprints:
                existing = project_for_repo_from_projects(
                    fingerprint,
                    all_projects,
                    active_only=True,
                )
                if existing is not None:
                    matched_by_repo_only = True
                    break

        if existing is not None:
            if not (
                self.is_admin_user(principal.user_id, roles=principal.roles)
                or self._can_access_project(existing, principal)
                or principal.user_id in self._project_owners(existing)
            ):
                return {
                    "status": "forbidden",
                    "reason": "workspace_project_access_required",
                }
            if not self._can_refresh_workspace_metadata(
                existing,
                principal.user_id,
            ):
                if matched_by_repo_only and workspace_key not in set(existing.workspace_ids):
                    # Same Git repository cloned under a different local folder name:
                    # attach the local workspace_id to the matched project without touching
                    # its display_name, aliases, or repo_fingerprints.
                    candidate = replace(existing)
                    candidate.workspace_ids = merge_unique(
                        existing.workspace_ids, [workspace_key]
                    )
                    candidate.member_user_ids = sorted(
                        set(existing.member_user_ids) | {principal.user_id} - {""}
                    )
                    saved, scope = self._commit(
                        candidate,
                        already_locked=_already_locked,
                    )
                    return {
                        "status": "ok",
                        "action": "workspace_project_matched_by_repo",
                        "project": to_plain(saved),
                        "governed_scope": to_plain(scope),
                    }
                saved, scope = self._commit(
                    existing,
                    already_locked=_already_locked,
                )
                return {
                    "status": "ok",
                    "action": "existing_project_preserved",
                    "project": to_plain(saved),
                    "governed_scope": to_plain(scope),
                }
            candidate = replace(existing)
            candidate.display_name = existing.display_name or display_name or workspace_key
            candidate.aliases = merge_unique(
                existing.aliases, self._strings(aliases)
            )
            candidate.workspace_ids = merge_unique(
                existing.workspace_ids, [workspace_key]
            )
            candidate.repo_fingerprints = merge_unique(
                existing.repo_fingerprints, fingerprints
            )
            saved, scope = self._commit(
                candidate,
                already_locked=_already_locked,
            )
            return {
                "status": "ok",
                "action": "workspace_project_refreshed",
                "project": to_plain(saved),
                "governed_scope": to_plain(scope),
            }

        requested_access_mode = str(access_mode or "").strip().casefold()
        if requested_access_mode in {"owner_only", "restricted"}:
            initial_principals = [f"user:{principal.user_id}"]
        else:
            initial_principals = [f"team:{principal.team_id}"]

        candidate = ProjectRecord(
            project_id=workspace_key,
            display_name=display_name or workspace_key,
            aliases=self._strings(aliases),
            workspace_ids=[workspace_key],
            repo_fingerprints=fingerprints,
            governance_state="private",
            access_principals=initial_principals,
            maintainers=[
                ProjectMaintainer(
                    user_id=principal.user_id,
                    role="maintainer",
                    added_by=principal.user_id,
                )
            ],
            member_user_ids=[principal.user_id],
            created_by=principal.user_id,
        )
        saved, scope = self._commit(
            candidate,
            already_locked=_already_locked,
        )
        return {
            "status": "ok",
            "action": "workspace_project_created",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def ensure_for_resource(
        self,
        resource: ResourceManifest,
        *,
        _already_locked: bool = False,
    ) -> ProjectRecord | None:
        project_id = str(resource.workspace_id).strip()
        fingerprint = str(resource.source.repo_fingerprint).strip()
        if not project_id and not fingerprint:
            return None
        if not project_id:
            from ..contracts.utils import stable_id

            project_id = stable_id("project", fingerprint)
        principal = AuthenticatedPrincipal(
            user_id=resource.owner_user_id,
            endpoint_id=resource.source.owner_endpoint_id or "central-steward",
            team_id=str(resource.source.metadata.get("team_id") or "default-team"),
        )
        result = self.ensure_workspace_project(
            principal,
            workspace_id=project_id,
            display_name=(
                str(resource.source.metadata.get("display_name", "")).strip()
                or str(
                    resource.source.metadata.get("workspace_display_name", "")
                ).strip()
                or project_id
            ),
            repo_fingerprints=[fingerprint] if fingerprint else [],
            _already_locked=_already_locked,
        )
        if result.get("status") != "ok":
            return None
        return self.registry.find_project(str(result["project"]["project_id"]))

    def set_maintainers(
        self,
        project_id: str,
        maintainer_user_ids: list[str],
        actor: Identity,
        *,
        display_name: str = "",
        create_if_missing: bool = False,
    ) -> dict[str, Any]:
        if not project_id:
            return {"status": "forbidden", "reason": "project_id_required"}
        try:
            normalized_ids = sorted(
                {validate_user_id(item) for item in maintainer_user_ids}
            )
        except ValueError as exc:
            return {
                "status": "forbidden",
                "project_id": project_id,
                "reason": str(exc),
            }
        if not normalized_ids:
            return {
                "status": "forbidden",
                "project_id": project_id,
                "reason": "maintainer_required",
            }
        existing = self.registry.find_project(project_id)
        admin_ids = list(self._team_admin_user_ids())
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_maintainers",
                    "team_broker",
                    payload={
                        "team_admin_user_ids": admin_ids,
                        "maintainer_user_ids": normalized_ids,
                        "allow_bootstrap_without_admins": (
                            existing is None
                            and create_if_missing
                            and not admin_ids
                        ),
                    },
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "project_id": project_id,
                "reason": str(exc),
            }
        if existing is None:
            if not create_if_missing:
                return {
                    "status": "not_found",
                    "project_id": project_id,
                    "reason": "project_not_found",
                }
            candidate = ProjectRecord(
                project_id=project_id,
                display_name=display_name or project_id,
                access_principals=[f"team:{actor.team_id}"],
                created_by=actor.user_id,
            )
        else:
            candidate = replace(existing)
        candidate.display_name = display_name or candidate.display_name or project_id
        candidate.governance_state = "public"
        candidate.maintainers = [
            ProjectMaintainer(
                user_id=user_id,
                role="maintainer",
                added_by=actor.user_id,
            )
            for user_id in normalized_ids
        ]
        if not any(
            principal.startswith("team:")
            for principal in candidate.access_principals
        ):
            candidate.access_principals = sorted(
                set(candidate.access_principals)
                | {f"user:{user_id}" for user_id in normalized_ids}
            )
        candidate.member_user_ids = sorted(
            set(candidate.member_user_ids)
            | set(normalized_ids)
            | {candidate.created_by}
            - {""}
        )
        saved, scope = self._commit(candidate)
        return {
            "status": "ok",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def set_members(
        self,
        project_id: str,
        member_user_ids: list[str],
        actor: Identity,
    ) -> dict[str, Any]:
        if not project_id:
            return {"status": "forbidden", "reason": "project_id_required"}
        try:
            normalized_ids = sorted(
                {validate_user_id(item) for item in member_user_ids}
            )
        except ValueError as exc:
            return {
                "status": "forbidden",
                "project_id": project_id,
                "reason": str(exc),
            }
        existing = self.registry.find_project(project_id)
        if existing is None:
            return {
                "status": "not_found",
                "project_id": project_id,
                "reason": "project_not_found",
            }
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_members",
                    "team_broker",
                    payload={"team_admin_user_ids": list(self._team_admin_user_ids())},
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "project_id": project_id,
                "reason": str(exc),
            }
        candidate = replace(existing)
        candidate.member_user_ids = sorted(
            set(normalized_ids) | self._project_owners(candidate)
        )
        saved, scope = self._commit(candidate)
        return {
            "status": "ok",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def set_access(
        self,
        project_id: str,
        *,
        access_mode: str,
        allowed_user_ids: list[str],
        actor: Identity,
    ) -> dict[str, Any]:
        existing = self.registry.find_project(project_id)
        if existing is None:
            return {
                "status": "not_found",
                "project_id": project_id,
                "reason": "project_not_found",
            }
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_project_access",
                    "team_broker",
                    payload={
                        "team_admin_user_ids": list(
                            self._team_admin_user_ids()
                        )
                    },
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "project_id": project_id,
                "reason": str(exc),
            }
        mode = str(access_mode).strip().casefold()
        if mode == "team":
            principals = [f"team:{actor.team_id}"]
        elif mode == "restricted":
            try:
                users = sorted(
                    {validate_user_id(item) for item in allowed_user_ids}
                    | self._project_owners(existing)
                )
            except ValueError as exc:
                return {
                    "status": "forbidden",
                    "project_id": project_id,
                    "reason": str(exc),
                }
            principals = [f"user:{user_id}" for user_id in users]
        else:
            return {
                "status": "invalid_request",
                "project_id": project_id,
                "reason": "project_access_mode_invalid",
            }
        candidate = replace(existing)
        candidate.access_principals = principals
        saved, scope = self._commit(candidate)
        return {
            "status": "ok",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def add_official_resource(
        self,
        project_id: str,
        resource_id: str,
        actor: Identity,
    ) -> dict[str, Any]:
        if self.registry.find_resource(resource_id) is None:
            return {
                "status": "not_found",
                "resource_id": resource_id,
                "project_id": project_id,
            }
        existing = self.registry.find_project(project_id)
        try:
            PolicyGate(LocalPolicies()).require(
                ContextEvent(
                    actor.user_id,
                    "manage_official_resource",
                    "team_broker",
                    resource_id=resource_id,
                ),
                identity=actor,
                project=existing,
            )
        except PolicyError as exc:
            return {
                "status": "forbidden",
                "resource_id": resource_id,
                "project_id": project_id,
                "reason": str(exc),
            }
        assert existing is not None
        candidate = replace(existing)
        candidate.official_resource_ids = merge_unique(
            existing.official_resource_ids, [resource_id]
        )
        saved, scope = self._commit(candidate)
        return {
            "status": "ok",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def list_authorized(
        self,
        principal: AuthenticatedPrincipal,
    ) -> list[ProjectRecord]:
        page = self.scope_directory.collect_authorized_governed_scopes(
            principal,
            "read",
        )
        project_ids = {
            str(item.get("subject_id", ""))
            for item in page.get("items", [])
            if item.get("scope_type") == "project"
        }
        return [
            item
            for item in self.registry.list_projects()
            if item.project_id in project_ids
        ]

    def list_for_management(
        self,
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        is_admin = self.is_admin_user(principal.user_id, roles=principal.roles)
        admin_ids = sorted(set(self._effective_admin_user_ids()))
        authorized_ids = {
            item.project_id for item in self.list_authorized(principal)
        }
        rows: list[dict[str, Any]] = []
        projects = sorted(
            self.registry.list_projects(),
            key=lambda item: (
                item.status != "active",
                item.governance_state != "public",
                (item.display_name or item.project_id).casefold(),
                item.project_id.casefold(),
            ),
        )
        for project in projects:
            owners = self._project_owners(project)
            is_owner = principal.user_id in owners
            if not is_admin and not is_owner and (
                project.status != "active" or project.project_id not in authorized_ids
            ):
                continue
            access_mode, allowed_user_ids = self._classify_access_mode(project)
            rows.append(
                {
                    **to_plain(project),
                    "can_manage": bool(is_admin or is_owner),
                    "is_owner": is_owner,
                    "access_mode": access_mode,
                    "allowed_user_ids": allowed_user_ids,
                    "maintainer_user_ids": sorted(
                        {m.user_id for m in project.maintainers if m.user_id}
                    ),
                }
            )
        return {
            "status": "ok",
            "viewer": principal.user_id,
            "is_admin": is_admin,
            "admin_user_ids": admin_ids,
            "projects": rows,
        }

    def update_project(
        self,
        project_id: str,
        actor: Identity,
        *,
        roles: Iterable[str] = (),
        display_name: str | None = None,
        aliases: list[str] | None = None,
        governance_state: str | None = None,
        access_mode: str | None = None,
        allowed_user_ids: list[str] | None = None,
        maintainer_user_ids: list[str] | None = None,
        status: str | None = None,
    ) -> dict[str, Any]:
        clean_id = str(project_id or "").strip()
        if not clean_id:
            return {"status": "invalid_request", "reason": "project_id_required"}
        existing = self.registry.find_project(clean_id)
        if existing is None:
            return {
                "status": "not_found",
                "project_id": clean_id,
                "reason": "project_not_found",
            }
        if not self.can_manage_project(existing, actor.user_id, roles=roles):
            return {
                "status": "forbidden",
                "project_id": clean_id,
                "reason": "project_manage_permission_required",
            }

        candidate = replace(existing)
        if display_name is not None:
            clean_name = str(display_name).strip()
            if not clean_name or len(clean_name) > 120:
                return {
                    "status": "invalid_request",
                    "project_id": clean_id,
                    "reason": "project_display_name_invalid",
                }
            old_name = existing.display_name
            candidate.display_name = clean_name
            if aliases is None:
                cleaned_aliases = [a for a in candidate.aliases if a != old_name]
                candidate.aliases = merge_unique([clean_name], cleaned_aliases)

        if aliases is not None:
            candidate.aliases = self._strings(aliases)

        if governance_state is not None:
            gov = str(governance_state).strip().casefold()
            if gov not in {"public", "private"}:
                return {
                    "status": "invalid_request",
                    "project_id": clean_id,
                    "reason": "project_governance_state_invalid",
                }
            candidate.governance_state = gov

        if maintainer_user_ids is not None:
            try:
                normalized_maintainers = sorted(
                    {validate_user_id(item) for item in maintainer_user_ids}
                )
            except ValueError as exc:
                return {
                    "status": "invalid_request",
                    "project_id": clean_id,
                    "reason": str(exc),
                }
            if not normalized_maintainers:
                return {
                    "status": "invalid_request",
                    "project_id": clean_id,
                    "reason": "maintainer_required",
                }
            candidate.maintainers = [
                ProjectMaintainer(
                    user_id=uid,
                    role="maintainer",
                    added_by=actor.user_id,
                )
                for uid in normalized_maintainers
            ]
            candidate.member_user_ids = sorted(
                set(candidate.member_user_ids)
                | set(normalized_maintainers)
                | {candidate.created_by}
                - {""}
            )

        if access_mode is not None:
            mode = str(access_mode).strip().casefold()
            owners = self._project_owners(candidate)
            if mode == "team":
                candidate.access_principals = [f"team:{actor.team_id}"]
            elif mode == "owner_only":
                candidate.access_principals = [
                    f"user:{uid}" for uid in sorted(owners or {actor.user_id})
                ]
            elif mode == "restricted":
                try:
                    users = sorted(
                        {validate_user_id(item) for item in (allowed_user_ids or [])}
                        | owners
                    )
                except ValueError as exc:
                    return {
                        "status": "invalid_request",
                        "project_id": clean_id,
                        "reason": str(exc),
                    }
                candidate.access_principals = [f"user:{uid}" for uid in users]
            else:
                return {
                    "status": "invalid_request",
                    "project_id": clean_id,
                    "reason": "project_access_mode_invalid",
                }

        if status is not None:
            next_status = str(status).strip().casefold()
            if next_status not in {"active", "archived"}:
                return {
                    "status": "invalid_request",
                    "project_id": clean_id,
                    "reason": "project_status_invalid",
                }
            candidate.status = next_status

        self.registry.upsert_user(actor)
        saved, scope = self._commit(candidate)
        return {
            "status": "ok",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
        }

    def bind_workspace(
        self,
        principal: AuthenticatedPrincipal,
        *,
        project_id: str,
        workspace_id: str,
        repo_fingerprints: Iterable[str] = (),
        detach_from_project_id: str = "",
    ) -> dict[str, Any]:
        target_id = str(project_id or "").strip()
        ws_id = str(workspace_id or "").strip()
        if not target_id or not ws_id:
            return {
                "status": "invalid_request",
                "reason": "project_id_and_workspace_id_required",
            }
        target = self.registry.find_project(target_id)
        if target is None or target.status != "active":
            return {
                "status": "not_found",
                "project_id": target_id,
                "reason": "project_not_found",
            }
        is_admin = self.is_admin_user(principal.user_id, roles=principal.roles)
        if not (
            is_admin
            or principal.user_id in self._project_owners(target)
            or self._can_access_project(target, principal)
        ):
            return {
                "status": "forbidden",
                "project_id": target_id,
                "reason": "workspace_project_access_required",
            }
        fingerprints = self._strings(repo_fingerprints)
        with self.registry.store.lock():
            target = self.registry.find_project(target_id)
            assert target is not None
            candidate = replace(target)
            candidate.workspace_ids = merge_unique(target.workspace_ids, [ws_id])
            candidate.repo_fingerprints = merge_unique(
                target.repo_fingerprints, fingerprints
            )
            candidate.member_user_ids = sorted(
                set(target.member_user_ids) | {principal.user_id} - {""}
            )
            saved, scope = self._commit(candidate, already_locked=True)

            detached_from: list[str] = []
            detach_candidates: list[ProjectRecord] = []
            explicit_detach = str(detach_from_project_id or "").strip()
            if explicit_detach and explicit_detach != target_id:
                old = self.registry.find_project(explicit_detach)
                if old is not None:
                    detach_candidates.append(old)
            else:
                for other in self.registry.list_projects():
                    if other.project_id == target_id or other.status != "active":
                        continue
                    if ws_id in other.workspace_ids:
                        detach_candidates.append(other)
            for other in detach_candidates:
                if not self.can_manage_project(other, principal.user_id, roles=principal.roles):
                    continue
                updated_other = replace(other)
                updated_other.workspace_ids = [
                    item for item in other.workspace_ids if item != ws_id
                ]
                updated_other.repo_fingerprints = [
                    fp for fp in other.repo_fingerprints if fp not in set(fingerprints)
                ]
                if (
                    other.project_id == ws_id
                    and not updated_other.workspace_ids
                    and other.governance_state == "private"
                ):
                    updated_other.status = "archived"
                self._commit(updated_other, already_locked=True)
                detached_from.append(other.project_id)

        return {
            "status": "ok",
            "project": to_plain(saved),
            "governed_scope": to_plain(scope),
            "detached_from": detached_from,
        }

    def merge_projects(
        self,
        source_project_id: str,
        target_project_id: str,
        actor: Identity,
        *,
        roles: Iterable[str] = (),
        vault_migrator: Callable[[str, str], dict[str, int]] | None = None,
    ) -> dict[str, Any]:
        src_id = str(source_project_id or "").strip()
        dst_id = str(target_project_id or "").strip()
        if not src_id or not dst_id:
            return {
                "status": "invalid_request",
                "reason": "source_and_target_project_id_required",
            }
        if src_id == dst_id:
            return {
                "status": "invalid_request",
                "reason": "cannot_merge_same_project",
            }
        source = self.registry.find_project(src_id)
        target = self.registry.find_project(dst_id)
        if source is None:
            return {
                "status": "not_found",
                "project_id": src_id,
                "reason": "source_project_not_found",
            }
        if target is None or target.status != "active":
            return {
                "status": "not_found",
                "project_id": dst_id,
                "reason": "target_project_not_found",
            }
        is_admin = self.is_admin_user(actor.user_id, roles=roles)
        if not is_admin and not (
            actor.user_id in self._project_owners(source)
            and actor.user_id in self._project_owners(target)
        ):
            return {
                "status": "forbidden",
                "source_project_id": src_id,
                "target_project_id": dst_id,
                "reason": "project_merge_permission_required",
            }

        with self.registry.store.lock():
            source = self.registry.find_project(src_id)
            target = self.registry.find_project(dst_id)
            assert source is not None and target is not None
            next_target = replace(target)
            next_target.workspace_ids = merge_unique(
                target.workspace_ids,
                [*source.workspace_ids, source.project_id],
            )
            next_target.repo_fingerprints = merge_unique(
                target.repo_fingerprints,
                source.repo_fingerprints,
            )
            next_target.member_user_ids = sorted(
                set(target.member_user_ids)
                | set(source.member_user_ids)
                | self._project_owners(source)
                - {""}
            )
            next_target.official_resource_ids = merge_unique(
                target.official_resource_ids,
                source.official_resource_ids,
            )
            next_target.governance_state = merge_project_governance_state(
                target.governance_state,
                source.governance_state,
            )

            next_source = replace(source)
            next_source.status = "archived"
            next_source.workspace_ids = []
            next_source.repo_fingerprints = []

            saved_target, target_scope = self._commit(next_target, already_locked=True)
            saved_source, _ = self._commit(next_source, already_locked=True)

        migrated: dict[str, int] = {}
        if vault_migrator is not None:
            try:
                migrated = dict(vault_migrator(src_id, dst_id) or {})
            except Exception:
                migrated = {}

        return {
            "status": "ok",
            "source_project": to_plain(saved_source),
            "target_project": to_plain(saved_target),
            "governed_scope": to_plain(target_scope),
            "migrated": migrated,
        }

    @classmethod
    def _classify_access_mode(
        cls,
        project: ProjectRecord,
    ) -> tuple[str, list[str]]:
        principals = list(project.access_principals)
        if any(p.startswith("team:") or p in {"public", "*"} for p in principals):
            return "team", []
        users = sorted(
            p.split(":", 1)[1]
            for p in principals
            if p.startswith("user:") and p.split(":", 1)[1]
        )
        owners = cls._project_owners(project)
        if set(users) <= owners:
            return "owner_only", users
        return "restricted", users

    def _commit(
        self,
        project: ProjectRecord,
        *,
        already_locked: bool = False,
    ) -> tuple[ProjectRecord, Any]:
        if not already_locked:
            with self.registry.store.lock():
                return self._commit(project, already_locked=True)
        candidate = replace(project)
        existing = self.registry.find_project(candidate.project_id)
        if (
            existing is not None
            and self._project_payload(existing)
            == self._project_payload(candidate)
        ):
            scope = self.scope_projector.project_project_record(
                existing,
                already_locked=True,
            )
            return existing, scope
        candidate.updated_at = now_iso()
        scope_catalog_before = self.scope_directory._catalog()
        feed_existed = self.scope_directory.feed_path.exists()
        feed_size = (
            self.scope_directory.feed_path.stat().st_size
            if feed_existed
            else 0
        )
        saved = self.registry._replace_project_record(
            candidate,
            rebuild_indexes=False,
        )
        try:
            # Project first is deliberately fail-closed. A process crash can
            # at worst leave an unprojected ProjectRecord, which grants no
            # access and is repaired by the next service rebuild.
            scope = self.scope_projector.project_project_record(
                candidate,
                already_locked=True,
            )
        except BaseException:
            target = project_path(
                self.registry.paths.team_projects,
                candidate.project_id,
            )
            if existing is None:
                try:
                    target.unlink()
                except FileNotFoundError:
                    pass
            else:
                self.registry.store.write_json(target, existing)
            self.registry.store.write_json(
                self.scope_directory.catalog_path,
                scope_catalog_before,
            )
            if feed_existed:
                with self.scope_directory.feed_path.open("r+b") as handle:
                    handle.truncate(feed_size)
            else:
                try:
                    self.scope_directory.feed_path.unlink()
                except FileNotFoundError:
                    pass
            self.registry.rebuild_indexes()
            raise
        self.registry.rebuild_indexes()
        return saved, scope

    @staticmethod
    def _strings(values: Iterable[str]) -> list[str]:
        return list(
            dict.fromkeys(
                str(item).strip() for item in values if str(item).strip()
            )
        )

    @staticmethod
    def _project_payload(project: ProjectRecord) -> dict[str, Any]:
        payload = to_plain(project)
        payload.pop("created_at", None)
        payload.pop("updated_at", None)
        return payload

    @staticmethod
    def _project_owners(project: ProjectRecord) -> set[str]:
        return {
            project.created_by,
            *(item.user_id for item in project.maintainers),
        } - {""}

    @staticmethod
    def _can_access_project(
        project: ProjectRecord,
        principal: AuthenticatedPrincipal,
    ) -> bool:
        return bool(
            {
                f"user:{principal.user_id}",
                f"team:{principal.team_id}",
            }
            & set(project.access_principals)
        )

    @classmethod
    def _can_refresh_workspace_metadata(
        cls,
        project: ProjectRecord,
        user_id: str,
    ) -> bool:
        return (
            project.governance_state == "private"
            and user_id in cls._project_owners(project)
        )
