from __future__ import annotations

import json
import unicodedata
from collections.abc import Mapping, Sequence
from typing import Any

from .selectors import validate_exact_resource_selector
from .utils import sha256_text


DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA = (
    "design_subject_resolution_request.v1"
)
DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA = (
    "design_subject_resolution_response.v1"
)
DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA = (
    "design_subject_resolution_snapshot.v1"
)
DESIGN_SUBJECT_FRONTIER_SCHEMA = "design_subject_frontier.v1"
DESIGN_SUBJECT_FRONTIER_CANDIDATE_SCHEMA = (
    "design_subject_frontier_candidate.v1"
)
DESIGN_SUBJECT_CANDIDATE_AUTHORITY_FENCE_SCHEMA = (
    "design_subject_candidate_authority_fence.v1"
)
DESIGN_IDENTITY_PROJECTION_SCHEMA = "design_identity_projection.v1"
DESIGN_SUBJECT_RESOLUTION_CONTRACT_VERSION = (
    DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA
)
DESIGN_SUBJECT_MAX_COUNT = 16
DESIGN_SUBJECT_MAX_IDENTITY_LENGTH = 512
DESIGN_SUBJECT_MAX_FRONTIER_CANDIDATES = 32
DESIGN_SUBJECT_FRONTIER_STATUSES = frozenset(
    {"unique", "ambiguous", "not_obtained", "partial"}
)


def normalize_design_subject_identity(value: Any) -> str:
    text = " ".join(unicodedata.normalize("NFKC", str(value)).split()).strip()
    if not text:
        raise ValueError("design_subject_identity_required")
    if len(text) > DESIGN_SUBJECT_MAX_IDENTITY_LENGTH:
        raise ValueError("design_subject_identity_too_long")
    return text.casefold()


def normalize_design_governed_aliases(values: Sequence[str]) -> tuple[str, ...]:
    return tuple(sorted({
        " ".join(unicodedata.normalize("NFKC", str(item)).split()).strip()
        for item in values
        if str(item).strip()
    }))


def validate_design_subject_resolution_request(
    value: Mapping[str, Any],
) -> tuple[str, ...]:
    if not isinstance(value, Mapping) or set(value) != {"schema", "subjects"}:
        raise ValueError("design_subject_resolution_request_fields_invalid")
    if value.get("schema") != DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA:
        raise ValueError("design_subject_resolution_request_schema_invalid")
    subjects = value.get("subjects")
    if (
        isinstance(subjects, (str, bytes))
        or not isinstance(subjects, Sequence)
        or not subjects
        or len(subjects) > DESIGN_SUBJECT_MAX_COUNT
    ):
        raise ValueError("design_subject_resolution_subjects_invalid")
    selected: list[str] = []
    normalized: set[str] = set()
    for raw in subjects:
        if not isinstance(raw, str):
            raise ValueError("design_subject_resolution_subject_invalid")
        identity = " ".join(unicodedata.normalize("NFKC", raw).split()).strip()
        key = normalize_design_subject_identity(identity)
        if key in normalized:
            raise ValueError("design_subject_resolution_subject_duplicate")
        normalized.add(key)
        selected.append(identity)
    return tuple(selected)


def _canonical_json(value: Mapping[str, Any]) -> str:
    return json.dumps(
        dict(value),
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def design_subject_snapshot_fence_digest(
    *,
    catalog_version: str,
    permission_version: str,
    index_generation: str,
) -> str:
    return sha256_text(
        _canonical_json(
            {
                "schema": DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA,
                "catalog_version": catalog_version,
                "permission_version": permission_version,
                "index_generation": index_generation,
            }
        )
    )


def design_subject_frontier_digest(
    frontier: Mapping[str, Any],
) -> str:
    material = {
        str(key): value
        for key, value in frontier.items()
        if str(key) != "frontier_digest"
    }
    return sha256_text(_canonical_json(material))


def _design_identity_material(
    *,
    governed_scope_ref: str,
    canonical_object_key: str,
    canonical_name: str,
    governed_aliases: Sequence[str],
) -> dict[str, Any]:
    return {
        "canonical_object_key": canonical_object_key,
        "canonical_name": canonical_name,
        "governed_aliases": sorted(set(governed_aliases)),
        "governed_scope_ref": governed_scope_ref,
    }


def build_design_subject_frontier_candidate(
    *,
    resource_id: str,
    resource_kind: str,
    exact_selector: Mapping[str, Any],
    governed_scope_ref: str,
    canonical_object_key: str,
    canonical_name: str,
    governed_aliases: Sequence[str],
    snapshot_fence_digest: str,
) -> dict[str, Any]:
    selector = validate_exact_resource_selector(
        exact_selector,
        expected_resource_id=resource_id,
    )
    aliases = normalize_design_governed_aliases(governed_aliases)
    identity_material = _design_identity_material(
        governed_scope_ref=governed_scope_ref,
        canonical_object_key=canonical_object_key,
        canonical_name=canonical_name,
        governed_aliases=aliases,
    )
    identity_digest = sha256_text(_canonical_json(identity_material))
    exact_selector_digest = sha256_text(_canonical_json(selector))
    projection = {
        "schema": DESIGN_IDENTITY_PROJECTION_SCHEMA,
        "authority_basis": "exact_selected_governed_manifest",
        "resource_id": resource_id,
        "resource_kind": resource_kind,
        **identity_material,
        "identity_digest": identity_digest,
        "exact_selector_digest": exact_selector_digest,
    }
    fence_material = {
        "schema": DESIGN_SUBJECT_CANDIDATE_AUTHORITY_FENCE_SCHEMA,
        "snapshot_fence_digest": snapshot_fence_digest,
        "identity_digest": identity_digest,
        "exact_selector_digest": exact_selector_digest,
    }
    authority_fence = {
        **fence_material,
        "fence_digest": sha256_text(_canonical_json(fence_material)),
    }
    return {
        "schema": DESIGN_SUBJECT_FRONTIER_CANDIDATE_SCHEMA,
        "resource_id": resource_id,
        "resource_kind": resource_kind,
        "exact_selector": selector,
        "identity_projection": projection,
        "authority_fence": authority_fence,
    }


def design_subject_unavailable_response(
    subjects: Sequence[str],
    *,
    reason: str,
    retryable: bool,
) -> dict[str, Any]:
    selected = tuple(
        " ".join(unicodedata.normalize("NFKC", str(item)).split()).strip()
        for item in subjects
    )
    if not selected or any(not item for item in selected):
        raise ValueError("design_subject_resolution_subjects_invalid")
    boundary = reason.strip() or "design_subject_resolution_unavailable"
    snapshot = {
        "schema": DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA,
        "catalog_version": "unavailable",
        "permission_version": "unavailable",
        "index_generation": "unavailable",
        "fence_digest": design_subject_snapshot_fence_digest(
            catalog_version="unavailable",
            permission_version="unavailable",
            index_generation="unavailable",
        ),
    }
    frontiers: list[dict[str, Any]] = []
    for identity_value in selected:
        frontier = {
            "schema": DESIGN_SUBJECT_FRONTIER_SCHEMA,
            "identity_value": identity_value,
            "normalized_identity": normalize_design_subject_identity(
                identity_value
            ),
            "status": "partial",
            "coverage_complete": False,
            "canonical_object": {},
            "candidates": [],
            "reasons": [boundary[:256]],
            "snapshot_fence_digest": snapshot["fence_digest"],
            "frontier_digest": "",
        }
        frontier["frontier_digest"] = design_subject_frontier_digest(frontier)
        frontiers.append(frontier)
    return validate_design_subject_resolution_response(
        {
            "schema": DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA,
            "status": "partial",
            "reason": boundary,
            "retryable": bool(retryable),
            "snapshot": snapshot,
            "frontiers": frontiers,
        },
        expected_subjects=selected,
    )


def _validate_snapshot(value: Any) -> dict[str, str]:
    if not isinstance(value, Mapping) or set(value) != {
        "schema",
        "catalog_version",
        "permission_version",
        "index_generation",
        "fence_digest",
    }:
        raise ValueError("design_subject_resolution_snapshot_fields_invalid")
    snapshot = {str(key): str(item) for key, item in value.items()}
    if (
        snapshot["schema"] != DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA
        or not snapshot["catalog_version"]
        or not snapshot["permission_version"]
        or not snapshot["index_generation"]
        or snapshot["fence_digest"]
        != design_subject_snapshot_fence_digest(
            catalog_version=snapshot["catalog_version"],
            permission_version=snapshot["permission_version"],
            index_generation=snapshot["index_generation"],
        )
    ):
        raise ValueError("design_subject_resolution_snapshot_invalid")
    return snapshot


def _validate_candidate(
    value: Any,
    *,
    snapshot_fence_digest: str,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {
        "schema",
        "resource_id",
        "resource_kind",
        "exact_selector",
        "identity_projection",
        "authority_fence",
    }:
        raise ValueError("design_subject_frontier_candidate_fields_invalid")
    resource_id = str(value.get("resource_id", "")).strip()
    resource_kind = str(value.get("resource_kind", "")).strip()
    if (
        value.get("schema") != DESIGN_SUBJECT_FRONTIER_CANDIDATE_SCHEMA
        or not resource_id
        or resource_kind not in {"design_artifact", "design_evolution"}
    ):
        raise ValueError("design_subject_frontier_candidate_invalid")
    selector = validate_exact_resource_selector(
        value.get("exact_selector"),
        expected_resource_id=resource_id,
    )
    projection = value.get("identity_projection")
    if not isinstance(projection, Mapping) or set(projection) != {
        "schema",
        "authority_basis",
        "resource_id",
        "resource_kind",
        "canonical_object_key",
        "canonical_name",
        "governed_aliases",
        "governed_scope_ref",
        "identity_digest",
        "exact_selector_digest",
    }:
        raise ValueError("design_subject_identity_projection_fields_invalid")
    raw_aliases = projection.get("governed_aliases")
    if (
        isinstance(raw_aliases, (str, bytes))
        or not isinstance(raw_aliases, Sequence)
        or len(raw_aliases) > 64
        or any(
            not isinstance(item, str)
            or not item.strip()
            or len(item.strip()) > DESIGN_SUBJECT_MAX_IDENTITY_LENGTH
            for item in raw_aliases
        )
    ):
        raise ValueError("design_subject_identity_projection_aliases_invalid")
    aliases = sorted({str(item).strip() for item in raw_aliases})
    canonical_object_key = str(
        projection.get("canonical_object_key", "")
    ).strip()
    canonical_name = str(projection.get("canonical_name", "")).strip()
    governed_scope_ref = str(
        projection.get("governed_scope_ref", "")
    ).strip()
    if (
        projection.get("schema") != DESIGN_IDENTITY_PROJECTION_SCHEMA
        or projection.get("authority_basis")
        != "exact_selected_governed_manifest"
        or projection.get("resource_id") != resource_id
        or projection.get("resource_kind") != resource_kind
        or not canonical_object_key
        or not canonical_name
        or not governed_scope_ref
        or str(selector.get("scope_ref", "")) != governed_scope_ref
    ):
        raise ValueError("design_subject_identity_projection_invalid")
    identity_material = _design_identity_material(
        governed_scope_ref=governed_scope_ref,
        canonical_object_key=canonical_object_key,
        canonical_name=canonical_name,
        governed_aliases=aliases,
    )
    identity_digest = sha256_text(_canonical_json(identity_material))
    exact_selector_digest = sha256_text(_canonical_json(selector))
    if (
        projection.get("identity_digest") != identity_digest
        or projection.get("exact_selector_digest")
        != exact_selector_digest
    ):
        raise ValueError("design_subject_identity_projection_digest_invalid")
    authority_fence = value.get("authority_fence")
    if not isinstance(authority_fence, Mapping) or set(authority_fence) != {
        "schema",
        "snapshot_fence_digest",
        "identity_digest",
        "exact_selector_digest",
        "fence_digest",
    }:
        raise ValueError("design_subject_authority_fence_fields_invalid")
    fence_material = {
        "schema": DESIGN_SUBJECT_CANDIDATE_AUTHORITY_FENCE_SCHEMA,
        "snapshot_fence_digest": snapshot_fence_digest,
        "identity_digest": identity_digest,
        "exact_selector_digest": exact_selector_digest,
    }
    if (
        authority_fence.get("schema")
        != DESIGN_SUBJECT_CANDIDATE_AUTHORITY_FENCE_SCHEMA
        or authority_fence.get("snapshot_fence_digest")
        != snapshot_fence_digest
        or authority_fence.get("identity_digest") != identity_digest
        or authority_fence.get("exact_selector_digest")
        != exact_selector_digest
        or authority_fence.get("fence_digest")
        != sha256_text(_canonical_json(fence_material))
    ):
        raise ValueError("design_subject_authority_fence_invalid")
    return {
        "schema": DESIGN_SUBJECT_FRONTIER_CANDIDATE_SCHEMA,
        "resource_id": resource_id,
        "resource_kind": resource_kind,
        "exact_selector": selector,
        "identity_projection": {
            "schema": DESIGN_IDENTITY_PROJECTION_SCHEMA,
            "authority_basis": "exact_selected_governed_manifest",
            "resource_id": resource_id,
            "resource_kind": resource_kind,
            **identity_material,
            "identity_digest": identity_digest,
            "exact_selector_digest": exact_selector_digest,
        },
        "authority_fence": dict(authority_fence),
    }


def _validate_frontier(
    value: Any,
    *,
    snapshot_fence_digest: str,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {
        "schema",
        "identity_value",
        "normalized_identity",
        "status",
        "coverage_complete",
        "canonical_object",
        "candidates",
        "reasons",
        "snapshot_fence_digest",
        "frontier_digest",
    }:
        raise ValueError("design_subject_frontier_fields_invalid")
    identity_value = str(value.get("identity_value", "")).strip()
    normalized_identity = str(value.get("normalized_identity", "")).strip()
    status = str(value.get("status", "")).strip()
    coverage_complete = value.get("coverage_complete")
    if (
        value.get("schema") != DESIGN_SUBJECT_FRONTIER_SCHEMA
        or normalize_design_subject_identity(identity_value)
        != normalized_identity
        or status not in DESIGN_SUBJECT_FRONTIER_STATUSES
        or not isinstance(coverage_complete, bool)
        or value.get("snapshot_fence_digest") != snapshot_fence_digest
    ):
        raise ValueError("design_subject_frontier_invalid")
    raw_candidates = value.get("candidates")
    if (
        isinstance(raw_candidates, (str, bytes))
        or not isinstance(raw_candidates, Sequence)
        or len(raw_candidates) > DESIGN_SUBJECT_MAX_FRONTIER_CANDIDATES
    ):
        raise ValueError("design_subject_frontier_candidates_invalid")
    candidates = tuple(
        _validate_candidate(
            item,
            snapshot_fence_digest=snapshot_fence_digest,
        )
        for item in raw_candidates
    )
    candidate_keys = {
        (
            item["resource_id"],
            _canonical_json(item["exact_selector"]),
        )
        for item in candidates
    }
    if len(candidate_keys) != len(candidates):
        raise ValueError("design_subject_frontier_candidate_duplicate")
    canonical = value.get("canonical_object")
    if not isinstance(canonical, Mapping):
        raise ValueError("design_subject_frontier_canonical_object_invalid")
    canonical_object = {str(key): str(item).strip() for key, item in canonical.items()}
    if canonical_object:
        if set(canonical_object) != {
            "governed_scope_ref",
            "canonical_object_key",
            "canonical_name",
        } or any(not item for item in canonical_object.values()):
            raise ValueError("design_subject_frontier_canonical_object_invalid")
    reasons = value.get("reasons")
    if (
        isinstance(reasons, (str, bytes))
        or not isinstance(reasons, Sequence)
        or len(reasons) > 16
        or any(
            not isinstance(item, str) or not item or len(item) > 256
            for item in reasons
        )
        or len(set(reasons)) != len(reasons)
    ):
        raise ValueError("design_subject_frontier_reasons_invalid")
    if status == "unique":
        valid_matrix = bool(
            coverage_complete and canonical_object and candidates
        )
        if valid_matrix:
            expected_group = (
                canonical_object["governed_scope_ref"],
                canonical_object["canonical_object_key"],
            )
            valid_matrix = all(
                (
                    item["identity_projection"]["governed_scope_ref"],
                    item["identity_projection"]["canonical_object_key"],
                )
                == expected_group
                and normalize_design_subject_identity(
                    item["identity_projection"]["canonical_name"]
                )
                == normalize_design_subject_identity(
                    canonical_object["canonical_name"]
                )
                for item in candidates
            )
    elif status == "ambiguous":
        object_keys = {
            (
                item["identity_projection"]["governed_scope_ref"],
                item["identity_projection"]["canonical_object_key"],
            )
            for item in candidates
        }
        valid_matrix = bool(
            coverage_complete
            and not canonical_object
            and candidates
            and len(object_keys) > 1
        )
    elif status == "not_obtained":
        valid_matrix = bool(
            coverage_complete and not canonical_object and not candidates
        )
    else:
        valid_matrix = bool(
            not coverage_complete and not canonical_object and not candidates
        )
    if not valid_matrix:
        raise ValueError("design_subject_frontier_status_matrix_invalid")
    frontier = {
        "schema": DESIGN_SUBJECT_FRONTIER_SCHEMA,
        "identity_value": identity_value,
        "normalized_identity": normalized_identity,
        "status": status,
        "coverage_complete": coverage_complete,
        "canonical_object": canonical_object,
        "candidates": list(candidates),
        "reasons": list(reasons),
        "snapshot_fence_digest": snapshot_fence_digest,
        "frontier_digest": str(value.get("frontier_digest", "")),
    }
    if frontier["frontier_digest"] != design_subject_frontier_digest(frontier):
        raise ValueError("design_subject_frontier_digest_invalid")
    return frontier


def validate_design_subject_resolution_response(
    value: Mapping[str, Any],
    *,
    expected_subjects: Sequence[str] | None = None,
) -> dict[str, Any]:
    if not isinstance(value, Mapping) or set(value) != {
        "schema",
        "status",
        "reason",
        "retryable",
        "snapshot",
        "frontiers",
    }:
        raise ValueError("design_subject_resolution_response_fields_invalid")
    if value.get("schema") != DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA:
        raise ValueError("design_subject_resolution_response_schema_invalid")
    status = str(value.get("status", ""))
    reason = str(value.get("reason", ""))
    retryable = value.get("retryable")
    if status not in {"ok", "partial"} or not isinstance(retryable, bool):
        raise ValueError("design_subject_resolution_response_invalid")
    snapshot = _validate_snapshot(value.get("snapshot"))
    raw_frontiers = value.get("frontiers")
    if (
        isinstance(raw_frontiers, (str, bytes))
        or not isinstance(raw_frontiers, Sequence)
        or not raw_frontiers
        or len(raw_frontiers) > DESIGN_SUBJECT_MAX_COUNT
    ):
        raise ValueError("design_subject_resolution_frontiers_invalid")
    frontiers = tuple(
        _validate_frontier(
            item,
            snapshot_fence_digest=snapshot["fence_digest"],
        )
        for item in raw_frontiers
    )
    normalized = [item["normalized_identity"] for item in frontiers]
    if len(normalized) != len(set(normalized)):
        raise ValueError("design_subject_resolution_frontier_duplicate")
    if expected_subjects is not None:
        expected = [normalize_design_subject_identity(item) for item in expected_subjects]
        if normalized != expected:
            raise ValueError("design_subject_resolution_frontier_order_mismatch")
    any_partial = any(item["status"] == "partial" for item in frontiers)
    if status != ("partial" if any_partial else "ok"):
        raise ValueError("design_subject_resolution_status_matrix_invalid")
    if status == "ok" and (reason or retryable):
        raise ValueError("design_subject_resolution_success_boundary_invalid")
    return {
        "schema": DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA,
        "status": status,
        "reason": reason,
        "retryable": retryable,
        "snapshot": snapshot,
        "frontiers": list(frontiers),
    }


__all__ = [
    "DESIGN_IDENTITY_PROJECTION_SCHEMA",
    "DESIGN_SUBJECT_CANDIDATE_AUTHORITY_FENCE_SCHEMA",
    "DESIGN_SUBJECT_FRONTIER_CANDIDATE_SCHEMA",
    "DESIGN_SUBJECT_FRONTIER_SCHEMA",
    "DESIGN_SUBJECT_FRONTIER_STATUSES",
    "DESIGN_SUBJECT_MAX_COUNT",
    "DESIGN_SUBJECT_MAX_FRONTIER_CANDIDATES",
    "DESIGN_SUBJECT_RESOLUTION_CONTRACT_VERSION",
    "DESIGN_SUBJECT_RESOLUTION_REQUEST_SCHEMA",
    "DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA",
    "DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA",
    "build_design_subject_frontier_candidate",
    "design_subject_frontier_digest",
    "design_subject_snapshot_fence_digest",
    "design_subject_unavailable_response",
    "normalize_design_subject_identity",
    "validate_design_subject_resolution_request",
    "validate_design_subject_resolution_response",
]
