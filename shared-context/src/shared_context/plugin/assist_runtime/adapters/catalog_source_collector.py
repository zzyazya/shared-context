from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Protocol, Sequence

from shared_context.contracts.utils import now_iso, sha256_text, stable_id

from ..composer.contracts import AuthorizedSourceHandle, canonical_json
from .catalog_composer_local_authority import (
    DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS,
    SQLiteComposerSourceAuthority,
    SealedSourceAttribution,
)
from .catalog_composer_sources import (
    SidecarAuthorizedSourceHandleIssuer,
    SidecarPrincipalContext,
    load_project_context,
)


WORK_CATALOG_SOURCE_COLLECTION_SCHEMA = (
    "assist_work_catalog_source_collection.v1"
)
WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA = (
    "assist_work_catalog_source_collection_result.v1"
)
AGENT_CURRENT_TURN_DECLARATION_SCHEMA = (
    "assist_agent_current_turn_declaration.v1"
)

MAX_CURRENT_TURN_DECLARATION_BYTES = 64 * 1024
MAX_DECLARATION_ITEMS = 32
MAX_DECLARATION_ITEM_CHARS = 2_000
MAX_CONVERSATION_PROJECTIONS = 4
MAX_ARTIFACT_VIEWS = 16
SOURCE_COLLECTION_MAINTENANCE_LIMIT = 256

_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,191}$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")
_CURRENT_TURN_FIELDS = frozenset(
    {
        "declaration_schema",
        "task_goal",
        "reported_requirements",
        "reported_constraints",
        "reported_deliverables",
        "reported_assignments",
        "reported_acceptance_conditions",
        "uncertainties",
    }
)
_CURRENT_TURN_LIST_FIELDS = (
    "reported_requirements",
    "reported_constraints",
    "reported_deliverables",
    "reported_assignments",
    "reported_acceptance_conditions",
    "uncertainties",
)
_FORBIDDEN_INPUT_KEYS = frozenset(
    {
        "authority",
        "authorityclass",
        "authorizationbasis",
        "actorattributionbasis",
        "actoruserid",
        "principal",
        "principalfingerprint",
        "locator",
        "path",
        "rawpath",
        "absolutepath",
        "localabsolutepath",
        "workspacepath",
        "filesystempath",
        "filepath",
        "sourcepath",
        "transcript",
        "transcriptpath",
        "chat",
        "chattext",
        "chatsummary",
        "conversationsummary",
        "resourceid",
        "exactselector",
    }
)


class WorkCatalogSourceCollectorError(RuntimeError):
    pass


class ConversationProjectionPort(Protocol):
    def composer_projection_candidates(
        self,
        *,
        owner_user_id: str,
        workspace_id: str,
        origin_window_id_hash: str = "",
        limit: int = 4,
        now_epoch: int | None = None,
    ) -> list[dict[str, Any]]: ...


class SourceCollectorSidecarPort(Protocol):
    state: Any
    conversation_runtime: ConversationProjectionPort

    def get_public_project_work_context(self, **kwargs: Any) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class WorkCatalogSourceCollectionRequest:
    request_id: str
    workspace_id: str
    project_id: str
    current_turn_source: dict[str, Any]
    include_conversation_projections: bool
    origin_window_id_hash: str
    artifact_views: tuple[dict[str, Any], ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": WORK_CATALOG_SOURCE_COLLECTION_SCHEMA,
            "request_id": self.request_id,
            "workspace_ref": {
                "workspace_id": self.workspace_id,
                "project_id": self.project_id,
            },
            "current_turn_source": dict(self.current_turn_source),
            "include_conversation_projections": (
                self.include_conversation_projections
            ),
            "origin_window_id_hash": self.origin_window_id_hash,
            "artifact_views": [
                {
                    "local_artifact_view_id": str(
                        item["local_artifact_view_id"]
                    ),
                    "allowed_ranges": [
                        dict(source_range)
                        for source_range in item["allowed_ranges"]
                    ],
                }
                for item in self.artifact_views
            ],
        }

    @property
    def payload_hash(self) -> str:
        return sha256_text(canonical_json(self.to_dict()))

    @classmethod
    def from_payload(
        cls, value: Mapping[str, Any]
    ) -> "WorkCatalogSourceCollectionRequest":
        payload = _closed_mapping(
            value,
            required={
                "schema",
                "request_id",
                "workspace_ref",
                "current_turn_source",
                "include_conversation_projections",
                "artifact_views",
            },
            optional={"origin_window_id_hash"},
            label="assist_source_collection",
        )
        if payload["schema"] != WORK_CATALOG_SOURCE_COLLECTION_SCHEMA:
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_schema_invalid"
            )
        request_id = _safe_id(
            payload["request_id"], "assist_source_collection_request_id"
        )
        workspace_ref = _closed_mapping(
            payload["workspace_ref"],
            required={"workspace_id", "project_id"},
            label="assist_source_collection_workspace_ref",
        )
        workspace_id = _binding(
            workspace_ref["workspace_id"],
            "assist_source_collection_workspace_id",
        )
        project_id = _binding(
            workspace_ref["project_id"],
            "assist_source_collection_project_id",
        )
        current_turn_source = _current_turn_declaration(
            payload["current_turn_source"]
        )
        include_conversation = payload["include_conversation_projections"]
        if not isinstance(include_conversation, bool):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_conversation_flag_boolean_required"
            )
        origin_window_id_hash = _optional_digest(
            payload.get("origin_window_id_hash", ""),
            "assist_source_collection_origin_window_id_hash",
        )
        if origin_window_id_hash and not include_conversation:
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_window_filter_without_conversation"
            )
        artifact_views = _artifact_view_requests(payload["artifact_views"])
        _assert_no_forbidden_input_keys(payload)
        return cls(
            request_id=request_id,
            workspace_id=workspace_id,
            project_id=project_id,
            current_turn_source=current_turn_source,
            include_conversation_projections=include_conversation,
            origin_window_id_hash=origin_window_id_hash,
            artifact_views=artifact_views,
        )


class WorkCatalogSourceCollector:
    """Issue Composer handles from three closed, locally authorized sources.

    This is the only MCP-facing production collector.  It never accepts a
    locator, a central resource id, an Exact Selector, arbitrary conversation
    text, or caller-authored authority.  Current-turn attribution is fixed to
    an Agent report; Conversation content comes only from the governance
    runtime's already materialized safe projection; Artifact authority is
    fully re-derived by ``SidecarAuthorizedSourceHandleIssuer``.
    """

    def __init__(
        self,
        sidecar: SourceCollectorSidecarPort,
        *,
        source_authority: SQLiteComposerSourceAuthority,
        artifact_issuer: SidecarAuthorizedSourceHandleIssuer,
        clock: Callable[[], str] = now_iso,
        epoch_clock: Callable[[], int] | None = None,
        handle_ttl_seconds: int = DEFAULT_EXTERNAL_HANDLE_TTL_SECONDS,
    ) -> None:
        if not isinstance(source_authority, SQLiteComposerSourceAuthority):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_authority_required"
            )
        if (
            isinstance(handle_ttl_seconds, bool)
            or not isinstance(handle_ttl_seconds, int)
            or handle_ttl_seconds < 1
        ):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_ttl_invalid"
            )
        self._sidecar = sidecar
        self._source_authority = source_authority
        self._artifact_issuer = artifact_issuer
        self._clock = clock
        self._epoch_clock = epoch_clock or (lambda: int(time.time()))
        self._handle_ttl_seconds = handle_ttl_seconds

    def collect(self, payload: Mapping[str, Any]) -> dict[str, Any]:
        request = WorkCatalogSourceCollectionRequest.from_payload(payload)
        current_epoch = _epoch(self._epoch_clock())
        if (
            not _declaration_has_content(request.current_turn_source)
            and not request.include_conversation_projections
            and not request.artifact_views
        ):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_source_required"
            )

        # This call also proves that the workspace is enabled, the requested
        # project is its current unique binding, and the authenticated local
        # principal retains read access.  The MCP input never contains a path.
        initial_principal = SidecarPrincipalContext.load(self._sidecar)
        _, principal, _ = load_project_context(
            self._sidecar,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            principal_fingerprint=initial_principal.fingerprint,
        )
        replay = self._source_authority.replay_source_collection(
            request_id=request.request_id,
            payload_hash=request.payload_hash,
            principal_fingerprint=principal.fingerprint,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
        )
        if replay is not None:
            return replay
        self._source_authority.prune_expired(
            limit=SOURCE_COLLECTION_MAINTENANCE_LIMIT
        )

        collection_valid_until = (
            current_epoch + self._handle_ttl_seconds
        )
        current_turn_anchors: list[dict[str, Any]] = []
        if _declaration_has_content(request.current_turn_source):
            current_turn_anchors.append(
                self._issue_current_turn(
                    request,
                    principal=principal,
                    current_epoch=current_epoch,
                ).to_dict()
            )

        conversation_slice_handles: list[dict[str, Any]] = []
        if request.include_conversation_projections:
            candidates = self._sidecar.conversation_runtime.composer_projection_candidates(
                owner_user_id=principal.user_id,
                workspace_id=request.workspace_id,
                origin_window_id_hash=request.origin_window_id_hash,
                limit=MAX_CONVERSATION_PROJECTIONS,
                now_epoch=current_epoch,
            )
            for index, candidate in enumerate(candidates):
                source_expiry = candidate.get(
                    "source_retention_expires_at_epoch"
                )
                if (
                    isinstance(source_expiry, int)
                    and not isinstance(source_expiry, bool)
                    and source_expiry > 0
                ):
                    collection_valid_until = min(
                        collection_valid_until, source_expiry
                    )
                conversation_slice_handles.append(
                    self._issue_conversation_projection(
                        request,
                        candidate=candidate,
                        index=index,
                        principal=principal,
                        current_epoch=current_epoch,
                    ).to_dict()
                )

        artifact_view_handles = [
            self._artifact_issuer.issue_artifact_view(
                workspace_id=request.workspace_id,
                project_id=request.project_id,
                artifact_view_id=str(item["local_artifact_view_id"]),
                allowed_ranges=list(item["allowed_ranges"]),
            ).to_dict()
            for item in request.artifact_views
        ]
        if not (
            current_turn_anchors
            or conversation_slice_handles
            or artifact_view_handles
        ):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_source_required"
            )

        result = {
            "schema": WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA,
            "status": "ok",
            "workspace_ref": {
                "workspace_id": request.workspace_id,
                "project_id": request.project_id,
            },
            "current_turn_anchors": current_turn_anchors,
            "conversation_slice_handles": conversation_slice_handles,
            "artifact_view_handles": artifact_view_handles,
            "boundaries": [
                "handles_are_composer_only",
                "no_locator_or_raw_chat_accepted",
                "current_turn_is_agent_report_not_host_attestation",
                "catalog_not_modified",
            ],
        }
        return self._source_authority.record_source_collection(
            request_id=request.request_id,
            payload_hash=request.payload_hash,
            principal_fingerprint=principal.fingerprint,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            result=result,
            valid_until_epoch=collection_valid_until,
        )

    def _issue_current_turn(
        self,
        request: WorkCatalogSourceCollectionRequest,
        *,
        principal: SidecarPrincipalContext,
        current_epoch: int,
    ) -> AuthorizedSourceHandle:
        declaration = request.current_turn_source
        declaration_digest = sha256_text(canonical_json(declaration))
        return self._source_authority.issue_current_turn_anchor(
            request_id=stable_id(
                "collect_current", request.request_id
            ),
            content=declaration,
            principal_fingerprint=principal.fingerprint,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            request_ref=stable_id(
                "agent_request", request.request_id
            ),
            anchor_ref=stable_id(
                "agent_anchor", declaration_digest
            ),
            # The authority contract uses this opaque fence field for both
            # Host and Agent declarations.  Its derived value does not claim
            # that a Host attested the content.
            host_event_nonce=stable_id(
                "agent_declaration_nonce",
                request.request_id + ":" + declaration_digest,
            ),
            turn_generation=1,
            authorization_basis="agent_declared_user_input",
            attribution=SealedSourceAttribution(
                actor_attribution_basis="agent_report",
                actor_user_id="",
                authority_class="agent_report",
                route_scope="current_turn",
                observed_at=self._clock(),
            ),
            expires_at_epoch=current_epoch + self._handle_ttl_seconds,
        )

    def _issue_conversation_projection(
        self,
        request: WorkCatalogSourceCollectionRequest,
        *,
        candidate: Mapping[str, Any],
        index: int,
        principal: SidecarPrincipalContext,
        current_epoch: int,
    ) -> AuthorizedSourceHandle:
        value = _closed_mapping(
            candidate,
            required={
                "route_scope",
                "observed_at",
                "version_fence",
                "content",
                "source_retention_expires_at_epoch",
            },
            label="assist_source_collection_conversation_candidate",
        )
        route_scope = _bounded_text(
            value["route_scope"],
            "assist_source_collection_conversation_route_scope",
            192,
        )
        observed_at = _bounded_text(
            value["observed_at"],
            "assist_source_collection_conversation_observed_at",
            128,
        )
        if not isinstance(value["version_fence"], Mapping):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_conversation_fence_mapping_required"
            )
        if not isinstance(value["content"], Mapping):
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_conversation_content_mapping_required"
            )
        source_expiry = _nonnegative_integer(
            value["source_retention_expires_at_epoch"],
            "assist_source_collection_conversation_retention",
        )
        expiry = current_epoch + self._handle_ttl_seconds
        content = json.loads(canonical_json(value["content"]))
        if source_expiry:
            if source_expiry <= current_epoch:
                raise WorkCatalogSourceCollectorError(
                    "assist_source_collection_conversation_expired"
                )
            expiry = min(expiry, source_expiry)
        else:
            # Conversation Runtime uses zero for a projection whose source
            # has no earlier retention deadline.  The sealed handle still has
            # this collector's short TTL; omit the zero marker because the
            # authority accepts only positive upstream deadlines.
            content.pop("retention_expires_at_epoch", None)

        projection_digest = str(
            value["version_fence"].get("projection_digest", "")
        )
        if _DIGEST.fullmatch(projection_digest) is None:
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_projection_digest_invalid"
            )
        return self._source_authority.issue_conversation_slice(
            request_id=stable_id(
                "collect_conversation",
                request.request_id
                + ":"
                + str(index)
                + ":"
                + projection_digest,
            ),
            content=content,
            principal_fingerprint=principal.fingerprint,
            workspace_id=request.workspace_id,
            project_id=request.project_id,
            version_fence=dict(value["version_fence"]),
            attribution=SealedSourceAttribution(
                actor_attribution_basis="unattributed_supporting",
                actor_user_id="",
                authority_class="supporting_only",
                route_scope=route_scope,
                observed_at=observed_at,
            ),
            expires_at_epoch=expiry,
        )


def _current_turn_declaration(value: Any) -> dict[str, Any]:
    declaration = _closed_mapping(
        value,
        required=set(_CURRENT_TURN_FIELDS),
        label="assist_source_collection_current_turn_source",
    )
    if declaration["declaration_schema"] != (
        AGENT_CURRENT_TURN_DECLARATION_SCHEMA
    ):
        raise WorkCatalogSourceCollectorError(
            "assist_source_collection_declaration_schema_invalid"
        )
    result: dict[str, Any] = {
        "declaration_schema": AGENT_CURRENT_TURN_DECLARATION_SCHEMA,
        "task_goal": _bounded_text(
            declaration["task_goal"],
            "assist_source_collection_task_goal",
            4_000,
            allow_empty=True,
        ),
    }
    for field in _CURRENT_TURN_LIST_FIELDS:
        result[field] = _bounded_string_array(
            declaration[field],
            "assist_source_collection_" + field,
        )
    if len(canonical_json(result).encode("utf-8")) > (
        MAX_CURRENT_TURN_DECLARATION_BYTES
    ):
        raise WorkCatalogSourceCollectorError(
            "assist_source_collection_declaration_too_large"
        )
    return result


def _declaration_has_content(value: Mapping[str, Any]) -> bool:
    return bool(str(value.get("task_goal", "")).strip()) or any(
        bool(value.get(field)) for field in _CURRENT_TURN_LIST_FIELDS
    )


def _artifact_view_requests(value: Any) -> tuple[dict[str, Any], ...]:
    values = _array(
        value,
        "assist_source_collection_artifact_views",
        maximum=MAX_ARTIFACT_VIEWS,
    )
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for raw in values:
        item = _closed_mapping(
            raw,
            required={"local_artifact_view_id", "allowed_ranges"},
            label="assist_source_collection_artifact_view",
        )
        view_id = _safe_id(
            item["local_artifact_view_id"],
            "assist_source_collection_artifact_view_id",
        )
        if view_id in seen:
            raise WorkCatalogSourceCollectorError(
                "assist_source_collection_artifact_view_duplicate"
            )
        seen.add(view_id)
        ranges = _array(
            item["allowed_ranges"],
            "assist_source_collection_artifact_ranges",
            maximum=64,
            minimum=1,
        )
        normalized_ranges: list[dict[str, Any]] = []
        range_keys: set[str] = set()
        for raw_range in ranges:
            source_range = _closed_mapping(
                raw_range,
                required={"range_kind", "range_ref", "start", "end"},
                label="assist_source_collection_artifact_range",
            )
            kind = source_range["range_kind"]
            if kind not in {"full", "line_range"}:
                raise WorkCatalogSourceCollectorError(
                    "assist_source_collection_artifact_range_kind_invalid"
                )
            reference = _bounded_text(
                source_range["range_ref"],
                "assist_source_collection_artifact_range_ref",
                512,
            )
            start = _nonnegative_integer(
                source_range["start"],
                "assist_source_collection_artifact_range_start",
            )
            end = _nonnegative_integer(
                source_range["end"],
                "assist_source_collection_artifact_range_end",
            )
            if kind == "full":
                if reference != "full" or start != 0 or end != 0:
                    raise WorkCatalogSourceCollectorError(
                        "assist_source_collection_artifact_full_range_invalid"
                    )
            elif end <= start:
                raise WorkCatalogSourceCollectorError(
                    "assist_source_collection_artifact_line_range_invalid"
                )
            normalized = {
                "range_kind": kind,
                "range_ref": reference,
                "start": start,
                "end": end,
            }
            range_key = canonical_json(normalized)
            if range_key in range_keys:
                raise WorkCatalogSourceCollectorError(
                    "assist_source_collection_artifact_range_duplicate"
                )
            range_keys.add(range_key)
            normalized_ranges.append(normalized)
        result.append(
            {
                "local_artifact_view_id": view_id,
                "allowed_ranges": tuple(normalized_ranges),
            }
        )
    return tuple(result)


def _assert_no_forbidden_input_keys(value: Any) -> None:
    if isinstance(value, Mapping):
        for key, item in value.items():
            normalized = re.sub(r"[^a-z0-9]", "", str(key).casefold())
            if normalized in _FORBIDDEN_INPUT_KEYS:
                raise WorkCatalogSourceCollectorError(
                    "assist_source_collection_forbidden_input_field"
                )
            _assert_no_forbidden_input_keys(item)
    elif isinstance(value, Sequence) and not isinstance(
        value, (str, bytes, bytearray)
    ):
        for item in value:
            _assert_no_forbidden_input_keys(item)


def _closed_mapping(
    value: Any,
    *,
    required: set[str],
    optional: set[str] | None = None,
    label: str,
) -> Mapping[str, Any]:
    if not isinstance(value, Mapping) or any(
        not isinstance(key, str) for key in value
    ):
        raise WorkCatalogSourceCollectorError(label + "_mapping_required")
    actual = set(value)
    allowed = required | (optional or set())
    if not required.issubset(actual) or not actual.issubset(allowed):
        raise WorkCatalogSourceCollectorError(label + "_fields_invalid")
    return value


def _array(
    value: Any,
    label: str,
    *,
    maximum: int,
    minimum: int = 0,
) -> Sequence[Any]:
    if isinstance(value, (str, bytes, bytearray)) or not isinstance(
        value, Sequence
    ):
        raise WorkCatalogSourceCollectorError(label + "_array_required")
    if not minimum <= len(value) <= maximum:
        raise WorkCatalogSourceCollectorError(label + "_count_invalid")
    return value


def _bounded_string_array(value: Any, label: str) -> list[str]:
    values = _array(
        value,
        label,
        maximum=MAX_DECLARATION_ITEMS,
    )
    result = [
        _bounded_text(item, label + "_item", MAX_DECLARATION_ITEM_CHARS)
        for item in values
    ]
    if len(set(result)) != len(result):
        raise WorkCatalogSourceCollectorError(label + "_duplicate")
    return result


def _bounded_text(
    value: Any,
    label: str,
    maximum: int,
    *,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise WorkCatalogSourceCollectorError(label + "_text_required")
    result = value.strip()
    if (not result and not allow_empty) or len(result) > maximum:
        raise WorkCatalogSourceCollectorError(label + "_invalid")
    return result


def _safe_id(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 192)
    if _SAFE_ID.fullmatch(result) is None:
        raise WorkCatalogSourceCollectorError(label + "_invalid")
    return result


def _binding(value: Any, label: str) -> str:
    result = _bounded_text(value, label, 192)
    lowered = result.casefold()
    if (
        result in {".", ".."}
        or "/" in result
        or "\\" in result
        or re.match(r"^[a-z]:", lowered)
        or lowered.startswith("file:")
    ):
        raise WorkCatalogSourceCollectorError(label + "_opaque_required")
    return result


def _optional_digest(value: Any, label: str) -> str:
    if not isinstance(value, str):
        raise WorkCatalogSourceCollectorError(label + "_text_required")
    result = value.strip()
    if result and _DIGEST.fullmatch(result) is None:
        raise WorkCatalogSourceCollectorError(label + "_invalid")
    return result


def _nonnegative_integer(value: Any, label: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WorkCatalogSourceCollectorError(
            label + "_nonnegative_integer_required"
        )
    return value


def _epoch(value: Any) -> int:
    return _nonnegative_integer(value, "assist_source_collection_epoch")


def source_collection_failure(
    status: str,
    error: Exception,
) -> dict[str, Any]:
    raw = str(error or "").strip()
    if (
        raw
        and len(raw) <= 192
        and all(
            character.islower()
            or character.isdigit()
            or character in "_:.-,"
            for character in raw
        )
    ):
        reason = raw
    else:
        reason = "assist_source_collection_" + status
        if raw:
            reason += ":" + sha256_text(raw).removeprefix("sha256:")[:16]
    return {
        "schema": WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA,
        "status": status,
        "reason": reason,
        "retryable": status == "unavailable",
        "current_turn_anchors": [],
        "conversation_slice_handles": [],
        "artifact_view_handles": [],
        "boundaries": [
            "no_unsealed_source_returned",
            "catalog_not_modified",
        ],
    }


__all__ = [
    "AGENT_CURRENT_TURN_DECLARATION_SCHEMA",
    "WORK_CATALOG_SOURCE_COLLECTION_RESULT_SCHEMA",
    "WORK_CATALOG_SOURCE_COLLECTION_SCHEMA",
    "WorkCatalogSourceCollectionRequest",
    "WorkCatalogSourceCollector",
    "WorkCatalogSourceCollectorError",
    "source_collection_failure",
]
