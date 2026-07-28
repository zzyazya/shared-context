from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import PurePosixPath
import re
from typing import Any, Mapping, Sequence

from ...contracts.public_project_work import (
    ATTENTION_MODES,
    CATALOG_BUSINESS_LIFECYCLES,
    CONTRIBUTOR_ROLES,
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    validate_public_project_work_target_selector,
)
from ...contracts.utils import sha256_text


BACKGROUND_SNAPSHOT_SCHEMA = "public_project_work_background_snapshot.v1"
PROGRESS_EFFECT_SCHEMA = "public_project_work_local_effect.v1"
PROGRESS_OUTBOX_SCHEMA = "public_project_work_background_submission.v1"
FINAL_SUBSCRIPTIONS = frozenset(
    {
        "workspace_enabled",
        "workspace_opened",
        "agent_session_started",
        "agent_user_input_observed",
        "agent_response_observed",
        "agent_turn_completed",
        "agent_conversation_compacting",
        "agent_conversation_compacted",
        "agent_session_ended",
        "agent_document_candidate_changed",
        "agent_window_long_silence_observed",
        "service_reconcile",
        "explicit_refresh",
    }
)

PROJECT_ROLES = frozenset(
    {"maintainer", "member", "reader"}
)
ATTENTION_STATES = frozenset({"hot", "warm", "cold"})
TERMINAL_BUSINESS_LIFECYCLES = frozenset(
    {"cancelled", "superseded", "archived"}
)
SUPPORTED_DOCUMENT_SUFFIXES = frozenset({".md", ".mdc"})
_SHA256 = re.compile(r"^sha256:[0-9a-f]{64}$")
_CATALOG_PARTICIPANT_ROLE_FIELDS = {
    "workstream": frozenset(),
    "feature": frozenset({"primary_owner", "participant", "coordinator"}),
    "work_package": frozenset(
        {
            "primary_owner",
            "contributor",
            "reviewer",
            "tester",
            "acceptance_owner",
        }
    ),
}


class PublicProjectWorkProgressModelError(ValueError):
    pass


@dataclass(frozen=True)
class ProjectAuthority:
    project_id: str
    governed_scope_ref: str
    acl_version: int
    lifecycle_epoch: int
    catalog_revision: int
    role: str

    @property
    def is_maintainer(self) -> bool:
        return self.role == "maintainer"


@dataclass(frozen=True)
class ParticipationGrant:
    project_id: str = ""
    principal_user_id: str = ""
    participation_mode: str = "explicit_only"
    allowed_attention_modes: tuple[str, ...] = ()
    grant_revision: int = 0
    background_enabled: bool = False
    scope_binding_current: bool = True

    def allows_background(self, attention_mode: str) -> bool:
        return bool(
            self.background_enabled
            and self.scope_binding_current
            and self.participation_mode == "background_contribution"
            and attention_mode in self.allowed_attention_modes
        )


@dataclass(frozen=True)
class BoundDocumentRef:
    relative_path: str
    document_revision: str
    content_hash: str
    document_role: str


@dataclass(frozen=True)
class CatalogObjectCandidate:
    object_kind: str
    workstream_id: str
    feature_id: str
    work_package_id: str
    title: str
    aliases: tuple[str, ...] = ()
    goal_and_boundary: str = ""
    business_lifecycle: str = "active"
    participant_roles: dict[str, tuple[str, ...]] = field(default_factory=dict)
    planned_stage_ids: tuple[str, ...] = ()

    @property
    def stable_object_id(self) -> str:
        if self.object_kind == "workstream":
            return self.workstream_id
        if self.object_kind == "feature":
            return self.feature_id
        return self.work_package_id

    def as_llm_candidate(self) -> dict[str, Any]:
        return {
            "object_kind": self.object_kind,
            "workstream_id": self.workstream_id,
            "feature_id": self.feature_id,
            "work_package_id": self.work_package_id,
            "title": self.title,
            "aliases": list(self.aliases),
            "goal_and_boundary": self.goal_and_boundary,
            "business_lifecycle": self.business_lifecycle,
            "participant_roles": {
                role: list(user_ids)
                for role, user_ids in sorted(self.participant_roles.items())
            },
            "planned_stage_ids": list(self.planned_stage_ids),
        }


@dataclass(frozen=True)
class AttentionItem:
    workstream_id: str
    feature_id: str
    work_package_id: str
    title: str
    attention_state: str
    attention_modes: tuple[str, ...]
    business_lifecycle: str
    participant_roles: tuple[str, ...]
    aliases: tuple[str, ...]
    planned_stage_ids: tuple[str, ...]
    bound_document_refs: tuple[BoundDocumentRef, ...]
    target_selector: dict[str, Any]

    @property
    def is_hot(self) -> bool:
        return (
            self.attention_state == "hot"
            and self.business_lifecycle not in TERMINAL_BUSINESS_LIFECYCLES
        )

    def allows_mode(self, mode: str) -> bool:
        return self.is_hot and mode in self.attention_modes

    def as_llm_candidate(self) -> dict[str, Any]:
        return {
            "workstream_id": self.workstream_id,
            "feature_id": self.feature_id,
            "work_package_id": self.work_package_id,
            "title": self.title,
            "aliases": list(self.aliases),
            "attention_state": self.attention_state,
            "attention_modes": list(self.attention_modes),
            "business_lifecycle": self.business_lifecycle,
            "participant_roles": list(self.participant_roles),
            "planned_stage_ids": list(self.planned_stage_ids),
            "target_selector": dict(self.target_selector),
        }

    @property
    def bound_document_paths(self) -> tuple[str, ...]:
        return tuple(item.relative_path for item in self.bound_document_refs)


@dataclass(frozen=True)
class BackgroundSnapshot:
    status: str
    project: ProjectAuthority | None = None
    participation: ParticipationGrant = field(default_factory=ParticipationGrant)
    attention_items: tuple[AttentionItem, ...] = ()
    catalog_candidates: tuple[CatalogObjectCandidate, ...] = ()
    pending_clarifications: tuple[dict[str, Any], ...] = ()
    reason: str = ""

    @property
    def ready(self) -> bool:
        return bool(self.status == "ready" and self.project is not None)

    @property
    def hot_attention(self) -> tuple[AttentionItem, ...]:
        return tuple(item for item in self.attention_items if item.is_hot)

def coerce_background_snapshot(value: BackgroundSnapshot | Mapping[str, Any]) -> BackgroundSnapshot:
    if isinstance(value, BackgroundSnapshot):
        return value
    if not isinstance(value, Mapping):
        raise PublicProjectWorkProgressModelError("progress_background_snapshot_mapping_required")
    expected = {
        "schema_version",
        "project",
        "participation",
        "attention_items",
        "catalog_candidates",
        "pending_clarifications",
        "catalog_pointer",
    }
    _require_exact_fields(value, expected, "progress_background_snapshot")
    if value["schema_version"] != BACKGROUND_SNAPSHOT_SCHEMA:
        raise PublicProjectWorkProgressModelError("progress_background_snapshot_schema_invalid")
    project_wire = _mapping(value.get("project"), "project")
    if set(project_wire) == {"status", "reason"}:
        status = _string(project_wire, "status")
        if status not in {
            "not_public_project",
            "ambiguous_project_binding",
            "attention_overflow",
        }:
            raise PublicProjectWorkProgressModelError(
                "progress_background_negative_status_invalid"
            )
        reason = _required_text(project_wire.get("reason"), 500)
        if value.get("catalog_pointer") is not None:
            raise PublicProjectWorkProgressModelError(
                "progress_background_negative_catalog_pointer_forbidden"
            )
        if any(
            _mapping_list(value.get(field), field, limit)
            for field, limit in (
                ("attention_items", 500),
                ("catalog_candidates", 100),
                ("pending_clarifications", 20),
            )
        ):
            raise PublicProjectWorkProgressModelError(
                "progress_background_negative_collections_must_be_empty"
            )
        participation = _participation_grant(
            value.get("participation"), ""
        )
        if (
            participation.participation_mode != "disabled"
            or participation.background_enabled
            or participation.scope_binding_current
            or participation.grant_revision != 0
        ):
            raise PublicProjectWorkProgressModelError(
                "progress_background_negative_participation_invalid"
            )
        return BackgroundSnapshot(
            status=status,
            participation=participation,
            reason=reason,
        )
    catalog_pointer = _catalog_pointer(value.get("catalog_pointer"))
    project = _project_authority(project_wire, catalog_pointer)
    participation = _participation_grant(
        value.get("participation"), project.project_id
    )
    attention = tuple(
        _attention_item(item, project)
        for item in _mapping_list(value.get("attention_items"), "attention_items", 500)
    )
    if len({item.work_package_id for item in attention}) != len(attention):
        raise PublicProjectWorkProgressModelError("progress_attention_item_duplicate")
    candidates = tuple(
        _catalog_candidate(item)
        for item in _mapping_list(value.get("catalog_candidates"), "catalog_candidates", 100)
    )
    candidate_keys = {(item.object_kind, item.stable_object_id) for item in candidates}
    if len(candidate_keys) != len(candidates):
        raise PublicProjectWorkProgressModelError("progress_catalog_candidate_duplicate")
    clarifications = tuple(
        _pending_clarification(item)
        for item in _mapping_list(
            value.get("pending_clarifications"), "pending_clarifications", 20
        )
    )
    return BackgroundSnapshot(
        status="ready",
        project=project,
        participation=participation,
        attention_items=attention,
        catalog_candidates=candidates,
        pending_clarifications=clarifications,
        reason="",
    )


def safe_relative_document_path(value: str) -> str:
    normalized = str(value or "").strip().replace("\\", "/")
    if (
        not normalized
        or normalized.startswith("/")
        or normalized.casefold().startswith("file:")
        or re.match(r"^[A-Za-z]:", normalized)
    ):
        return ""
    path = PurePosixPath(normalized)
    if path.is_absolute() or any(part in {"", ".", ".."} for part in path.parts):
        return ""
    if path.suffix.casefold() not in SUPPORTED_DOCUMENT_SUFFIXES:
        return ""
    return path.as_posix()


def snapshot_policy_epoch(snapshot: BackgroundSnapshot) -> str:
    if not snapshot.ready or snapshot.project is None:
        raise PublicProjectWorkProgressModelError("progress_ready_snapshot_required")
    project = snapshot.project
    material = f"{project.project_id}:{project.governed_scope_ref}"
    return sha256_text(material)


def _project_authority(
    value: Any,
    catalog_pointer: Mapping[str, Any],
) -> ProjectAuthority:
    if not isinstance(value, Mapping):
        raise PublicProjectWorkProgressModelError("progress_project_authority_required")
    fields = {
        "project_id",
        "governed_scope_ref",
        "acl_version",
        "lifecycle_epoch",
        "role",
    }
    _require_exact_fields(value, fields, "progress_project_authority")
    role = _string(value, "role")
    if role not in PROJECT_ROLES:
        raise PublicProjectWorkProgressModelError("progress_project_role_invalid")
    project_id = _required_text(value.get("project_id"), 192)
    scope_ref = _required_text(value.get("governed_scope_ref"), 512)
    acl_version = _positive_int(value, "acl_version")
    lifecycle_epoch = _positive_int(value, "lifecycle_epoch")
    if (
        catalog_pointer["governed_scope_ref"] != scope_ref
        or int(catalog_pointer["acl_version"]) != acl_version
        or int(catalog_pointer["lifecycle_epoch"]) != lifecycle_epoch
    ):
        raise PublicProjectWorkProgressModelError(
            "progress_catalog_pointer_authority_mismatch"
        )
    return ProjectAuthority(
        project_id=project_id,
        governed_scope_ref=scope_ref,
        acl_version=acl_version,
        lifecycle_epoch=lifecycle_epoch,
        catalog_revision=int(catalog_pointer["catalog_revision"]),
        role=role,
    )


def _participation_grant(value: Any, project_id: str) -> ParticipationGrant:
    if not isinstance(value, Mapping):
        raise PublicProjectWorkProgressModelError("progress_participation_required")
    fields = {
        "project_id",
        "principal_user_id",
        "participation_mode",
        "allowed_attention_modes",
        "grant_revision",
        "background_enabled",
        "scope_binding_current",
    }
    _require_exact_fields(value, fields, "progress_participation")
    mode = _string(value, "participation_mode")
    if mode not in {"disabled", "explicit_only", "background_contribution"}:
        raise PublicProjectWorkProgressModelError("progress_participation_mode_invalid")
    modes = _string_tuple(value.get("allowed_attention_modes"), "allowed_attention_modes", 2)
    if not set(modes).issubset(ATTENTION_MODES):
        raise PublicProjectWorkProgressModelError("progress_participation_attention_mode_invalid")
    if mode != "background_contribution" and modes:
        raise PublicProjectWorkProgressModelError("progress_participation_modes_forbidden")
    if mode == "background_contribution" and not modes:
        raise PublicProjectWorkProgressModelError("progress_participation_modes_required")
    if _string(value, "project_id") != project_id:
        raise PublicProjectWorkProgressModelError(
            "progress_participation_project_mismatch"
        )
    principal_user_id = _required_text(value.get("principal_user_id"), 192)
    background_enabled = value.get("background_enabled")
    scope_current = value.get("scope_binding_current")
    if not isinstance(background_enabled, bool) or not isinstance(scope_current, bool):
        raise PublicProjectWorkProgressModelError("progress_participation_boolean_required")
    if background_enabled != (
        mode == "background_contribution" and scope_current
    ):
        raise PublicProjectWorkProgressModelError(
            "progress_background_participation_state_invalid"
        )
    return ParticipationGrant(
        project_id=project_id,
        principal_user_id=principal_user_id,
        participation_mode=mode,
        allowed_attention_modes=tuple(sorted(modes)),
        grant_revision=_nonnegative_int(value, "grant_revision"),
        background_enabled=background_enabled,
        scope_binding_current=scope_current,
    )


def _catalog_candidate(value: Mapping[str, Any]) -> CatalogObjectCandidate:
    fields = {
        "object_kind",
        "workstream_id",
        "feature_id",
        "work_package_id",
        "title",
        "aliases",
        "goal_and_boundary",
        "business_lifecycle",
        "participant_roles",
        "planned_stage_ids",
    }
    _require_exact_fields(value, fields, "progress_catalog_candidate")
    kind = _string(value, "object_kind")
    workstream_id = _bounded_text(value.get("workstream_id", ""), 192)
    feature_id = _bounded_text(value.get("feature_id", ""), 192)
    work_package_id = _bounded_text(value.get("work_package_id", ""), 192)
    valid = (
        (kind == "workstream" and workstream_id and not feature_id and not work_package_id)
        or (kind == "feature" and feature_id and not work_package_id)
        or (kind == "work_package" and feature_id and work_package_id)
    )
    if not valid:
        raise PublicProjectWorkProgressModelError("progress_catalog_candidate_identity_invalid")
    return CatalogObjectCandidate(
        object_kind=kind,
        workstream_id=workstream_id,
        feature_id=feature_id,
        work_package_id=work_package_id,
        title=_required_text(value.get("title"), 1000),
        aliases=_string_tuple(value.get("aliases"), "aliases", 32),
        goal_and_boundary=_bounded_text(value.get("goal_and_boundary", ""), 4000),
        business_lifecycle=_business_lifecycle(value),
        participant_roles=_catalog_participant_roles(
            value.get("participant_roles"),
            object_kind=kind,
        ),
        planned_stage_ids=_string_tuple(value.get("planned_stage_ids"), "planned_stage_ids", 64),
    )


def _attention_item(value: Mapping[str, Any], project: ProjectAuthority) -> AttentionItem:
    fields = {
        "project_id",
        "workstream_id",
        "feature_id",
        "work_package_id",
        "title",
        "roles",
        "attention_state",
        "attention_modes",
        "business_lifecycle",
        "aliases",
        "catalog_revision",
        "planned_stage_ids",
        "bound_document_refs",
        "target_selector",
    }
    _require_exact_fields(value, fields, "progress_attention_item")
    if _string(value, "project_id") != project.project_id:
        raise PublicProjectWorkProgressModelError(
            "progress_attention_project_mismatch"
        )
    if _nonnegative_int(value, "catalog_revision") != project.catalog_revision:
        raise PublicProjectWorkProgressModelError(
            "progress_attention_catalog_mismatch"
        )
    state = _string(value, "attention_state")
    if state not in ATTENTION_STATES:
        raise PublicProjectWorkProgressModelError("progress_attention_state_invalid")
    lifecycle = _business_lifecycle(value)
    if (
        lifecycle in TERMINAL_BUSINESS_LIFECYCLES
        and state != "cold"
    ) or (lifecycle == "paused" and state == "hot"):
        raise PublicProjectWorkProgressModelError(
            "progress_attention_lifecycle_state_mismatch"
        )
    modes = _string_tuple(value.get("attention_modes"), "attention_modes", 3)
    if not set(modes).issubset(ATTENTION_MODES):
        raise PublicProjectWorkProgressModelError("progress_attention_mode_invalid")
    selector = validate_public_project_work_target_selector(
        _mapping(value.get("target_selector"), "target_selector")
    )
    if (
        selector["project_id"] != project.project_id
        or selector["governed_scope_ref"] != project.governed_scope_ref
        or int(selector["acl_version"]) != project.acl_version
        or int(selector["lifecycle_epoch"]) != project.lifecycle_epoch
        or int(selector["catalog_revision"]) != project.catalog_revision
        or selector["feature_id"] != str(value.get("feature_id", ""))
        or selector["work_package_id"] != str(value.get("work_package_id", ""))
    ):
        raise PublicProjectWorkProgressModelError("progress_attention_selector_mismatch")
    roles = _string_tuple(value.get("roles"), "roles", 16)
    if not roles or not set(roles).issubset(CONTRIBUTOR_ROLES):
        raise PublicProjectWorkProgressModelError("progress_attention_roles_invalid")
    documents = tuple(
        _bound_document_ref(item)
        for item in _mapping_list(
            value.get("bound_document_refs"),
            "bound_document_refs",
            64,
        )
    )
    if len({item.relative_path for item in documents}) != len(documents):
        raise PublicProjectWorkProgressModelError(
            "progress_bound_document_ref_duplicate"
        )
    return AttentionItem(
        workstream_id=_bounded_text(value.get("workstream_id", ""), 192),
        feature_id=_required_text(value.get("feature_id"), 192),
        work_package_id=_required_text(value.get("work_package_id"), 192),
        title=_required_text(value.get("title"), 1000),
        attention_state=state,
        attention_modes=tuple(sorted(modes)),
        business_lifecycle=lifecycle,
        participant_roles=roles,
        aliases=_string_tuple(value.get("aliases"), "aliases", 32),
        planned_stage_ids=_string_tuple(value.get("planned_stage_ids"), "planned_stage_ids", 64),
        bound_document_refs=documents,
        target_selector=selector,
    )


def _bound_document_ref(
    value: Mapping[str, Any],
) -> BoundDocumentRef:
    _require_exact_fields(
        value,
        {
            "document_ref",
            "document_revision",
            "content_hash",
            "document_role",
        },
        "progress_bound_document_ref",
    )
    document_ref = _required_text(value.get("document_ref"), 512)
    document_revision = _required_text(value.get("document_revision"), 512)
    content_hash = _required_text(value.get("content_hash"), 80)
    document_role = _required_text(value.get("document_role"), 128)
    if _SHA256.fullmatch(content_hash) is None:
        raise PublicProjectWorkProgressModelError(
            "progress_bound_document_hash_invalid"
        )
    relative_path = safe_relative_document_path(document_ref)
    if not relative_path:
        raise PublicProjectWorkProgressModelError(
            "progress_bound_document_ref_invalid"
        )
    return BoundDocumentRef(
        relative_path=relative_path,
        document_revision=document_revision,
        content_hash=content_hash,
        document_role=document_role,
    )


def _catalog_participant_roles(
    value: Any,
    *,
    object_kind: str,
) -> dict[str, tuple[str, ...]]:
    roles = _mapping(value, "participant_roles")
    expected = set(_CATALOG_PARTICIPANT_ROLE_FIELDS[object_kind])
    _require_exact_fields(roles, expected, "progress_catalog_participant_roles")
    return {
        role: _string_tuple(roles[role], f"participant_roles.{role}", 100)
        for role in sorted(expected)
    }


def _pending_clarification(value: Mapping[str, Any]) -> dict[str, Any]:
    fields = {
        "clarification_id",
        "target",
        "question",
        "source_proposal_id",
        "expires_at",
        "updated_at",
    }
    _require_exact_fields(value, fields, "progress_pending_clarification")
    target = _mapping(value.get("target"), "clarification_target")
    return {
        "clarification_id": _required_text(value.get("clarification_id"), 192),
        "target_ref": sha256_text(
            json.dumps(
                target,
                ensure_ascii=False,
                sort_keys=True,
                separators=(",", ":"),
            )
        ),
        "missing_fact": _required_text(value.get("question"), 4000),
        "expires_at": _bounded_text(value.get("expires_at", ""), 128),
    }


def _business_lifecycle(value: Mapping[str, Any]) -> str:
    lifecycle = _bounded_text(value.get("business_lifecycle", "active"), 64)
    if lifecycle not in CATALOG_BUSINESS_LIFECYCLES:
        raise PublicProjectWorkProgressModelError(
            "progress_business_lifecycle_invalid"
        )
    return lifecycle


def _catalog_pointer(value: Any) -> dict[str, Any]:
    pointer = _mapping(value, "catalog_pointer")
    fields = {
        "catalog_revision",
        "governed_scope_ref",
        "acl_version",
        "lifecycle_epoch",
    }
    _require_exact_fields(pointer, fields, "progress_catalog_pointer")
    return {
        "catalog_revision": _nonnegative_int(pointer, "catalog_revision"),
        "governed_scope_ref": _required_text(
            pointer.get("governed_scope_ref"), 512
        ),
        "acl_version": _positive_int(pointer, "acl_version"),
        "lifecycle_epoch": _positive_int(pointer, "lifecycle_epoch"),
    }


def _mapping(value: Any, label: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise PublicProjectWorkProgressModelError(f"{label}_mapping_required")
    return value


def _mapping_list(value: Any, label: str, limit: int) -> list[Mapping[str, Any]]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise PublicProjectWorkProgressModelError(f"{label}_array_required")
    if len(value) > limit:
        raise PublicProjectWorkProgressModelError(f"{label}_too_many_items")
    result: list[Mapping[str, Any]] = []
    for item in value:
        if not isinstance(item, Mapping):
            raise PublicProjectWorkProgressModelError(f"{label}_item_invalid")
        result.append(item)
    return result


def _require_exact_fields(value: Mapping[str, Any], expected: set[str], label: str) -> None:
    fields = {str(key) for key in value}
    if fields != expected:
        missing = sorted(expected - fields)
        unknown = sorted(fields - expected)
        reason = []
        if missing:
            reason.append("missing=" + ",".join(missing))
        if unknown:
            reason.append("unknown=" + ",".join(unknown))
        raise PublicProjectWorkProgressModelError(
            f"{label}_fields_invalid:" + ";".join(reason)
        )


def _string(value: Mapping[str, Any], field_name: str) -> str:
    item = value.get(field_name)
    if not isinstance(item, str):
        raise PublicProjectWorkProgressModelError(f"progress_{field_name}_string_required")
    return item.strip()


def _required_text(value: Any, maximum: int) -> str:
    result = _bounded_text(value, maximum)
    if not result:
        raise PublicProjectWorkProgressModelError("progress_nonempty_text_required")
    return result


def _bounded_text(value: Any, maximum: int) -> str:
    if not isinstance(value, str):
        raise PublicProjectWorkProgressModelError("progress_text_required")
    result = value.strip()
    if len(result.encode("utf-8")) > maximum:
        raise PublicProjectWorkProgressModelError("progress_text_too_large")
    return result


def _string_tuple(value: Any, label: str, limit: int) -> tuple[str, ...]:
    if not isinstance(value, Sequence) or isinstance(value, (str, bytes, bytearray)):
        raise PublicProjectWorkProgressModelError(f"progress_{label}_array_required")
    if len(value) > limit:
        raise PublicProjectWorkProgressModelError(f"progress_{label}_too_many_items")
    result: list[str] = []
    for item in value:
        if not isinstance(item, str) or not item.strip():
            raise PublicProjectWorkProgressModelError(f"progress_{label}_item_invalid")
        normalized = item.strip()
        if normalized in result:
            raise PublicProjectWorkProgressModelError(f"progress_{label}_duplicate")
        result.append(normalized)
    return tuple(result)


def _positive_int(value: Mapping[str, Any], field_name: str) -> int:
    result = value.get(field_name)
    if isinstance(result, bool) or not isinstance(result, int) or result < 1:
        raise PublicProjectWorkProgressModelError(f"progress_{field_name}_positive_required")
    return result


def _nonnegative_int(value: Mapping[str, Any], field_name: str) -> int:
    result = value.get(field_name)
    if isinstance(result, bool) or not isinstance(result, int) or result < 0:
        raise PublicProjectWorkProgressModelError(f"progress_{field_name}_nonnegative_required")
    return result


__all__ = [
    "ATTENTION_STATES",
    "BACKGROUND_SNAPSHOT_SCHEMA",
    "BackgroundSnapshot",
    "BoundDocumentRef",
    "CatalogObjectCandidate",
    "FINAL_SUBSCRIPTIONS",
    "PROGRESS_EFFECT_SCHEMA",
    "PROGRESS_OUTBOX_SCHEMA",
    "PUBLIC_PROJECT_WORK_ROUTE_SCOPE",
    "ParticipationGrant",
    "ProjectAuthority",
    "PublicProjectWorkProgressModelError",
    "SUPPORTED_DOCUMENT_SUFFIXES",
    "TERMINAL_BUSINESS_LIFECYCLES",
    "AttentionItem",
    "coerce_background_snapshot",
    "safe_relative_document_path",
    "snapshot_policy_epoch",
]
