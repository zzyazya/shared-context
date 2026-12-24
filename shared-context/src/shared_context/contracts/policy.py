from __future__ import annotations

from dataclasses import dataclass
import fnmatch
from pathlib import Path

from .models import ContextEvent, Identity, LocalPolicies, PolicyDecision, ProjectRecord, ResourceManifest, WorkspaceRecord


class PolicyError(PermissionError):
    pass


@dataclass(frozen=True)
class GovernedWorkspaceContext:
    """Central authorization facts plus an untrusted ranking hint.

    The workspace supplied by an HTTP client is useful for ranking, but it is
    never an authorization fact.  Only workspace/project ids projected from
    scopes authorized for the authenticated endpoint are accepted here.
    """

    ranking_hint: WorkspaceRecord | None = None
    authorized_workspace_ids: frozenset[str] = frozenset()
    authorized_project_ids: frozenset[str] = frozenset()

    @property
    def workspace_id(self) -> str:
        return self.ranking_hint.workspace_id if self.ranking_hint else ""

    @property
    def display_name(self) -> str:
        return self.ranking_hint.display_name if self.ranking_hint else ""

    @property
    def root_path(self) -> str:
        return ""

    @property
    def vcs_root(self) -> str:
        return ""

    @property
    def authorization_principals(self) -> frozenset[str]:
        return frozenset(
            {
                *(f"workspace:{item}" for item in self.authorized_workspace_ids),
                *(f"project:{item}" for item in self.authorized_project_ids),
            }
        )


def governed_project_ids(
    workspace: WorkspaceRecord | GovernedWorkspaceContext | None,
) -> frozenset[str] | None:
    if isinstance(workspace, GovernedWorkspaceContext):
        return workspace.authorized_project_ids
    return None


def discover_principals(
    identity: Identity,
    workspace: WorkspaceRecord | GovernedWorkspaceContext | None = None,
) -> set[str]:
    allowed = {"public", "*", f"user:{identity.user_id}", f"team:{identity.team_id}"}
    if isinstance(workspace, GovernedWorkspaceContext):
        allowed.update(workspace.authorization_principals)
    elif workspace:
        # A local WorkspaceRecord is a locally trusted fact.  Central HTTP
        # ingress always replaces it with GovernedWorkspaceContext.
        allowed.update(
            {
                f"workspace:{workspace.workspace_id}",
                f"project:{workspace.workspace_id}",
            }
        )
    return allowed


class PolicyGate:
    def __init__(self, policies: LocalPolicies):
        self.policies = policies

    def require(
        self,
        event: ContextEvent,
        identity: Identity | None = None,
        resource: ResourceManifest | None = None,
        workspace: WorkspaceRecord | None = None,
        project: ProjectRecord | None = None,
    ) -> PolicyDecision:
        decision = self.decide(event, identity=identity, resource=resource, workspace=workspace, project=project)
        if not decision.allowed:
            raise PolicyError(decision.reason)
        return decision

    def decide(
        self,
        event: ContextEvent,
        identity: Identity | None = None,
        resource: ResourceManifest | None = None,
        workspace: WorkspaceRecord | None = None,
        project: ProjectRecord | None = None,
    ) -> PolicyDecision:
        actor = event.actor_user_id or (identity.user_id if identity else "")
        action = event.action
        if action == "recommend" and not self.policies.route_enabled:
            return denied(action, actor, event.resource_id, "route_disabled")
        if action == "publish" and not self.policies.upload_enabled:
            return denied(action, actor, event.resource_id, "upload_disabled")
        if action == "publish" and not self.policies.share_enabled:
            return denied(action, actor, event.resource_id, "share_disabled")
        if action in {"publish", "read_through", "request_access"} and not self.policies.team_broker_enabled:
            return denied(action, actor, event.resource_id, "team_broker_disabled")
        if action == "read_through" and not self.policies.owner_read_through_enabled:
            return denied(action, actor, event.resource_id, "owner_read_through_disabled")
        if action == "remote_agent_interaction":
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if not self.policies.route_enabled:
                return denied(action, actor, event.resource_id, "route_disabled")
            if not self.policies.team_broker_enabled:
                return denied(action, actor, event.resource_id, "team_broker_disabled")
            if not self.policies.remote_agent_interaction_enabled:
                return denied(action, actor, event.resource_id, "remote_agent_interaction_disabled")
            return allowed(action, actor, event.resource_id, "remote_agent_interaction_allowed")
        if action in {"setup_workspace", "dismiss_workspace"}:
            return allowed(action, actor, event.resource_id, "workspace_action_allowed")
        if action in {"recommend", "inspect", "check_access", "request_access"}:
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if resource and not can_discover(identity, resource, workspace):
                return denied(action, actor, resource.resource_id, "forbidden")
            return allowed(action, actor, event.resource_id, "manifest_visible")
        project_context_index_actions = {"workspace_enabled", "index_workspace", "refresh_project_context_assets"}
        if action in project_context_index_actions and workspace is None:
            return denied(action, actor, event.resource_id, "workspace_not_enabled")
        if action in project_context_index_actions:
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
        if action in project_context_index_actions and not self.policies.workspace_index_enabled:
            return denied(action, actor, event.resource_id, "workspace_index_disabled")
        if action in project_context_index_actions:
            return allowed(action, actor, event.resource_id, "index_allowed")
        if action in {"read_pack", "read_through"}:
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if resource is None:
                return denied(action, actor, event.resource_id, "resource_not_found")
            if resource.status == "revoked" or resource.access.publish_state == "revoked":
                return denied(action, actor, resource.resource_id, "revoked")
            if not can_read(identity, resource, workspace):
                return denied(action, actor, resource.resource_id, "needs_permission")
            if action == "read_through" and resource.content_strategy.mode != "owner_read_through":
                return denied(action, actor, resource.resource_id, "not_owner_read_through_resource")
            return allowed(action, actor, resource.resource_id, "read_allowed")
        if action in {"publish", "revoke"}:
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if resource and resource.owner_user_id != identity.user_id:
                return denied(action, actor, resource.resource_id, "owner_required")
            return allowed(action, actor, event.resource_id, "owner_allowed")
        if action == "manage_project_view":
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if event.payload.get("confirmed_by_user") is not True:
                return denied(action, actor, event.resource_id, "requires_user_confirmation")
            if project is None:
                maintainer_ids = set(event.payload.get("maintainer_user_ids", []))
                if actor not in maintainer_ids:
                    return denied(action, actor, event.resource_id, "project_maintainer_required")
                return allowed(action, actor, event.resource_id, "project_creator_is_maintainer")
            if not is_project_maintainer(identity, project):
                return denied(action, actor, event.resource_id, "project_maintainer_required")
            return allowed(action, actor, event.resource_id, "project_maintainer_allowed")
        if action in {
            "manage_project_maintainers",
            "manage_project_members",
            "manage_project_access",
        }:
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if is_team_admin(identity, event.payload.get("team_admin_user_ids", [])):
                return allowed(action, actor, event.resource_id, "team_admin_allowed")
            if project and is_project_maintainer(identity, project):
                return allowed(action, actor, event.resource_id, "project_maintainer_allowed")
            if (
                action == "manage_project_maintainers"
                and project is None
                and event.payload.get("allow_bootstrap_without_admins") is True
            ):
                return allowed(action, actor, event.resource_id, "project_maintainer_bootstrap_allowed")
            return denied(action, actor, event.resource_id, "team_admin_or_project_maintainer_required")
        if action == "manage_official_resource":
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if project is None:
                return denied(action, actor, event.resource_id, "project_not_found")
            if project.governance_state != "public":
                return denied(action, actor, event.resource_id, "public_project_required")
            if not is_project_maintainer(identity, project):
                return denied(action, actor, event.resource_id, "project_maintainer_required")
            return allowed(action, actor, event.resource_id, "project_maintainer_allowed")
        if action in {
            "read_project_work",
            "manage_project_work_catalog",
            "contribute_project_work",
            "verify_project_work",
            "manage_progress_participation",
        }:
            if identity is None:
                return denied(action, actor, event.resource_id, "identity_required")
            if project is None:
                return denied(action, actor, event.resource_id, "project_not_found")
            if project.governance_state != "public" or project.status != "active":
                return denied(action, actor, event.resource_id, "active_public_project_required")
            if action == "read_project_work":
                if not has_project_access(identity, project):
                    return denied(action, actor, event.resource_id, "project_access_required")
                return allowed(action, actor, event.resource_id, "project_read_allowed")
            if action == "manage_project_work_catalog":
                if not is_project_maintainer(identity, project):
                    return denied(action, actor, event.resource_id, "project_maintainer_required")
                return allowed(action, actor, event.resource_id, "project_maintainer_allowed")
            if action == "manage_progress_participation":
                if event.payload.get("principal_user_id") != identity.user_id:
                    return denied(action, actor, event.resource_id, "progress_participation_self_only")
                if event.payload.get("granted_by_current_user") is not True:
                    return denied(action, actor, event.resource_id, "current_user_grant_required")
                if not has_project_access(identity, project):
                    return denied(action, actor, event.resource_id, "project_access_required")
                return allowed(action, actor, event.resource_id, "progress_participation_self_allowed")
            if event.payload.get("catalog_role_authorized") is not True:
                reason = (
                    "work_package_verification_role_required"
                    if action == "verify_project_work"
                    else "work_package_contributor_role_required"
                )
                return denied(action, actor, event.resource_id, reason)
            if not has_project_access(identity, project):
                return denied(action, actor, event.resource_id, "project_access_required")
            return allowed(action, actor, event.resource_id, "catalog_role_allowed")
        return denied(action, actor, event.resource_id, "unknown_action")

    def validate_local_path(self, path: Path, roots: list[Path], workspace: WorkspaceRecord | None = None) -> None:
        resolved = path.expanduser().resolve()
        if not resolved.exists():
            raise PolicyError("source_missing")
        if not resolved.is_file():
            raise PolicyError("source_not_file")
        if resolved.suffix.lower() not in set(self.policies.allowed_text_extensions):
            raise PolicyError("unsupported_file_type")
        candidates = [root.resolve() for root in roots]
        if workspace:
            candidates.append(Path(workspace.root_path).resolve())
        if not any(is_within(resolved, root) for root in candidates):
            raise PolicyError("source_outside_authorized_roots")
        if is_blocked(resolved, self.policies.blocked_patterns, candidates):
            raise PolicyError("blocked_path")


def allowed(action: str, actor: str, resource_id: str, reason: str) -> PolicyDecision:
    return PolicyDecision(True, reason, action, actor_user_id=actor, resource_id=resource_id)


def denied(action: str, actor: str, resource_id: str, reason: str) -> PolicyDecision:
    return PolicyDecision(False, reason, action, actor_user_id=actor, resource_id=resource_id)


def is_project_maintainer(identity: Identity, project: ProjectRecord) -> bool:
    if project.created_by == identity.user_id:
        return True
    return any(item.user_id == identity.user_id for item in project.maintainers)


def is_team_admin(identity: Identity, team_admin_user_ids: list[str]) -> bool:
    return identity.user_id in set(team_admin_user_ids)


def has_project_access(identity: Identity, project: ProjectRecord) -> bool:
    if is_project_maintainer(identity, project):
        return True
    if identity.user_id in set(project.member_user_ids):
        return True
    principals = set(project.access_principals)
    return bool(
        {
            "public",
            "*",
            f"user:{identity.user_id}",
            f"team:{identity.team_id}",
        }
        & principals
    )


def can_discover(
    identity: Identity,
    resource: ResourceManifest,
    workspace: WorkspaceRecord | GovernedWorkspaceContext | None = None,
) -> bool:
    if resource.owner_user_id == identity.user_id:
        return True
    return any(principal_matches(identity, item, workspace) for item in resource.access.discover)


def can_read(
    identity: Identity,
    resource: ResourceManifest,
    workspace: WorkspaceRecord | GovernedWorkspaceContext | None = None,
) -> bool:
    if resource.owner_user_id == identity.user_id:
        return True
    return any(principal_matches(identity, item, workspace) for item in resource.access.read)


def principal_matches(
    identity: Identity,
    principal: str,
    workspace: WorkspaceRecord | GovernedWorkspaceContext | None = None,
) -> bool:
    return principal in discover_principals(identity, workspace)


def is_within(path: Path, root: Path) -> bool:
    try:
        path.resolve().relative_to(root.resolve())
        return True
    except ValueError:
        return False


def is_blocked(path: Path, patterns: list[str], roots: list[Path]) -> bool:
    names = [path.name, path.as_posix()]
    for root in roots:
        try:
            names.append(path.resolve().relative_to(root.resolve()).as_posix())
        except ValueError:
            pass
    for pattern in patterns:
        normalized = pattern.replace("\\", "/")
        for name in names:
            if fnmatch.fnmatch(name.replace("\\", "/"), normalized):
                return True
    return False
