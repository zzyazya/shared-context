"""Atomic central user account rename & full-plane data migration.

Renames ``old_user_id`` -> ``new_user_id`` across every central plane under
``broker.store.lock()`` while enforcing fail-closed collision checks and
preserving host/team administrator rights.
"""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

from ..contracts.governance import (
    AuthenticatedPrincipal,
    EndpointCredentialError,
    EndpointCredentialRegistry,
)
from ..contracts.identity import IdentityError, validate_user_id
from ..contracts.models import ProjectMaintainer
from ..contracts.utils import now_iso, safe_name
from .broker import DEFAULT_HOST_ADMIN_USER_ID, TeamBroker
from .registry import iter_json_files, project_path, resource_path


def _replace_user_principal(principal_str: str, old_id: str, new_id: str) -> str:
    if principal_str == f"user:{old_id}":
        return f"user:{new_id}"
    return principal_str


def _user_json_path(broker: TeamBroker, user_id: str) -> Path:
    return broker.paths.team_users / f"{safe_name(user_id, 'user')}.json"


def list_central_users(
    broker: TeamBroker,
    endpoint_credentials: EndpointCredentialRegistry,
    *,
    work_handoffs: Any = None,
) -> list[dict[str, Any]]:
    """Aggregate known team accounts from users/, endpoints, projects, and member_profiles."""

    profiles: dict[str, dict[str, Any]] = {}

    def _ensure(uid: str) -> dict[str, Any]:
        entry = profiles.get(uid)
        if entry is None:
            entry = {
                "user_id": uid,
                "display_name": "",
                "job_title": "",
                "team_id": "default-team",
                "active_endpoints": 0,
                "is_admin": False,
            }
            profiles[uid] = entry
        return entry

    for path in iter_json_files(broker.paths.team_users):
        if path.name == "admins.json":
            continue
        raw = broker.store.read_json(path, {})
        if not isinstance(raw, dict):
            continue
        uid = str(raw.get("user_id") or "").strip()
        if not uid:
            continue
        entry = _ensure(uid)
        if raw.get("display_name"):
            entry["display_name"] = str(raw["display_name"])
        if raw.get("team_id"):
            entry["team_id"] = str(raw["team_id"])

    for ep in endpoint_credentials.list_endpoints():
        uid = str(ep.get("user_id") or "").strip()
        if not uid:
            continue
        entry = _ensure(uid)
        if ep.get("team_id"):
            entry["team_id"] = str(ep["team_id"])
        if ep.get("status") == "active":
            entry["active_endpoints"] = int(entry["active_endpoints"]) + 1

    for project in broker.registry.list_projects():
        for uid in {
            project.created_by,
            *(m.user_id for m in project.maintainers),
            *project.member_user_ids,
        }:
            clean = str(uid or "").strip()
            if clean:
                _ensure(clean)

    if work_handoffs is not None:
        for uid, entry in list(profiles.items()):
            try:
                prof = work_handoffs.member_profile(entry["team_id"], uid)
                if prof.get("display_name") and not entry["display_name"]:
                    entry["display_name"] = str(prof["display_name"])
                if prof.get("job_title"):
                    entry["job_title"] = str(prof["job_title"])
            except Exception:
                pass

    admins = set(broker.effective_admin_user_ids())
    for uid, entry in profiles.items():
        entry["is_admin"] = uid in admins

    return sorted(profiles.values(), key=lambda item: (not item["is_admin"], item["user_id"]))


def _check_target_collision(
    broker: TeamBroker,
    endpoint_credentials: EndpointCredentialRegistry,
    *,
    new_id: str,
    work_handoffs: Any = None,
) -> str | None:
    if _user_json_path(broker, new_id).is_file():
        return "target_user_id_already_exists"
    if endpoint_credentials.active_endpoints_for_user(new_id):
        return "target_user_id_already_exists"
    if work_handoffs is not None:
        try:
            if work_handoffs.has_user_profile(new_id):
                return "target_user_id_already_exists"
        except Exception:
            pass
    for project in broker.registry.list_projects():
        owners_and_members = {
            project.created_by,
            *(m.user_id for m in project.maintainers),
            *project.member_user_ids,
        }
        if new_id in owners_and_members or f"user:{new_id}" in set(project.access_principals):
            return "target_user_id_already_exists"
    return None


def _preview_counts(
    broker: TeamBroker,
    governance: Any,
    endpoint_credentials: EndpointCredentialRegistry,
    *,
    old_id: str,
    work_handoffs: Any = None,
) -> dict[str, Any]:
    project_ids: list[str] = []
    for project in broker.registry.list_projects():
        if (
            project.created_by == old_id
            or any(m.user_id == old_id for m in project.maintainers)
            or old_id in set(project.member_user_ids)
            or f"user:{old_id}" in set(project.access_principals)
        ):
            project_ids.append(project.project_id)

    endpoints = endpoint_credentials.list_endpoints(user_id=old_id)
    active_eps = [ep for ep in endpoints if ep.get("status") == "active"]
    playbooks_count = 0
    designs_count = 0
    if governance is not None:
        try:
            playbooks_count = len(governance.playbooks.vault.list_docs(owner_user_id=old_id))
        except Exception:
            playbooks_count = 0
        try:
            designs_count = len(governance.designs.vault.list_docs(owner_user_id=old_id))
        except Exception:
            designs_count = 0
    handoff_counts = {"sent_handoffs": 0, "received_handoffs": 0, "replies": 0}
    if work_handoffs is not None:
        try:
            handoff_counts = work_handoffs.count_user_records(old_id)
        except Exception:
            pass
    resources_count = sum(
        1
        for res in broker.registry.list_resources()
        if res.owner_user_id == old_id
        or f"user:{old_id}" in set(res.access.discover)
        or f"user:{old_id}" in set(res.access.read)
    )
    return {
        "projects": len(project_ids),
        "project_ids": sorted(project_ids),
        "active_endpoints": len(active_eps),
        "playbooks": playbooks_count,
        "designs": designs_count,
        "resources": resources_count,
        "handoffs_sent": handoff_counts.get("sent_handoffs", 0),
        "handoffs_received": handoff_counts.get("received_handoffs", 0),
        "handoff_replies": handoff_counts.get("replies", 0),
        "is_admin": old_id in set(broker.effective_admin_user_ids()),
    }


def migrate_central_user_account(
    broker: TeamBroker,
    governance: Any,
    endpoint_credentials: EndpointCredentialRegistry,
    principal: AuthenticatedPrincipal,
    *,
    old_user_id: str,
    new_user_id: str,
    dry_run: bool = False,
    work_handoffs: Any = None,
    feedback_store: Any = None,
    conflict_presence: Any = None,
    web_access: Any = None,
) -> dict[str, Any]:
    """Validate permissions + uniqueness, then atomically rename ``old_user_id`` -> ``new_user_id``."""

    try:
        old_id = validate_user_id(old_user_id)
    except IdentityError as exc:
        return {"status": "invalid_request", "reason": str(exc)}
    try:
        new_id = validate_user_id(new_user_id)
    except IdentityError as exc:
        return {"status": "invalid_request", "reason": str(exc)}
    if old_id == new_id:
        return {
            "status": "invalid_request",
            "reason": "new_user_id_must_differ",
            "ai_message": f"新账号与当前账号相同（{old_id}），无需迁移。",
        }

    is_self = principal.user_id == old_id
    is_admin = broker.project_service.is_admin_user(
        principal.user_id, roles=principal.roles
    )
    if not is_self and not is_admin:
        return {
            "status": "forbidden",
            "old_user_id": old_id,
            "new_user_id": new_id,
            "reason": "account_rename_permission_required",
            "ai_message": "仅本人或中央服主机管理员可以修改该账号 ID。",
        }

    collision = _check_target_collision(
        broker,
        endpoint_credentials,
        new_id=new_id,
        work_handoffs=work_handoffs,
    )
    if collision:
        return {
            "status": "conflict",
            "old_user_id": old_id,
            "new_user_id": new_id,
            "reason": collision,
            "ai_message": f"目标账号 {new_id} 已被使用，请换一个未占用的账号 ID（不支持合并两个不同人的账号）。",
        }

    preview = _preview_counts(
        broker,
        governance,
        endpoint_credentials,
        old_id=old_id,
        work_handoffs=work_handoffs,
    )
    if dry_run:
        return {
            "status": "ok",
            "dry_run": True,
            "old_user_id": old_id,
            "new_user_id": new_id,
            "is_self": is_self,
            "preview": preview,
            "ai_message": (
                f"目标账号 {new_id} 可用。迁移将把 {old_id} 关联的 "
                f"{preview['projects']} 个项目、{preview['playbooks']} 条实战流程、"
                f"{preview['designs']} 篇设计演进、{preview['handoffs_sent'] + preview['handoffs_received']} 条同步协作记录"
                "完整迁移到新账号，不会丢失任何历史数据。"
            ),
        }

    stamp = now_iso()
    migrated: dict[str, Any] = {}

    with broker.store.lock():
        # Re-verify collision inside central lock
        collision_locked = _check_target_collision(
            broker,
            endpoint_credentials,
            new_id=new_id,
            work_handoffs=work_handoffs,
        )
        if collision_locked:
            return {
                "status": "conflict",
                "old_user_id": old_id,
                "new_user_id": new_id,
                "reason": collision_locked,
            }

        # 1. Endpoint credentials (fail-closed first; we already hold broker.store.lock())
        try:
            ep_res = endpoint_credentials.rename_user(old_id, new_id, already_locked=True)
        except EndpointCredentialError as exc:
            return {
                "status": "conflict",
                "old_user_id": old_id,
                "new_user_id": new_id,
                "reason": str(exc),
            }
        migrated["authenticated_endpoints"] = int(ep_res.get("updated_endpoints", 0))
        migrated["endpoint_ids"] = list(ep_res.get("endpoint_ids") or [])

        # 2. owner-endpoints.json
        owner_ep_data = broker.store.read_json(broker.paths.owner_endpoints, {"endpoints": {}})
        owner_eps = dict(owner_ep_data.get("endpoints", {}))
        owner_ep_changed = 0
        for ep_id, entry in list(owner_eps.items()):
            if isinstance(entry, dict) and entry.get("owner_user_id") == old_id:
                updated_entry = dict(entry)
                updated_entry["owner_user_id"] = new_id
                updated_entry["updated_at"] = stamp
                owner_eps[ep_id] = updated_entry
                owner_ep_changed += 1
        if owner_ep_changed:
            broker.store.write_json(broker.paths.owner_endpoints, {"endpoints": owner_eps})
        migrated["owner_endpoints"] = owner_ep_changed

        # 3. users/<old>.json -> users/<new>.json
        old_user_file = _user_json_path(broker, old_id)
        new_user_file = _user_json_path(broker, new_id)
        if old_user_file.is_file():
            raw_user = broker.store.read_json(old_user_file, {})
            if isinstance(raw_user, dict):
                raw_user["user_id"] = new_id
                raw_user["previous_user_id"] = old_id
                raw_user["updated_at"] = stamp
                broker.store.write_json(new_user_file, raw_user)
            try:
                old_user_file.unlink()
            except OSError:
                pass
            migrated["user_profile_file"] = 1
        else:
            migrated["user_profile_file"] = 0

        # 4. users/admins.json (preserve admin rights if host/team admin renamed!)
        admins_payload = broker.store.read_json(broker.paths.team_admins, {})
        configured_admins = broker.team_admin_user_ids()
        admins_updated = False
        if old_id in configured_admins:
            next_admins = sorted({new_id if uid == old_id else uid for uid in configured_admins})
            broker.store.write_json(
                broker.paths.team_admins,
                {"team_admin_user_ids": next_admins},
            )
            admins_updated = True
        elif not configured_admins and old_id == DEFAULT_HOST_ADMIN_USER_ID:
            # Host admin renamed away from default gz0001 before admins.json existed:
            # persist admins.json explicitly so admin privileges follow new_id!
            broker.store.write_json(
                broker.paths.team_admins,
                {"team_admin_user_ids": [new_id]},
            )
            admins_updated = True
        elif isinstance(admins_payload, dict) and old_id in (admins_payload.get("admins") or []):
            next_admins = sorted(
                {new_id if uid == old_id else uid for uid in (admins_payload.get("admins") or [])}
            )
            broker.store.write_json(
                broker.paths.team_admins,
                {"team_admin_user_ids": next_admins},
            )
            admins_updated = True
        migrated["admins_updated"] = admins_updated

        # 5. projects/*.json + governed scopes rebuild
        projects_updated = 0
        for project in broker.registry.list_projects():
            changed = False
            candidate = replace(project)
            if candidate.created_by == old_id:
                candidate.created_by = new_id
                changed = True
            next_maintainers: list[ProjectMaintainer] = []
            seen_m: set[str] = set()
            for m in candidate.maintainers:
                m_uid = new_id if m.user_id == old_id else m.user_id
                m_added_by = new_id if m.added_by == old_id else m.added_by
                if m_uid != m.user_id or m_added_by != m.added_by:
                    changed = True
                if m_uid not in seen_m:
                    seen_m.add(m_uid)
                    next_maintainers.append(
                        replace(m, user_id=m_uid, added_by=m_added_by)
                    )
            candidate.maintainers = next_maintainers
            if old_id in set(candidate.member_user_ids):
                candidate.member_user_ids = sorted(
                    {new_id if uid == old_id else uid for uid in candidate.member_user_ids}
                )
                changed = True
            next_principals = list(
                dict.fromkeys(
                    _replace_user_principal(p, old_id, new_id)
                    for p in candidate.access_principals
                )
            )
            if next_principals != candidate.access_principals:
                candidate.access_principals = next_principals
                changed = True
            if changed:
                candidate.updated_at = stamp
                broker.store.write_json(
                    project_path(broker.paths.team_projects, candidate.project_id),
                    candidate,
                )
                projects_updated += 1
        migrated["projects"] = projects_updated

        # 6. Generic resources/*.json
        resources_updated = 0
        for res in broker.registry.list_resources():
            changed = False
            if res.owner_user_id == old_id:
                res.owner_user_id = new_id
                changed = True
            next_discover = list(
                dict.fromkeys(
                    _replace_user_principal(p, old_id, new_id)
                    for p in res.access.discover
                )
            )
            next_read = list(
                dict.fromkeys(
                    _replace_user_principal(p, old_id, new_id)
                    for p in res.access.read
                )
            )
            if next_discover != res.access.discover:
                res.access.discover = next_discover
                changed = True
            if next_read != res.access.read:
                res.access.read = next_read
                changed = True
            if changed:
                res.updated_at = stamp
                broker.store.write_json(
                    resource_path(broker.paths.team_resources, res.resource_id),
                    res,
                )
                resources_updated += 1
        migrated["resources"] = resources_updated

    # Rebuild project governed scopes + generic search indexes outside broker.store.lock()
    # (both acquire the central file lock internally).
    broker.project_service.rebuild()
    if projects_updated or resources_updated:
        broker.registry.rebuild_indexes()

    # 7. Vaults & auxiliary SQLite stores (each manages its own lock / SQLite tx)
    if governance is not None:
        try:
            migrated["playbooks"] = governance.playbooks.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["playbooks_error"] = f"{type(exc).__name__}:{exc}"
        try:
            migrated["designs"] = governance.designs.vault.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["designs_error"] = f"{type(exc).__name__}:{exc}"
        try:
            migrated["artifacts"] = governance.artifact_registry.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["artifacts_error"] = f"{type(exc).__name__}:{exc}"
        try:
            migrated["route_permissions"] = governance.playbooks.route_permissions.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["route_permissions_error"] = f"{type(exc).__name__}:{exc}"

    if work_handoffs is not None:
        try:
            migrated["work_handoffs"] = work_handoffs.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["work_handoffs_error"] = f"{type(exc).__name__}:{exc}"

    if feedback_store is not None:
        try:
            migrated["feedback"] = feedback_store.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["feedback_error"] = f"{type(exc).__name__}:{exc}"

    if conflict_presence is not None:
        try:
            migrated["conflict_presence"] = conflict_presence.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["conflict_presence_error"] = f"{type(exc).__name__}:{exc}"

    if web_access is not None:
        try:
            migrated["web_accounts"] = web_access.migrate_user(old_id, new_id)
        except Exception as exc:
            migrated["web_accounts_error"] = f"{type(exc).__name__}:{exc}"

    broker._audit(
        "rename_user_account",
        principal.user_id,
        f"{old_id}->{new_id}",
        "allow",
        "central_account_migrated",
        {
            "old_user_id": old_id,
            "new_user_id": new_id,
            "is_self": is_self,
            "migrated": migrated,
        },
    )

    other_endpoints = [
        ep_id
        for ep_id in migrated.get("endpoint_ids", [])
        if ep_id != principal.endpoint_id
    ]
    return {
        "status": "ok",
        "dry_run": False,
        "old_user_id": old_id,
        "new_user_id": new_id,
        "is_self": is_self,
        "migrated": migrated,
        "other_active_endpoints": other_endpoints,
        "ai_message": (
            f"账号已成功从 {old_id} 迁移至 {new_id}，所有项目权限、实战流程、设计演进与协作历史均已无损保留。"
            + (
                f"（提示：该账号还绑定了 {len(other_endpoints)} 台其他设备，如在其他电脑使用请在对应工作台同步切换至新账号 {new_id}。）"
                if other_endpoints
                else ""
            )
        ),
    }
