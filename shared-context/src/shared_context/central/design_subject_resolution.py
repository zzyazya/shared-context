from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..contracts.design_subject_resolution import (
    DESIGN_SUBJECT_FRONTIER_SCHEMA,
    DESIGN_SUBJECT_MAX_FRONTIER_CANDIDATES,
    DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA,
    DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA,
    build_design_subject_frontier_candidate,
    design_subject_frontier_digest,
    design_subject_snapshot_fence_digest,
    normalize_design_subject_identity,
    validate_design_subject_resolution_response,
)


_IDENTITY_CATALOG_SCAN_LIMIT = 5000
_IDENTITY_CATALOG_PAGE_SIZE = 500


def _metadata(resource: Mapping[str, Any]) -> dict[str, Any]:
    source = resource.get("source")
    source = dict(source) if isinstance(source, Mapping) else {}
    metadata = source.get("metadata")
    return dict(metadata) if isinstance(metadata, Mapping) else {}


def _identity_values(resource: Mapping[str, Any]) -> tuple[str, ...]:
    metadata = _metadata(resource)
    values: list[str] = []
    for source in (resource, metadata):
        for field in ("canonical_name", "design_object_key"):
            raw = source.get(field)
            if isinstance(raw, str) and raw.strip():
                value = normalize_design_subject_identity(raw)
                if value not in values:
                    values.append(value)
        aliases = source.get("object_aliases")
        if isinstance(aliases, (list, tuple)):
            for raw in aliases:
                if not isinstance(raw, str) or not raw.strip():
                    continue
                value = normalize_design_subject_identity(raw)
                if value not in values:
                    values.append(value)
    return tuple(values)


def _identity_projection(
    resource: Mapping[str, Any],
    *,
    normalized_identity: str,
    snapshot_fence_digest: str,
) -> dict[str, Any] | None:
    if normalized_identity not in _identity_values(resource):
        return None
    metadata = _metadata(resource)
    resource_id = str(resource.get("resource_id", "")).strip()
    resource_kind = str(
        resource.get("resource_type")
        or resource.get("resource_kind")
        or ""
    ).strip()
    canonical_object_key = str(
        resource.get("design_object_key")
        or metadata.get("design_object_key")
        or ""
    ).strip()
    canonical_name = str(
        resource.get("canonical_name")
        or metadata.get("canonical_name")
        or ""
    ).strip()
    exact_selector = resource.get("exact_selector")
    governed_scope_ref = str(
        resource.get("governed_scope_ref")
        or metadata.get("governed_scope_ref")
        or (
            exact_selector.get("scope_ref", "")
            if isinstance(exact_selector, Mapping)
            else ""
        )
    ).strip()
    if (
        not resource_id
        or resource_kind not in {"design_artifact", "design_evolution"}
        or not canonical_object_key
        or not canonical_name
        or not governed_scope_ref
        or not isinstance(exact_selector, Mapping)
    ):
        raise ValueError("design_identity_projection_invalid")
    raw_aliases = resource.get("object_aliases", metadata.get("object_aliases", []))
    if not isinstance(raw_aliases, (list, tuple)):
        raise ValueError("design_identity_projection_aliases_invalid")
    return {
        "group_key": (governed_scope_ref, canonical_object_key),
        "canonical_object": {
            "governed_scope_ref": governed_scope_ref,
            "canonical_object_key": canonical_object_key,
            "canonical_name": canonical_name,
        },
        "candidate": build_design_subject_frontier_candidate(
            resource_id=resource_id,
            resource_kind=resource_kind,
            exact_selector=dict(exact_selector),
            governed_scope_ref=governed_scope_ref,
            canonical_object_key=canonical_object_key,
            canonical_name=canonical_name,
            governed_aliases=tuple(str(item).strip() for item in raw_aliases),
            snapshot_fence_digest=snapshot_fence_digest,
        ),
    }


def _artifact_identity_catalog(
    artifact_registry: Any,
    principal: Any,
    *,
    governed_scope_ref: str,
) -> dict[str, Any]:
    scope_grants = set(getattr(principal, "scope_grants", ()))
    scope_acl_versions = dict(
        getattr(principal, "scope_acl_versions", {}) or {}
    )
    scope_lifecycle_epochs = dict(
        getattr(principal, "scope_lifecycle_epochs", {}) or {}
    )
    if governed_scope_ref not in scope_grants:
        raise RuntimeError("artifact_identity_governed_scope_not_authorized")
    scope_fence = {
        "scope_ref": governed_scope_ref,
        "acl_version": int(
            scope_acl_versions.get(governed_scope_ref, 0) or 0
        ),
        "lifecycle_epoch": int(
            scope_lifecycle_epochs.get(governed_scope_ref, 0) or 0
        ),
    }
    if scope_fence["acl_version"] < 1 or scope_fence["lifecycle_epoch"] < 1:
        raise RuntimeError("artifact_identity_governed_scope_fence_invalid")
    before = artifact_registry.search_meta(principal)
    if before.get("status") != "ok":
        raise RuntimeError("artifact_identity_catalog_meta_unavailable")
    cursor = ""
    snapshot_id = ""
    high_watermark: int | None = None
    seen_records: set[str] = set()
    resources: list[dict[str, Any]] = []
    while True:
        page = artifact_registry.catalog_reconcile(
            principal,
            cursor=cursor,
            limit=_IDENTITY_CATALOG_PAGE_SIZE,
            reconciliation_high_watermark=high_watermark,
            catalog_snapshot_id=snapshot_id,
        )
        page_snapshot_id = str(page.get("catalog_snapshot_id", ""))
        page_high = page.get("reconciliation_high_watermark")
        if (
            not page_snapshot_id
            or isinstance(page_high, bool)
            or not isinstance(page_high, int)
            or page_high < 0
        ):
            raise RuntimeError("artifact_identity_catalog_snapshot_invalid")
        if not snapshot_id:
            snapshot_id = page_snapshot_id
            high_watermark = page_high
        elif (
            page_snapshot_id != snapshot_id
            or page_high != high_watermark
        ):
            raise RuntimeError("artifact_identity_catalog_snapshot_changed")
        items = page.get("items")
        if not isinstance(items, list):
            raise RuntimeError("artifact_identity_catalog_page_invalid")
        for record in items:
            if not isinstance(record, Mapping):
                raise RuntimeError("artifact_identity_catalog_record_invalid")
            canonical_id = str(
                record.get("canonical_resource_id", "")
            ).strip()
            if not canonical_id or canonical_id in seen_records:
                raise RuntimeError("artifact_identity_catalog_record_duplicate")
            seen_records.add(canonical_id)
            if len(seen_records) > _IDENTITY_CATALOG_SCAN_LIMIT:
                raise RuntimeError(
                    "artifact_identity_catalog_scan_limit_exceeded"
                )
            if record.get("lifecycle_status") != "active":
                continue
            record_revision = int(
                record.get("canonical_record_revision", 0) or 0
            )
            content_digest = str(record.get("full_content_digest", ""))
            for raw_view in record.get("views", []):
                if not isinstance(raw_view, Mapping):
                    raise RuntimeError("artifact_identity_catalog_view_invalid")
                if (
                    raw_view.get("route_scope") != "design_thinking"
                    or raw_view.get("lifecycle_status") != "active"
                    or str(raw_view.get("governed_scope_ref", ""))
                    != governed_scope_ref
                ):
                    continue
                manifest = raw_view.get("manifest")
                if not isinstance(manifest, Mapping):
                    raise RuntimeError(
                        "artifact_identity_catalog_manifest_invalid"
                    )
                if manifest.get("artifact_role") != "design_artifact":
                    continue
                if manifest.get("resource_type") != "design_artifact":
                    raise RuntimeError(
                        "artifact_identity_catalog_resource_type_invalid"
                    )
                view_id = str(raw_view.get("canonical_view_id", "")).strip()
                view_revision = int(raw_view.get("view_revision", 0) or 0)
                object_key = str(
                    manifest.get("design_object_key", "")
                ).strip()
                canonical_name = str(
                    manifest.get("canonical_name", "")
                ).strip()
                aliases = manifest.get("object_aliases", [])
                if (
                    not view_id
                    or record_revision < 1
                    or view_revision < 1
                    or not content_digest
                    or not object_key
                    or not canonical_name
                    or not isinstance(aliases, list)
                    or any(
                        not isinstance(item, str) or not item.strip()
                        for item in aliases
                    )
                ):
                    raise RuntimeError(
                        "artifact_identity_catalog_projection_invalid"
                    )
                projected_metadata = {
                    key: value
                    for key, value in manifest.items()
                    if key
                    in {
                        "design_domain",
                        "object_kind",
                        "object_level",
                        "standalone_value",
                        "parent_object_key",
                        "design_object_key",
                        "canonical_name",
                        "object_aliases",
                        "module_terms",
                        "document_role",
                        "lifecycle_state",
                        "covered_context_types",
                        "context_types",
                        "applicability",
                        "anti_applicability",
                    }
                }
                projected_metadata["governed_scope_ref"] = governed_scope_ref
                resources.append(
                    {
                        "resource_id": view_id,
                        "resource_type": "design_artifact",
                        "governed_scope_ref": governed_scope_ref,
                        "design_object_key": object_key,
                        "canonical_name": canonical_name,
                        "object_aliases": [
                            str(item).strip() for item in aliases
                        ],
                        "source": {"metadata": projected_metadata},
                        "exact_selector": {
                            "selector_version": "exact_resource_selector.v1",
                            "plane": "artifact",
                            "resource_id": view_id,
                            "canonical_resource_id": canonical_id,
                            "canonical_view_id": view_id,
                            "canonical_record_revision": record_revision,
                            "canonical_view_revision": view_revision,
                            "content_digest": content_digest,
                            "scope_ref": governed_scope_ref,
                        },
                    }
                )
                if len(resources) > _IDENTITY_CATALOG_SCAN_LIMIT:
                    raise RuntimeError(
                        "artifact_identity_catalog_scan_limit_exceeded"
                    )
        has_more = page.get("has_more")
        next_cursor = str(page.get("next_cursor", ""))
        if not isinstance(has_more, bool):
            raise RuntimeError("artifact_identity_catalog_page_invalid")
        if not has_more:
            break
        if not next_cursor or next_cursor <= cursor:
            raise RuntimeError("artifact_identity_catalog_cursor_invalid")
        cursor = next_cursor
    after = artifact_registry.search_meta(principal)
    if before != after or before.get("catalog_version") != (
        f"artifact:{int(high_watermark or 0)}"
    ):
        raise RuntimeError("artifact_identity_catalog_snapshot_changed")
    return {
        "status": "ok",
        "reason": "",
        "resources": resources,
        "candidate_scanned": len(seen_records),
        "candidate_total_hint": len(seen_records),
        "truncated": False,
        "catalog_version": str(before.get("catalog_version", "")),
        "permission_version": str(before.get("permission_version", "")),
        "index_kind": "authoritative_artifact_catalog.v1",
        "index_generation": (
            f"artifact:{int(high_watermark or 0)}:{snapshot_id}"
        ),
        "scope_fence": scope_fence,
    }


def _unavailable_meta(plane: str, reason: str) -> dict[str, Any]:
    return {
        "status": "partial",
        "reason": reason,
        "resources": [],
        "candidate_scanned": 0,
        "candidate_total_hint": 0,
        "truncated": False,
        "catalog_version": f"{plane}:unavailable",
        "permission_version": f"{plane}:unavailable",
        "index_kind": f"{plane}_identity_catalog_unavailable",
        "index_generation": f"{plane}:unavailable",
    }


def _snapshot(
    artifact_meta: Mapping[str, Any],
    generated_meta: Mapping[str, Any],
) -> dict[str, str]:
    catalog_version = (
        f"{artifact_meta.get('catalog_version', '')}|"
        f"{generated_meta.get('catalog_version', '')}"
    )
    permission_version = (
        f"{artifact_meta.get('permission_version', '')}|"
        f"{generated_meta.get('permission_version', '')}"
    )
    index_generation = (
        f"{artifact_meta.get('index_generation', '')}|"
        f"{generated_meta.get('index_generation', '')}"
    )
    return {
        "schema": DESIGN_SUBJECT_RESOLUTION_SNAPSHOT_SCHEMA,
        "catalog_version": catalog_version,
        "permission_version": permission_version,
        "index_generation": index_generation,
        "fence_digest": design_subject_snapshot_fence_digest(
            catalog_version=catalog_version,
            permission_version=permission_version,
            index_generation=index_generation,
        ),
    }


def _partial_frontier(
    identity_value: str,
    snapshot: Mapping[str, str],
    reasons: Sequence[str],
) -> dict[str, Any]:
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
        "reasons": list(dict.fromkeys(str(item) for item in reasons if item)),
        "snapshot_fence_digest": snapshot["fence_digest"],
        "frontier_digest": "",
    }
    frontier["frontier_digest"] = design_subject_frontier_digest(frontier)
    return frontier


def _response(
    subjects: Sequence[str],
    snapshot: Mapping[str, str],
    frontiers: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    any_partial = any(item.get("status") == "partial" for item in frontiers)
    return validate_design_subject_resolution_response(
        {
            "schema": DESIGN_SUBJECT_RESOLUTION_RESPONSE_SCHEMA,
            "status": "partial" if any_partial else "ok",
            "reason": (
                "design_subject_resolution_partial" if any_partial else ""
            ),
            "retryable": any_partial,
            "snapshot": dict(snapshot),
            "frontiers": [dict(item) for item in frontiers],
        },
        expected_subjects=subjects,
    )


def resolve_design_subjects(
    *,
    artifact_registry: Any,
    generated_repository: Any,
    artifact_principal: Any,
    generated_principal: Any,
    subjects: Sequence[str],
    required_governed_scope_refs: Sequence[str] | None,
) -> dict[str, Any]:
    scope_refs = tuple(
        sorted(
            {
                str(item).strip()
                for item in (required_governed_scope_refs or ())
                if str(item).strip()
            }
        )
    )
    if len(scope_refs) != 1:
        artifact_meta = _unavailable_meta(
            "artifact", "workspace_scope_unresolved"
        )
        generated_meta = _unavailable_meta(
            "generated", "workspace_scope_unresolved"
        )
        snapshot = _snapshot(artifact_meta, generated_meta)
        return _response(
            subjects,
            snapshot,
            [
                _partial_frontier(
                    identity_value,
                    snapshot,
                    ("workspace_scope_unresolved",),
                )
                for identity_value in subjects
            ],
        )
    governed_scope_ref = scope_refs[0]

    try:
        artifact_meta = _artifact_identity_catalog(
            artifact_registry,
            artifact_principal,
            governed_scope_ref=governed_scope_ref,
        )
    except Exception as exc:
        artifact_meta = _unavailable_meta(
            "artifact",
            f"artifact_identity_catalog_unavailable:{type(exc).__name__}",
        )
    try:
        generated_meta = (
            generated_repository.resolve_design_subject_identity_catalog(
                generated_principal,
                governed_scope_ref=governed_scope_ref,
                max_resources=_IDENTITY_CATALOG_SCAN_LIMIT,
            )
        )
    except Exception as exc:
        generated_meta = _unavailable_meta(
            "generated",
            f"generated_identity_catalog_unavailable:{type(exc).__name__}",
        )
    snapshot = _snapshot(artifact_meta, generated_meta)
    artifact_scope_fence = dict(artifact_meta.get("scope_fence", {}))
    generated_scope_fence = dict(generated_meta.get("scope_fence", {}))
    comparable_generated_scope_fence = {
        key: generated_scope_fence.get(key)
        for key in ("scope_ref", "acl_version", "lifecycle_epoch")
    }
    if (
        artifact_meta.get("status") == "ok"
        and generated_meta.get("status") == "ok"
        and artifact_scope_fence != comparable_generated_scope_fence
    ):
        artifact_meta = _unavailable_meta(
            "artifact", "design_identity_scope_fence_mismatch"
        )
        generated_meta = _unavailable_meta(
            "generated", "design_identity_scope_fence_mismatch"
        )
        snapshot = _snapshot(artifact_meta, generated_meta)
    plane_reasons = [
        str(meta.get("reason", ""))
        for meta in (artifact_meta, generated_meta)
        if meta.get("status") != "ok"
    ]
    if plane_reasons:
        return _response(
            subjects,
            snapshot,
            [
                _partial_frontier(identity_value, snapshot, plane_reasons)
                for identity_value in subjects
            ],
        )

    resources = [
        item
        for item in (
            *artifact_meta.get("resources", []),
            *generated_meta.get("resources", []),
        )
        if isinstance(item, Mapping)
    ]
    frontiers: list[dict[str, Any]] = []
    for identity_value in subjects:
        normalized_identity = normalize_design_subject_identity(identity_value)
        try:
            matches = [
                projection
                for resource in resources
                if (
                    projection := _identity_projection(
                        resource,
                        normalized_identity=normalized_identity,
                        snapshot_fence_digest=snapshot["fence_digest"],
                    )
                )
                is not None
            ]
        except ValueError as exc:
            frontiers.append(
                _partial_frontier(
                    identity_value,
                    snapshot,
                    (str(exc),),
                )
            )
            continue
        groups: dict[tuple[str, str], list[dict[str, Any]]] = {}
        canonical_objects: dict[
            tuple[str, str], list[dict[str, str]]
        ] = {}
        for projection in matches:
            group_key = projection["group_key"]
            groups.setdefault(group_key, []).append(projection["candidate"])
            canonical_objects.setdefault(group_key, []).append(
                projection["canonical_object"]
            )
        projection_conflict = any(
            len(
                {
                    (
                        item["governed_scope_ref"],
                        item["canonical_object_key"],
                        normalize_design_subject_identity(
                            item["canonical_name"]
                        ),
                    )
                    for item in values
                }
            )
            != 1
            for values in canonical_objects.values()
        )
        if projection_conflict:
            frontiers.append(
                _partial_frontier(
                    identity_value,
                    snapshot,
                    ("design_subject_identity_projection_conflict",),
                )
            )
            continue
        if not groups:
            status = "not_obtained"
            canonical_object: dict[str, str] = {}
            candidates: list[dict[str, Any]] = []
            reasons = ["design_subject_not_obtained"]
        elif len(groups) > 1:
            status = "ambiguous"
            canonical_object = {}
            candidates = sorted(
                {
                    (
                        item["resource_id"],
                        str(item["exact_selector"]),
                    ): item
                    for values in groups.values()
                    for item in values
                }.values(),
                key=lambda item: (
                    item["identity_projection"]["canonical_object_key"],
                    item["resource_kind"],
                    item["resource_id"],
                    str(item["exact_selector"]),
                ),
            )
            if len(candidates) > DESIGN_SUBJECT_MAX_FRONTIER_CANDIDATES:
                frontiers.append(
                    _partial_frontier(
                        identity_value,
                        snapshot,
                        ("design_subject_frontier_candidate_limit",),
                    )
                )
                continue
            reasons = ["design_subject_authority_ambiguous"]
        else:
            group_key = next(iter(groups))
            deduplicated = {
                (
                    item["resource_id"],
                    str(item["exact_selector"]),
                ): item
                for item in groups[group_key]
            }
            selected = sorted(
                deduplicated.values(),
                key=lambda item: (
                    0 if item["resource_kind"] == "design_evolution" else 1,
                    item["resource_id"],
                    str(item["exact_selector"]),
                ),
            )
            if len(selected) > DESIGN_SUBJECT_MAX_FRONTIER_CANDIDATES:
                frontiers.append(
                    _partial_frontier(
                        identity_value,
                        snapshot,
                        ("design_subject_frontier_candidate_limit",),
                    )
                )
                continue
            status = "unique"
            canonical_object = canonical_objects[group_key][0]
            candidates = selected
            reasons = []
        frontier = {
            "schema": DESIGN_SUBJECT_FRONTIER_SCHEMA,
            "identity_value": identity_value,
            "normalized_identity": normalized_identity,
            "status": status,
            "coverage_complete": True,
            "canonical_object": canonical_object,
            "candidates": candidates,
            "reasons": reasons,
            "snapshot_fence_digest": snapshot["fence_digest"],
            "frontier_digest": "",
        }
        frontier["frontier_digest"] = design_subject_frontier_digest(frontier)
        frontiers.append(frontier)
    return _response(subjects, snapshot, frontiers)


__all__ = ["resolve_design_subjects"]
