from __future__ import annotations

import json
import os
import re
import sqlite3
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping, Protocol, Sequence

from ..contracts.design_member import safe_design_member_binding_display
from ..contracts.governance import (
    AuthenticatedPrincipal,
    GovernedScopeDirectory,
    GovernanceAuthorizationError,
    GovernanceConflictError,
)
from ..contracts.paths import ContextPaths
from ..contracts.public_project_work import (
    PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
    PublicProjectWorkContractError,
    validate_public_project_work_project_id,
)
from ..contracts.query import (
    SEARCH_DOCUMENT_MAX_TERMS,
    SEARCH_QUERY_MAX_TERMS,
    bounded_search_query_terms,
    sparse_search_document_terms,
    validate_search_query,
)
from ..contracts.selectors import (
    EXACT_RESOURCE_SELECTOR_VERSION,
    validate_exact_resource_selector,
)
from ..contracts.storage import JsonStore, atomic_replace
from ..contracts.text_quality import require_clean_canonical_text
from ..contracts.utils import now_iso, sha256_text
from .commit_coordinator import (
    CentralCommitCoordinator,
    CommitCasConflictError,
    CommitConflictError,
    CommitObject,
    CommitPlan,
    compute_generation_digest,
    sha256_bytes,
)


_SAFE_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,191}$")
_TERMINAL_OUTCOMES = {"completed", "review_required", "rejected"}
_READ_OPERATIONS = {"summary", "search", "line_range", "full_text"}
GENERATED_SEARCH_INDEX_SCHEMA = "generated_route_search.v9"
_GENERATED_SEARCH_CANDIDATE_BUDGET = 256
_GENERATED_SEARCH_MAX_QUERY_TERMS = SEARCH_QUERY_MAX_TERMS
_GENERATED_SEARCH_MAX_DOCUMENT_TERMS = SEARCH_DOCUMENT_MAX_TERMS
_GENERATED_SEARCH_ROUTE_SCOPES = frozenset({"design_thinking"})
_GENERATED_SEARCH_GENERATIONS_TO_KEEP = 3
_GENERATED_CATALOG_SNAPSHOT_TTL_SECONDS = 900
_DESIGN_IDENTITY_CATALOG_SCAN_LIMIT = 5000
_DESIGN_SEARCH_COMPACT_MEMBER_LIMIT = 20
_DESIGN_SEARCH_COMPACT_MEMBER_TERM_LIMIT = 12
_GENERATED_BINDING_RECEIPT_FIELDS = frozenset(
    {
        "proposal_id",
        "proposal_payload_hash",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_revision",
        "local_content_hash",
        "canonical_resource_id",
        "accepted_canonical_revision",
        "accepted_canonical_content_hash",
        "binding_action",
        "receipt_cursor",
    }
)
_OWNER_SYNC_RECEIPT_FIELDS = frozenset(
    {
        "proposal_id",
        "proposal_payload_hash",
        "route_scope",
        "owner_user_id",
        "origin_endpoint_id",
        "local_resource_id",
        "local_revision",
        "local_content_hash",
        "outcome",
        "engine_action",
        "route_decision_code",
        "binding_action",
        "canonical_resource_id",
        "accepted_canonical_revision",
        "accepted_canonical_content_hash",
        "input_base_revision",
        "input_base_content_hash",
        "actual_committed_parent",
        "reason",
        "receipt_cursor",
        "completed_at",
    }
)


class GeneratedAssetAuthorizationError(PermissionError):
    pass


class GeneratedAssetConflictError(RuntimeError):
    pass


class GeneratedDecisionStaleError(GeneratedAssetConflictError):
    """The canonical fact observed by a semantic decision has advanced."""


class GeneratedAssetValidationError(ValueError):
    pass


class GeneratedAssetTextQualityError(ValueError):
    """A generated decision is structurally valid but text-corrupted."""



class GeneratedCatalogGapError(RuntimeError):
    pass


@dataclass(frozen=True)
class CanonicalRevisionRef:
    canonical_revision: int
    canonical_content_hash: str

    def as_dict(self) -> dict[str, Any]:
        return {
            "canonical_revision": self.canonical_revision,
            "canonical_content_hash": self.canonical_content_hash,
        }


@dataclass
class GeneratedRouteDecision:
    route_decision_code: str
    engine_action: str = "create_revision"
    canonical_resource_id: str = ""
    content: str = ""
    manifest: dict[str, Any] = field(default_factory=dict)
    search_projection: dict[str, Any] = field(default_factory=dict)
    head_name: str = ""
    grant_id: str = ""
    stale_base_action: str = "conflict"
    reason: str = ""
    actual_candidate_id: str = ""
    observed_target_revision: int = 0
    observed_target_content_hash: str = ""


def generated_route_decision_from_mapping(
    value: Mapping[str, Any],
) -> GeneratedRouteDecision:
    copied = dict(value)
    allowed = set(GeneratedRouteDecision.__dataclass_fields__)
    unknown = sorted(set(copied) - allowed)
    if unknown:
        raise GeneratedAssetValidationError(
            "generated_route_decision_unknown_fields:"
            f"{','.join(unknown)}"
        )
    return GeneratedRouteDecision(**copied)


class GeneratedRouteStrategy(Protocol):
    route_scope: str
    supported_resource_types: frozenset[str]

    def validate_proposal(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None: ...

    def partition_key(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> str: ...

    def candidate_ids(
        self,
        repository: "CentralGeneratedAssetRepository",
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> list[str]: ...

    def decide(
        self,
        proposal: Mapping[str, Any],
        current: Mapping[str, Any] | None,
        candidates: list[Mapping[str, Any]],
        principal: AuthenticatedPrincipal,
    ) -> GeneratedRouteDecision | Mapping[str, Any]: ...

    def finalize_commit(
        self,
        proposal: Mapping[str, Any],
        receipt: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> None: ...


class CentralGeneratedAssetRepository:
    """Canonical generated-asset repository with committed-reader semantics."""

    def __init__(
        self,
        paths: ContextPaths | Path,
        *,
        coordinator: CentralCommitCoordinator | None = None,
        scope_directory: GovernedScopeDirectory | None = None,
    ) -> None:
        self.paths = paths if isinstance(paths, ContextPaths) else ContextPaths(Path(paths))
        self.team_root = self.paths.team_root
        self.store = JsonStore(self.paths)
        self.coordinator = coordinator or CentralCommitCoordinator(self.team_root)
        self.scope_directory = scope_directory
        self.catalog_snapshot_root = self.team_root / "runtime" / "generated-catalog-snapshots"

    @staticmethod
    def allocate_canonical_resource_id() -> str:
        return f"canonical_{uuid.uuid4().hex}"

    def get_manifest(self, canonical_resource_id: str) -> dict[str, Any] | None:
        self._validate_id(canonical_resource_id, "canonical_resource_id")
        return self._read_active_json(self._manifest_target(canonical_resource_id), None)

    def get_heads(self, canonical_resource_id: str) -> dict[str, Any]:
        self._validate_id(canonical_resource_id, "canonical_resource_id")
        return self._read_active_json(
            self._heads_target(canonical_resource_id),
            {
                "canonical_resource_id": canonical_resource_id,
                "generation": 0,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {},
            },
        )

    def storage_status(
        self,
        route_scopes: Sequence[str] = (
            "design_thinking",
            "user_distillation",
        ),
    ) -> dict[str, Any]:
        routes: dict[str, Any] = {}
        for route_scope in route_scopes:
            self._validate_id(route_scope, "route_scope")
            catalog = self._catalog(route_scope)
            pending_root = (
                self.team_root / "proposals" / route_scope / "pending"
            )
            routes[route_scope] = {
                "canonical_resources": sum(
                    1
                    for item in catalog.get("entries", [])
                    if item.get("lifecycle_status", "active") == "active"
                ),
                "catalog_high_watermark": int(
                    catalog.get("high_watermark", 0) or 0
                ),
                "pending_proposals": (
                    sum(1 for _ in pending_root.glob("*.json"))
                    if pending_root.is_dir()
                    else 0
                ),
            }
        return {
            "plane": "generated",
            "authority": "sqlite_commit_control_plus_immutable_objects",
            "control_db_path": str(self.coordinator.control_db_path),
            "routes": routes,
        }

    def get_revision_metadata(
        self,
        canonical_resource_id: str,
        canonical_revision: int,
    ) -> dict[str, Any] | None:
        if int(canonical_revision) < 1:
            raise GeneratedAssetValidationError("exact_canonical_revision_required")
        return self._read_active_json(
            self._revision_metadata_target(canonical_resource_id, int(canonical_revision)),
            None,
        )

    def get_revision_access(
        self,
        canonical_resource_id: str,
        canonical_revision: int,
    ) -> dict[str, Any] | None:
        if int(canonical_revision) < 1:
            raise GeneratedAssetValidationError("exact_canonical_revision_required")
        return self._read_active_json(
            self._revision_access_target(canonical_resource_id, int(canonical_revision)),
            None,
        )

    def read(
        self,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        *,
        requested_head: str = "",
        exact_revision: int | None = None,
        operation: str = "full_text",
        scope_ref: str = "",
        grant_id: str = "",
        start_line: int = 1,
        line_count: int = 80,
        query: str = "",
    ) -> dict[str, Any]:
        self._require_principal(principal)
        if operation not in _READ_OPERATIONS:
            raise GeneratedAssetValidationError("unsupported_generated_read_operation")
        if operation == "search":
            try:
                validate_search_query(
                    query,
                    allow_empty=False,
                    reason_prefix="generated_exact_read_search_query",
                )
            except ValueError as exc:
                raise GeneratedAssetValidationError(str(exc)) from exc
        if bool(requested_head) == bool(exact_revision is not None):
            raise GeneratedAssetValidationError("exact_revision_or_requested_head_required")
        manifest = self.get_manifest(canonical_resource_id)
        if not manifest or manifest.get("lifecycle_status", "active") != "active":
            raise FileNotFoundError("canonical_generated_asset_not_found")
        if manifest.get("route_scope") == PUBLIC_PROJECT_WORK_ROUTE_SCOPE:
            raise GeneratedAssetAuthorizationError(
                "public_project_work_requires_dedicated_reader"
            )
        self._authorize_manifest(
            principal,
            manifest,
            "read",
            scope_ref=scope_ref,
            allow_needs_refresh=exact_revision is not None,
        )
        resolved_head = ""
        if requested_head:
            resolved_head = requested_head
            ref = self._resolve_head(
                manifest,
                self.get_heads(canonical_resource_id),
                requested_head,
                scope_ref=scope_ref,
                grant_id=grant_id,
            )
            revision_number = int(ref["canonical_revision"])
            expected_hash = str(ref["canonical_content_hash"])
        else:
            revision_number = int(exact_revision or 0)
            expected_hash = ""
        metadata = self.get_revision_metadata(canonical_resource_id, revision_number)
        if not metadata:
            raise FileNotFoundError("canonical_generated_revision_not_found")
        revision_access = self.get_revision_access(canonical_resource_id, revision_number)
        if not revision_access:
            raise GeneratedAssetConflictError("canonical_revision_access_record_missing")
        self._authorize_revision(
            principal,
            manifest,
            metadata,
            revision_access,
            scope_ref=scope_ref,
            grant_id=grant_id,
        )
        content_hash = str(metadata.get("canonical_content_hash", ""))
        if expected_hash and expected_hash != content_hash:
            raise GeneratedAssetConflictError("canonical_head_revision_hash_mismatch")
        target = self._revision_body_target(canonical_resource_id, revision_number, content_hash)
        try:
            content = self.coordinator.read_committed_bytes(target).decode("utf-8")
        except FileNotFoundError as exc:
            raise FileNotFoundError("canonical_generated_revision_body_not_committed") from exc
        if sha256_text(content) != content_hash:
            raise GeneratedAssetConflictError("canonical_generated_revision_body_corrupt")
        selected = content
        if operation == "summary":
            selected = str(metadata.get("summary", manifest.get("summary", "")))
        elif operation == "search":
            lines = content.splitlines()
            terms = _generated_search_lexical_terms(query)
            scored = [
                (
                    sum(1 for term in terms if term in line.casefold()),
                    index,
                    line,
                )
                for index, line in enumerate(lines)
            ]
            matched = [item for item in scored if not terms or item[0] > 0]
            matched.sort(key=lambda item: (-item[0], item[1]))
            selected_rows = matched[:80]
            selected_rows.sort(key=lambda item: item[1])
            selected = "\n".join(item[2] for item in selected_rows)
        elif operation == "line_range":
            lines = content.splitlines()
            start = max(1, int(start_line)) - 1
            selected = "\n".join(lines[start : start + max(1, min(int(line_count), 500))])
        return {
            "status": "readable_now",
            "canonical_resource_id": canonical_resource_id,
            "resolved_head": resolved_head,
            "resolved_revision": revision_number,
            "content_hash": content_hash,
            # Echo the complete selector that was authorized for this read.
            # Callers must compare it with the immutable search result before
            # accepting content; revision/hash alone do not identify a shared
            # publication grant.
            "scope_ref": scope_ref,
            "grant_id": grant_id,
            "operation": operation,
            "content": selected,
            "stale_warning": (
                "published_revision_needs_refresh"
                if grant_id
                and dict(revision_access.get("publication_grants", {})).get(grant_id, {}).get("state")
                == "needs_refresh"
                else ""
            ),
        }

    def commit_project_collective_revision(
        self,
        *,
        merge_unit_id: str,
        input_revision_set_digest: str,
        canonical_resource_id: str,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        catalog_revision: int,
        governed_scope_ref: str,
        scope_acl_version: int,
        scope_lifecycle_epoch: int,
        access_principals: Sequence[str],
        expected_canonical_revision: int,
        expected_canonical_content_hash: str,
        content: str,
        manifest_fields: Mapping[str, Any],
        receipt_context: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Commit one project-owned Work Package Note revision.

        This is an internal Generated Asset primitive, not Generated Proposal
        ingress.  The caller has already accepted and authorized the immutable
        Progress inputs.  A project Note has no owner head: its only visible
        head is the exact project-scope ``latest_shared`` grant.
        """

        self._validate_public_project_id(project_id)
        for field_name, value in (
            ("merge_unit_id", merge_unit_id),
            ("canonical_resource_id", canonical_resource_id),
            ("feature_id", feature_id),
            ("work_package_id", work_package_id),
        ):
            self._validate_id(str(value), field_name)
        if re.fullmatch(
            r"sha256:[0-9a-f]{64}", str(input_revision_set_digest)
        ) is None:
            raise GeneratedAssetValidationError(
                "project_collective_input_digest_invalid"
            )
        if int(catalog_revision) < 1:
            raise GeneratedAssetValidationError(
                "project_collective_catalog_revision_invalid"
            )
        if int(scope_acl_version) < 1 or int(scope_lifecycle_epoch) < 1:
            raise GeneratedAssetValidationError(
                "project_collective_scope_version_invalid"
            )
        if not governed_scope_ref:
            raise GeneratedAssetValidationError(
                "project_collective_scope_required"
            )
        if int(expected_canonical_revision) < 0:
            raise GeneratedAssetValidationError(
                "project_collective_base_revision_invalid"
            )
        if bool(expected_canonical_revision) != bool(
            expected_canonical_content_hash
        ):
            raise GeneratedAssetValidationError(
                "project_collective_base_ref_incomplete"
            )
        if expected_canonical_content_hash and re.fullmatch(
            r"sha256:[0-9a-f]{64}", expected_canonical_content_hash
        ) is None:
            raise GeneratedAssetValidationError(
                "project_collective_base_hash_invalid"
            )
        if not content:
            raise GeneratedAssetValidationError(
                "project_collective_content_required"
            )
        if self.scope_directory is None:
            raise GeneratedAssetAuthorizationError(
                "project_collective_scope_directory_required"
            )
        with self.scope_directory.store.lock():
            self._require_current_project_collective_scope(
                project_id=project_id,
                governed_scope_ref=governed_scope_ref,
                scope_acl_version=scope_acl_version,
                scope_lifecycle_epoch=scope_lifecycle_epoch,
                access_principals=access_principals,
            )
            terminal_receipt = (
                self._validated_project_collective_terminal_receipt(
                    merge_unit_id=merge_unit_id,
                    input_revision_set_digest=input_revision_set_digest,
                    canonical_resource_id=canonical_resource_id,
                    project_id=project_id,
                    feature_id=feature_id,
                    work_package_id=work_package_id,
                    expected_catalog_revision=catalog_revision,
                    expected_previous_revision=(
                        expected_canonical_revision
                    ),
                    expected_previous_content_hash=(
                        expected_canonical_content_hash
                    ),
                    committed_scope_ref=governed_scope_ref,
                    committed_scope_acl_version=scope_acl_version,
                    committed_scope_lifecycle_epoch=(
                        scope_lifecycle_epoch
                    ),
                    committed_access_principals=access_principals,
                )
            )
            if terminal_receipt is not None:
                return terminal_receipt

        supplied_manifest = _json_clone(dict(manifest_fields))
        forbidden_manifest_fields = {
            "acl_partition",
            "canonical_resource_id",
            "heads",
            "identity_kind",
            "latest_canonical_revision",
            "lifecycle_status",
            "locator",
            "manifest_kind",
            "owner_user_id",
            "path_display",
            "relative_path",
            "resource_ref",
            "revision_ref",
            "route_scope",
            "search_projection",
            "source",
            "team_id",
        }
        if forbidden_manifest_fields.intersection(supplied_manifest):
            raise GeneratedAssetValidationError(
                "project_collective_manifest_authority_fields_forbidden"
            )

        manifest_before, manifest_before_hash = (
            self._read_active_json_with_hash(
                self._manifest_target(canonical_resource_id),
                None,
            )
        )
        heads_before, heads_before_hash = self._read_active_json_with_hash(
            self._heads_target(canonical_resource_id),
            {
                "canonical_resource_id": canonical_resource_id,
                "generation": 0,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {},
            },
        )
        grant_id = _grant_id(governed_scope_ref)
        if manifest_before:
            if (
                manifest_before.get("route_scope")
                != PUBLIC_PROJECT_WORK_ROUTE_SCOPE
                or manifest_before.get("resource_type")
                != "public_project_work_package_progress"
                or manifest_before.get("project_id") != project_id
                or manifest_before.get("feature_id") != feature_id
                or manifest_before.get("work_package_id") != work_package_id
                or manifest_before.get("owner_user_id", "") != ""
            ):
                raise GeneratedAssetConflictError(
                    "project_collective_canonical_identity_conflict"
                )
        if (
            heads_before.get("latest_owner") is not None
            or heads_before.get("latest_owner_confirmed") is not None
        ):
            raise GeneratedAssetConflictError(
                "project_collective_owner_head_forbidden"
            )
        shared_before = dict(heads_before.get("latest_shared", {}))
        if set(shared_before).difference({grant_id}):
            raise GeneratedAssetConflictError(
                "project_collective_foreign_shared_grant_forbidden"
            )
        current_ref = dict(shared_before.get(grant_id, {}))
        current_revision = int(
            current_ref.get("canonical_revision", 0) or 0
        )
        current_hash = str(
            current_ref.get("canonical_content_hash", "")
        )
        if (
            current_revision != int(expected_canonical_revision)
            or current_hash != str(expected_canonical_content_hash)
        ):
            raise GeneratedAssetConflictError(
                "project_collective_base_conflict:"
                f"{expected_canonical_revision}:{current_revision}"
            )

        content_hash = sha256_text(content)
        desired_access_principals = sorted(
            {str(item) for item in access_principals if str(item)}
        )
        binding_changed = bool(
            current_revision > 0
            and (
                str(current_ref.get("scope_ref", ""))
                != governed_scope_ref
                or int(current_ref.get("acl_version", 0) or 0)
                != int(scope_acl_version)
                or int(
                    current_ref.get("scope_lifecycle_epoch", 0) or 0
                )
                != int(scope_lifecycle_epoch)
                or sorted(
                    str(item)
                    for item in current_ref.get("access_principals", [])
                    if str(item)
                )
                != desired_access_principals
                or str(current_ref.get("state", "")) != "active"
            )
        )
        note_changed = not (
            current_revision > 0
            and current_hash == content_hash
            and not binding_changed
        )
        revision_number = (
            int(
                (manifest_before or {}).get(
                    "latest_canonical_revision", 0
                )
                or 0
            )
            + 1
            if note_changed
            else current_revision
        )
        if revision_number < 1:
            revision_number = 1
        partition = {
            "kind": "project",
            "scope_ref": governed_scope_ref,
            "acl_version": int(scope_acl_version),
            "lifecycle_epoch": int(scope_lifecycle_epoch),
            "access_principals": sorted(
                desired_access_principals
            ),
        }
        accepted_ref = CanonicalRevisionRef(revision_number, content_hash)
        receipt = {
            **_json_clone(dict(receipt_context or {})),
            "merge_unit_id": merge_unit_id,
            "input_revision_set_digest": input_revision_set_digest,
            "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
            "project_id": project_id,
            "feature_id": feature_id,
            "work_package_id": work_package_id,
            "catalog_revision": int(catalog_revision),
            "canonical_resource_id": canonical_resource_id,
            "accepted_canonical_revision": accepted_ref.canonical_revision,
            "accepted_canonical_content_hash": (
                accepted_ref.canonical_content_hash
            ),
            "previous_canonical_revision": current_revision,
            "previous_canonical_content_hash": current_hash,
            "scope_ref": governed_scope_ref,
            "grant_id": grant_id,
            "note_changed": note_changed,
            "scope_binding_changed": binding_changed,
            "outcome": "completed",
            "completed_at": now_iso(),
        }
        objects: list[CommitObject] = []
        if note_changed:
            revision_metadata = {
                "canonical_resource_id": canonical_resource_id,
                "canonical_revision": revision_number,
                "canonical_content_hash": content_hash,
                "parent_canonical_revision": current_revision,
                "base_canonical_content_hash": current_hash,
                "project_id": project_id,
                "feature_id": feature_id,
                "work_package_id": work_package_id,
                "catalog_revision": int(catalog_revision),
                "progress_merge_unit_id": merge_unit_id,
                "input_revision_set_digest": input_revision_set_digest,
                "acl_partition": partition,
                "publish_records": [
                    {
                        "kind": "scope_grant",
                        "grant_id": grant_id,
                        "scope_ref": governed_scope_ref,
                        "acl_version": int(scope_acl_version),
                        "scope_lifecycle_epoch": int(
                            scope_lifecycle_epoch
                        ),
                        "state": "active",
                    }
                ],
                "summary": str(supplied_manifest.get("summary", "")),
                "revision_manifest_snapshot": {
                    **supplied_manifest,
                    "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                    "resource_type": (
                        "public_project_work_package_progress"
                    ),
                    "owner_user_id": "",
                },
                "route_decision_code": "progress_merge",
                "generated_at": now_iso(),
            }
            revision_access = {
                "canonical_revision": revision_number,
                "canonical_content_hash": content_hash,
                "owner_user_id": "",
                "owner_read_state": "inactive",
                "confirmation_state": "system_derived",
                "publication_grants": {
                    grant_id: {
                        "grant_id": grant_id,
                        "scope_ref": governed_scope_ref,
                        "exact_revision": revision_number,
                        "content_hash": content_hash,
                        "acl_version": int(scope_acl_version),
                        "scope_lifecycle_epoch": int(
                            scope_lifecycle_epoch
                        ),
                        "access_principals": list(
                            partition["access_principals"]
                        ),
                        "state": "active",
                    }
                },
                "control_revision": 1,
                "updated_at": now_iso(),
            }
            heads_after = {
                "canonical_resource_id": canonical_resource_id,
                "generation": int(heads_before.get("generation", 0) or 0)
                + 1,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {
                    grant_id: {
                        **accepted_ref.as_dict(),
                        "grant_id": grant_id,
                        "scope_ref": governed_scope_ref,
                        "acl_version": int(scope_acl_version),
                        "scope_lifecycle_epoch": int(
                            scope_lifecycle_epoch
                        ),
                        "access_principals": list(
                            partition["access_principals"]
                        ),
                        "state": "active",
                    }
                },
                "updated_at": now_iso(),
            }
            manifest_after = {
                **supplied_manifest,
                "manifest_kind": "generated_route_asset",
                "identity_kind": "canonical_generated_asset",
                "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                "resource_type": "public_project_work_package_progress",
                "canonical_resource_id": canonical_resource_id,
                "resource_ref": canonical_resource_id,
                "owner_user_id": "",
                "project_id": project_id,
                "feature_id": feature_id,
                "work_package_id": work_package_id,
                "catalog_revision": int(catalog_revision),
                "governed_scope_ref": governed_scope_ref,
                "acl_partition": partition,
                "revision_ref": {
                    "requested_head": "latest_shared",
                    "resolved_canonical_revision": revision_number,
                    "canonical_content_hash": content_hash,
                },
                "heads": {
                    "latest_owner": None,
                    "latest_owner_confirmed": None,
                    "latest_shared": heads_after["latest_shared"],
                },
                "latest_canonical_revision": revision_number,
                "search_projection": {},
                "product_plane": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
                "generic_discovery_enabled": False,
                "requires_public_project_work_selector": True,
                "maintenance_state": str(
                    supplied_manifest.get("maintenance_state", "clean")
                ),
                "lifecycle_status": "active",
                "lifecycle_epoch": int(
                    (manifest_before or {}).get("lifecycle_epoch", 1) or 1
                ),
                "created_at": str(
                    (manifest_before or {}).get("created_at") or now_iso()
                ),
                "updated_at": now_iso(),
            }
            objects.extend(
                [
                    CommitObject.from_text(
                        self._revision_body_target(
                            canonical_resource_id,
                            revision_number,
                            content_hash,
                        ),
                        content,
                        role="revision_body",
                        immutable=True,
                    ),
                    CommitObject.from_json(
                        self._revision_metadata_target(
                            canonical_resource_id, revision_number
                        ),
                        revision_metadata,
                        role="revision_metadata",
                        immutable=True,
                    ),
                    CommitObject.from_json(
                        self._timeline_target(
                            canonical_resource_id, revision_number
                        ),
                        revision_metadata,
                        role="timeline",
                        immutable=True,
                    ),
                    self._mutable_json_object_at_hash(
                        self._revision_access_target(
                            canonical_resource_id, revision_number
                        ),
                        revision_access,
                        "",
                    ),
                    self._mutable_json_object_at_hash(
                        self._heads_target(canonical_resource_id),
                        heads_after,
                        heads_before_hash,
                    ),
                    self._mutable_json_object_at_hash(
                        self._manifest_target(canonical_resource_id),
                        manifest_after,
                        manifest_before_hash,
                    ),
                ]
            )
        plan_metadata = {
            "route_scope": PUBLIC_PROJECT_WORK_ROUTE_SCOPE,
            "project_id": project_id,
            "feature_id": feature_id,
            "work_package_id": work_package_id,
            "note_changed": note_changed,
        }
        commit_id = _commit_id(
            merge_unit_id,
            input_revision_set_digest,
            "progress-"
            + _commit_variant_token(
                objects,
                receipt_payload=receipt,
                canonical_base={
                    "input_revision": int(expected_canonical_revision),
                    "input_content_hash": expected_canonical_content_hash,
                    "actual_revision": current_revision,
                    "actual_content_hash": current_hash,
                },
                head_update={
                    "head_name": "latest_shared",
                    "grant_id": grant_id,
                    **accepted_ref.as_dict(),
                },
                manifest_update={
                    "canonical_resource_id": canonical_resource_id,
                    "revision": revision_number,
                },
                search_generation={},
                metadata=plan_metadata,
            ),
        )
        plan = CommitPlan(
            commit_id=commit_id,
            proposal_id=merge_unit_id,
            proposal_payload_hash=input_revision_set_digest,
            objects=tuple(objects),
            receipt_payload=receipt,
            canonical_base={
                "input_revision": int(expected_canonical_revision),
                "input_content_hash": expected_canonical_content_hash,
                "actual_revision": current_revision,
                "actual_content_hash": current_hash,
            },
            head_update={
                "head_name": "latest_shared",
                "grant_id": grant_id,
                **accepted_ref.as_dict(),
            },
            manifest_update={
                "canonical_resource_id": canonical_resource_id,
                "revision": revision_number,
            },
            metadata=plan_metadata,
        )
        with self.scope_directory.store.lock():
            self._require_current_project_collective_scope(
                project_id=project_id,
                governed_scope_ref=governed_scope_ref,
                scope_acl_version=scope_acl_version,
                scope_lifecycle_epoch=scope_lifecycle_epoch,
                access_principals=access_principals,
            )
            try:
                journal = self._execute_plan(plan)
            except CommitConflictError as exc:
                raise GeneratedAssetConflictError(str(exc)) from exc
        return dict(journal["receipt_payload"])

    def _require_current_project_collective_scope(
        self,
        *,
        project_id: str,
        governed_scope_ref: str,
        scope_acl_version: int,
        scope_lifecycle_epoch: int,
        access_principals: Sequence[str],
    ) -> None:
        if self.scope_directory is None:
            raise GeneratedAssetAuthorizationError(
                "project_collective_scope_directory_required"
            )
        current = self.scope_directory.get_governed_scope(
            governed_scope_ref
        )
        expected_principals = sorted(
            {str(item) for item in access_principals if str(item)}
        )
        if (
            current is None
            or current.scope_type != "project"
            or current.subject_id != project_id
            or current.lifecycle_status != "active"
            or int(current.acl_version) != int(scope_acl_version)
            or int(current.lifecycle_epoch)
            != int(scope_lifecycle_epoch)
            or sorted(
                str(item)
                for item in current.access_principals
                if str(item)
            )
            != expected_principals
        ):
            raise GeneratedAssetConflictError(
                "project_collective_scope_binding_stale"
            )

    def recover_project_collective_generated_base(
        self,
        *,
        merge_unit_id: str,
        input_revision_set_digest: str,
        canonical_resource_id: str,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        expected_catalog_revision: int,
        expected_previous_revision: int,
        expected_previous_content_hash: str,
        committed_scope_ref: str,
        committed_scope_acl_version: int,
        committed_scope_lifecycle_epoch: int,
        committed_access_principals: Sequence[str],
        current_scope_ref: str,
        current_scope_acl_version: int,
        current_scope_lifecycle_epoch: int,
        current_access_principals: Sequence[str],
    ) -> dict[str, Any] | None:
        """Recover only the Generated head needed after a scope race.

        The old receipt is never replayed into the Progress Control Store.
        Under the current active project authority, this method proves that
        the immutable receipt belongs to the frozen merge and that its exact
        accepted revision is still the Generated current head.  A replacement
        merge can then rebind from that head without exposing the orphaned
        revision through a Progress selector.
        """

        self._validate_id(merge_unit_id, "merge_unit_id")
        self._validate_id(canonical_resource_id, "canonical_resource_id")
        self._validate_public_project_id(project_id)
        self._validate_id(feature_id, "feature_id")
        self._validate_id(work_package_id, "work_package_id")
        if re.fullmatch(
            r"sha256:[0-9a-f]{64}", str(input_revision_set_digest)
        ) is None:
            raise GeneratedAssetValidationError(
                "project_collective_input_digest_invalid"
            )
        if int(expected_previous_revision) < 0 or bool(
            expected_previous_revision
        ) != bool(expected_previous_content_hash):
            raise GeneratedAssetValidationError(
                "project_collective_recovery_base_invalid"
            )
        if int(expected_catalog_revision) < 1:
            raise GeneratedAssetValidationError(
                "project_collective_catalog_revision_invalid"
            )
        if expected_previous_content_hash and re.fullmatch(
            r"sha256:[0-9a-f]{64}", expected_previous_content_hash
        ) is None:
            raise GeneratedAssetValidationError(
                "project_collective_recovery_base_hash_invalid"
            )
        if self.scope_directory is None:
            raise GeneratedAssetAuthorizationError(
                "project_collective_scope_directory_required"
            )
        with self.scope_directory.store.lock():
            self._require_current_project_collective_scope(
                project_id=project_id,
                governed_scope_ref=current_scope_ref,
                scope_acl_version=current_scope_acl_version,
                scope_lifecycle_epoch=current_scope_lifecycle_epoch,
                access_principals=current_access_principals,
            )
            receipt = self._validated_project_collective_terminal_receipt(
                merge_unit_id=merge_unit_id,
                input_revision_set_digest=input_revision_set_digest,
                canonical_resource_id=canonical_resource_id,
                project_id=project_id,
                feature_id=feature_id,
                work_package_id=work_package_id,
                expected_catalog_revision=expected_catalog_revision,
                expected_previous_revision=expected_previous_revision,
                expected_previous_content_hash=(
                    expected_previous_content_hash
                ),
                committed_scope_ref=committed_scope_ref,
                committed_scope_acl_version=(
                    committed_scope_acl_version
                ),
                committed_scope_lifecycle_epoch=(
                    committed_scope_lifecycle_epoch
                ),
                committed_access_principals=(
                    committed_access_principals
                ),
            )
        if receipt is None:
            return None
        return {
            "generated_base_note_revision": int(
                receipt["accepted_canonical_revision"]
            ),
            "generated_base_note_content_hash": str(
                receipt["accepted_canonical_content_hash"]
            ),
        }

    def _validated_project_collective_terminal_receipt(
        self,
        *,
        merge_unit_id: str,
        input_revision_set_digest: str,
        canonical_resource_id: str,
        project_id: str,
        feature_id: str,
        work_package_id: str,
        expected_catalog_revision: int,
        expected_previous_revision: int,
        expected_previous_content_hash: str,
        committed_scope_ref: str,
        committed_scope_acl_version: int,
        committed_scope_lifecycle_epoch: int,
        committed_access_principals: Sequence[str],
    ) -> dict[str, Any] | None:
        terminal = self.coordinator.read_terminal_receipt(
            merge_unit_id,
            proposal_payload_hash=input_revision_set_digest,
        )
        if terminal is None:
            return None
        receipt = dict(terminal["receipt_payload"])
        accepted_revision = int(
            receipt.get("accepted_canonical_revision", 0) or 0
        )
        accepted_hash = str(
            receipt.get("accepted_canonical_content_hash", "")
        )
        grant_id = _grant_id(committed_scope_ref)
        if (
            str(receipt.get("merge_unit_id", "")) != merge_unit_id
            or str(receipt.get("input_revision_set_digest", ""))
            != input_revision_set_digest
            or str(receipt.get("route_scope", ""))
            != PUBLIC_PROJECT_WORK_ROUTE_SCOPE
            or str(receipt.get("canonical_resource_id", ""))
            != canonical_resource_id
            or str(receipt.get("project_id", "")) != project_id
            or str(receipt.get("feature_id", "")) != feature_id
            or str(receipt.get("work_package_id", ""))
            != work_package_id
            or int(receipt.get("catalog_revision", 0) or 0)
            != int(expected_catalog_revision)
            or int(receipt.get("previous_canonical_revision", -1))
            != int(expected_previous_revision)
            or str(
                receipt.get("previous_canonical_content_hash", "")
            )
            != expected_previous_content_hash
            or str(receipt.get("scope_ref", ""))
            != committed_scope_ref
            or str(receipt.get("grant_id", "")) != grant_id
            or str(receipt.get("outcome", "")) != "completed"
            or accepted_revision < 1
            or re.fullmatch(r"sha256:[0-9a-f]{64}", accepted_hash)
            is None
        ):
            raise GeneratedAssetConflictError(
                "project_collective_terminal_receipt_identity_mismatch"
            )
        manifest, _manifest_hash = self._read_active_json_with_hash(
            self._manifest_target(canonical_resource_id),
            None,
        )
        heads, _heads_hash = self._read_active_json_with_hash(
            self._heads_target(canonical_resource_id),
            {
                "canonical_resource_id": canonical_resource_id,
                "generation": 0,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {},
            },
        )
        manifest_value = dict(manifest) if isinstance(manifest, Mapping) else {}
        revision_ref = dict(manifest_value.get("revision_ref", {}))
        partition = dict(manifest_value.get("acl_partition", {}))
        if (
            not isinstance(manifest, Mapping)
            or manifest.get("route_scope")
            != PUBLIC_PROJECT_WORK_ROUTE_SCOPE
            or manifest.get("canonical_resource_id")
            != canonical_resource_id
            or manifest.get("project_id") != project_id
            or manifest.get("feature_id") != feature_id
            or manifest.get("work_package_id") != work_package_id
            or int(manifest.get("catalog_revision", 0) or 0)
            != int(expected_catalog_revision)
            or manifest.get("governed_scope_ref") != committed_scope_ref
            or int(manifest.get("latest_canonical_revision", 0) or 0)
            != accepted_revision
            or int(
                revision_ref.get("resolved_canonical_revision", 0) or 0
            )
            != accepted_revision
            or str(revision_ref.get("canonical_content_hash", ""))
            != accepted_hash
            or partition.get("kind") != "project"
            or partition.get("scope_ref") != committed_scope_ref
            or int(partition.get("acl_version", 0) or 0)
            != int(committed_scope_acl_version)
            or int(partition.get("lifecycle_epoch", 0) or 0)
            != int(committed_scope_lifecycle_epoch)
            or sorted(
                str(item)
                for item in partition.get("access_principals", [])
                if str(item)
            )
            != sorted(
                {
                    str(item)
                    for item in committed_access_principals
                    if str(item)
                }
            )
            or heads.get("latest_owner") is not None
            or heads.get("latest_owner_confirmed") is not None
        ):
            raise GeneratedAssetConflictError(
                "project_collective_recovery_canonical_identity_mismatch"
            )
        shared = dict(heads.get("latest_shared", {}))
        if set(shared) != {grant_id}:
            raise GeneratedAssetConflictError(
                "project_collective_recovery_shared_head_mismatch"
            )
        current_ref = dict(shared[grant_id])
        expected_principals = sorted(
            {
                str(item)
                for item in committed_access_principals
                if str(item)
            }
        )
        if (
            int(current_ref.get("canonical_revision", 0) or 0)
            != accepted_revision
            or str(current_ref.get("canonical_content_hash", ""))
            != accepted_hash
            or str(current_ref.get("scope_ref", ""))
            != committed_scope_ref
            or int(current_ref.get("acl_version", 0) or 0)
            != int(committed_scope_acl_version)
            or int(
                current_ref.get("scope_lifecycle_epoch", 0) or 0
            )
            != int(committed_scope_lifecycle_epoch)
            or sorted(
                str(item)
                for item in current_ref.get("access_principals", [])
                if str(item)
            )
            != expected_principals
            or str(current_ref.get("state", "")) != "active"
        ):
            raise GeneratedAssetConflictError(
                "project_collective_recovery_head_advanced"
            )
        return receipt

    def read_project_collective_revision(
        self,
        principal: AuthenticatedPrincipal,
        *,
        canonical_resource_id: str,
        exact_revision: int,
        expected_content_hash: str,
        scope_ref: str,
        grant_id: str,
    ) -> dict[str, Any]:
        """Read a Progress Note only after its dedicated selector was checked."""

        self._require_principal(principal)
        manifest = self.get_manifest(canonical_resource_id)
        if (
            not manifest
            or manifest.get("lifecycle_status", "active") != "active"
            or manifest.get("route_scope")
            != PUBLIC_PROJECT_WORK_ROUTE_SCOPE
            or manifest.get("requires_public_project_work_selector") is not True
        ):
            raise FileNotFoundError("public_project_work_note_not_found")
        self._authorize_manifest(
            principal,
            manifest,
            "read",
            scope_ref=scope_ref,
            allow_needs_refresh=False,
        )
        metadata = self.get_revision_metadata(
            canonical_resource_id, int(exact_revision)
        )
        access = self.get_revision_access(
            canonical_resource_id, int(exact_revision)
        )
        if not metadata or not access:
            raise FileNotFoundError(
                "public_project_work_note_revision_not_found"
            )
        self._authorize_revision(
            principal,
            manifest,
            metadata,
            access,
            scope_ref=scope_ref,
            grant_id=grant_id,
        )
        content_hash = str(metadata.get("canonical_content_hash", ""))
        if content_hash != expected_content_hash:
            raise GeneratedAssetConflictError(
                "public_project_work_note_selector_hash_mismatch"
            )
        target = self._revision_body_target(
            canonical_resource_id, int(exact_revision), content_hash
        )
        try:
            content = self.coordinator.read_committed_bytes(target).decode(
                "utf-8"
            )
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                "public_project_work_note_body_not_committed"
            ) from exc
        if sha256_text(content) != content_hash:
            raise GeneratedAssetConflictError(
                "public_project_work_note_body_corrupt"
            )
        return {
            "status": "readable_now",
            "canonical_resource_id": canonical_resource_id,
            "resolved_revision": int(exact_revision),
            "content_hash": content_hash,
            "scope_ref": scope_ref,
            "grant_id": grant_id,
            "content": content,
        }

    def list_generated_route_assets(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str,
        resource_type: str = "",
        governed_scope_ref: str = "",
        cursor: int = 0,
        limit: int = 100,
        catalog_snapshot_id: str = "",
        shared_only: bool = False,
        owner_sync_only: bool = False,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        self._validate_id(route_scope, "route_scope")
        page_limit = max(1, min(int(limit), 500))
        if int(cursor) < 0:
            raise GeneratedAssetValidationError("generated_catalog_cursor_invalid")
        if not catalog_snapshot_id:
            if int(cursor) != 0:
                raise GeneratedCatalogGapError("generated_catalog_snapshot_required")
            catalog = self._catalog(route_scope)
            items: list[dict[str, Any]] = []
            for entry in catalog.get("entries", []):
                if resource_type and entry.get("resource_type") != resource_type:
                    continue
                if owner_sync_only:
                    partition = dict(entry.get("acl_partition", {}))
                    if (
                        entry.get("route_scope") != "user_distillation"
                        or partition.get("kind") != "project"
                        or entry.get("owner_user_id") != principal.user_id
                    ):
                        continue
                projections = self._catalog_projections_for_principal(
                    principal,
                    entry,
                    governed_scope_ref=governed_scope_ref,
                    shared_only=shared_only,
                )
                items.extend(
                    self._owner_sync_catalog_projection(item)
                    if owner_sync_only
                    else item
                    for item in projections
                )
            items.sort(key=lambda item: str(item.get("canonical_resource_id", "")))
            catalog_snapshot_id = f"catalog_{uuid.uuid4().hex}"
            snapshot = {
                "catalog_snapshot_id": catalog_snapshot_id,
                "route_scope": route_scope,
                "principal_partition": self._principal_partition(principal),
                "shared_only": bool(shared_only),
                "owner_sync_only": bool(owner_sync_only),
                "resource_type": resource_type,
                "governed_scope_ref": governed_scope_ref,
                "reconciliation_high_watermark": int(catalog.get("high_watermark", 0) or 0),
                "items": items,
                "created_at": now_iso(),
                "created_at_epoch": time.time(),
            }
            self._write_snapshot(catalog_snapshot_id, snapshot)
        else:
            snapshot = self._read_snapshot(catalog_snapshot_id)
            if not snapshot:
                raise GeneratedCatalogGapError("generated_catalog_snapshot_expired")
            if (
                snapshot.get("route_scope") != route_scope
                or snapshot.get("principal_partition") != self._principal_partition(principal)
                or bool(snapshot.get("shared_only", False)) != bool(shared_only)
                or bool(snapshot.get("owner_sync_only", False))
                != bool(owner_sync_only)
                or str(snapshot.get("resource_type", "")) != resource_type
                or str(snapshot.get("governed_scope_ref", ""))
                != governed_scope_ref
            ):
                raise GeneratedAssetAuthorizationError("generated_catalog_snapshot_partition_mismatch")
        items = list(snapshot.get("items", []))
        start = int(cursor)
        page: list[dict[str, Any]] = []
        scan_cursor = start
        while scan_cursor < len(items) and len(page) < page_limit:
            snapshot_item = items[scan_cursor]
            scan_cursor += 1
            current = self._reauthorize_catalog_snapshot_projection(
                principal,
                snapshot_item,
                governed_scope_ref=governed_scope_ref,
                shared_only=shared_only,
                owner_sync_only=owner_sync_only,
            )
            if current is not None:
                page.append(current)
        return {
            "items": page,
            "cursor": start,
            "next_cursor": scan_cursor if scan_cursor < len(items) else None,
            "catalog_snapshot_id": catalog_snapshot_id,
            "reconciliation_high_watermark": int(snapshot.get("reconciliation_high_watermark", 0)),
            "owner_sync_only": bool(owner_sync_only),
        }

    def _reauthorize_catalog_snapshot_projection(
        self,
        principal: AuthenticatedPrincipal,
        snapshot_item: Any,
        *,
        governed_scope_ref: str,
        shared_only: bool,
        owner_sync_only: bool,
    ) -> dict[str, Any] | None:
        """Re-authorize a stable catalog projection before every page read."""

        if not isinstance(snapshot_item, Mapping):
            return None
        canonical_id = str(snapshot_item.get("canonical_resource_id", ""))
        try:
            manifest = self.get_manifest(canonical_id)
        except (GeneratedAssetValidationError, OSError, ValueError):
            return None
        if not isinstance(manifest, Mapping):
            return None
        current = self._catalog_projections_for_principal(
            principal,
            manifest,
            governed_scope_ref=governed_scope_ref,
            shared_only=shared_only,
        )
        if owner_sync_only:
            current = [
                self._owner_sync_catalog_projection(item) for item in current
            ]
        encoded_snapshot = _canonical_json(dict(snapshot_item))
        exact = [
            item
            for item in current
            if _canonical_json(item) == encoded_snapshot
        ]
        return exact[0] if len(exact) == 1 else None

    def search_resources(
        self,
        principal: AuthenticatedPrincipal,
        *,
        query: str = "",
        scope: str = "all",
        limit: int = 10,
        route_scopes: Sequence[str] = ("design_thinking",),
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Search committed Generated indexes and return exact read selectors.

        The generic resource registry is not a Generated writer or index.  A
        result is emitted only when the caller can discover exactly one
        current head/grant for the canonical id and the immutable search
        generation describes that same revision.  Ambiguous bare canonical
        ids and stale index documents fail closed.
        """

        self._require_principal(principal)
        page_limit = max(1, min(100, int(limit)))
        required_scope_refs = (
            None
            if required_governed_scope_refs is None
            else tuple(
                sorted(
                    {
                        str(item).strip()
                        for item in required_governed_scope_refs
                        if str(item).strip()
                    }
                )
            )
        )
        normalized_routes = tuple(
            dict.fromkeys(str(item).strip() for item in route_scopes)
        )
        if not normalized_routes or any(
            not _SAFE_ID.fullmatch(item) for item in normalized_routes
        ):
            raise GeneratedAssetValidationError(
                "generated_search_route_scope_invalid"
            )
        if any(
            not _generated_route_search_enabled(item)
            for item in normalized_routes
        ):
            raise GeneratedAssetValidationError(
                "generated_search_route_scope_not_indexed"
            )
        lexical_terms = _generated_search_lexical_terms(query)
        posting_terms = lexical_terms
        candidates: list[tuple[int, dict[str, Any]]] = []
        versions: list[str] = []
        candidate_ids_seen: set[str] = set()
        candidate_scanned = 0
        candidate_total_hint = 0
        truncated = False
        for route_scope in normalized_routes:
            pointer = self._read_active_json(
                self._search_pointer_target(route_scope),
                {},
            )
            generation_id = str(pointer.get("generation_id", ""))
            versions.append(
                f"{route_scope}:{int(pointer.get('catalog_high_watermark', 0) or 0)}:{generation_id}"
            )
            if (
                not generation_id
                or pointer.get("index_schema_version")
                != GENERATED_SEARCH_INDEX_SCHEMA
            ):
                if self._generated_search_source_materialized(route_scope):
                    return self._generated_search_unavailable_result(
                        principal,
                        versions,
                        reason=(
                            f"generated_search_generation_unavailable:"
                            f"{route_scope}"
                        ),
                    )
                continue
            remaining = max(
                0,
                _GENERATED_SEARCH_CANDIDATE_BUDGET
                - candidate_scanned,
            )
            if remaining == 0:
                if int(pointer.get("document_count", 0) or 0) > 0:
                    truncated = True
                continue
            route_candidates = self._generated_search_candidate_ids(
                route_scope=route_scope,
                generation_id=generation_id,
                principal=principal,
                posting_terms=posting_terms,
                limit=remaining,
                required_governed_scope_refs=required_scope_refs,
            )
            candidate_total_hint += int(
                route_candidates.get("candidate_total_hint", 0) or 0
            )
            truncated = truncated or bool(
                route_candidates.get("truncated", False)
            )
            for canonical_id in route_candidates["canonical_resource_ids"]:
                if canonical_id in candidate_ids_seen:
                    continue
                candidate_ids_seen.add(canonical_id)
                candidate_scanned += 1
                entry = self.get_manifest(canonical_id)
                if not isinstance(entry, Mapping):
                    continue
                if entry.get("route_scope") != route_scope:
                    continue
                if entry.get("lifecycle_status", "active") != "active":
                    continue
                selectors = self._search_selectors_for_entry(
                    principal,
                    entry,
                )
                selectors = [
                    selector
                    for selector in selectors
                    if self._generated_scope_matches(
                        scope,
                        selector,
                        required_governed_scope_refs=(
                            required_scope_refs
                        ),
                    )
                ]
                # One resource id cannot carry two different grants/revisions
                # through the generic resource API.  Specialized catalog APIs
                # retain the full multi-scope result set.  An exact workspace
                # scope is allowed to disambiguate before this fail-closed
                # check.
                if len(selectors) != 1:
                    continue
                selector = selectors[0]
                document = self._read_active_json(
                    self._search_document_target(
                        route_scope,
                        generation_id,
                        canonical_id,
                    ),
                    None,
                )
                if not isinstance(document, Mapping):
                    continue
                if (
                    document.get("canonical_resource_id") != canonical_id
                    or document.get("route_scope") != route_scope
                    or int(document.get("canonical_revision", 0) or 0)
                    != int(selector["exact_revision"])
                    or str(document.get("canonical_content_hash", ""))
                    != str(selector["content_hash"])
                ):
                    continue
                searchable = _canonical_json(
                    {
                        "subject": document.get("subject", ""),
                        "summary": document.get("summary", ""),
                        "evolution_excerpt": document.get(
                            "evolution_excerpt", ""
                        ),
                        "module_terms": document.get("module_terms", []),
                        "tags": document.get("tags", []),
                        "intents": document.get("intents", []),
                        "question_types": document.get(
                            "question_types", []
                        ),
                        "design_domain": document.get(
                            "design_domain", ""
                        ),
                        "object_kind": document.get("object_kind", ""),
                        "object_level": document.get("object_level", ""),
                        "parent_object_key": document.get(
                            "parent_object_key", ""
                        ),
                        "design_object_key": document.get(
                            "design_object_key", ""
                        ),
                        "canonical_name": document.get(
                            "canonical_name", ""
                        ),
                        "object_aliases": document.get(
                            "object_aliases", []
                        ),
                    }
                ).casefold()
                score = sum(
                    1 for token in lexical_terms if token in searchable
                )
                if lexical_terms and score == 0:
                    continue
                projection = self._generated_resource_projection(
                    principal,
                    entry,
                    document,
                    selector,
                )
                projection["design_artifact_members"] = [
                    _json_clone(item)
                    for item in document.get("artifact_members", [])
                    if isinstance(item, Mapping)
                ]
                projection["design_artifact_member_count"] = int(
                    document.get("artifact_member_count", 0) or 0
                )
                projection["design_artifact_members_truncated"] = bool(
                    document.get("artifact_members_truncated", False)
                )
                projection["exact_selector"] = (
                    validate_exact_resource_selector(
                        {
                            "selector_version": (
                                EXACT_RESOURCE_SELECTOR_VERSION
                            ),
                            "plane": "generated",
                            "resource_id": canonical_id,
                            "canonical_resource_id": canonical_id,
                            "canonical_revision": int(
                                selector["exact_revision"]
                            ),
                            "content_digest": str(
                                selector["content_hash"]
                            ),
                            "scope_ref": str(
                                selector.get("scope_ref", "")
                            ),
                            "grant_id": str(
                                selector.get("grant_id", "")
                            ),
                        },
                        expected_resource_id=canonical_id,
                    )
                )
                projection["score"] = float(score or 1)
                projection["recommend_reason"] = (
                    "canonical_generated_exact_revision_match"
                )
                candidates.append((score, projection))
        candidates.sort(
            key=lambda item: (
                -item[0],
                str(item[1].get("title", "")),
                str(item[1].get("resource_id", "")),
            )
        )
        return {
            "status": "ok",
            "resources": [item[1] for item in candidates[:page_limit]],
            "candidate_pool_size": len(candidates),
            "candidate_scan_budget": _GENERATED_SEARCH_CANDIDATE_BUDGET,
            "candidate_scanned": candidate_scanned,
            "candidate_total_hint": candidate_total_hint,
            "truncated": truncated,
            "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
            "search_engine": "canonical_generated_route_postings_index",
            "catalog_version": "generated:" + "|".join(versions),
            "permission_version": self._principal_partition(principal),
            "rerank": {
                "used": False,
                "reason": "deterministic_generated_index_search",
            },
        }

    def _generated_search_source_materialized(
        self,
        route_scope: str,
    ) -> bool:
        try:
            catalog = self._catalog(route_scope)
        except Exception:
            # An unreadable source catalog is never equivalent to an empty
            # catalog; force the caller into the retryable unavailable state.
            return True
        return bool(
            int(catalog.get("high_watermark", 0) or 0) > 0
            or catalog.get("entries", [])
        )

    def _generated_search_unavailable_result(
        self,
        principal: AuthenticatedPrincipal,
        versions: Sequence[str],
        *,
        reason: str,
    ) -> dict[str, Any]:
        return {
            "status": "index_unavailable",
            "reason": reason,
            "retryable": True,
            "resources": [],
            "candidate_pool_size": 0,
            "candidate_scan_budget": _GENERATED_SEARCH_CANDIDATE_BUDGET,
            "candidate_scanned": 0,
            "candidate_total_hint": 0,
            "truncated": False,
            "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
            "search_engine": "canonical_generated_route_postings_index",
            "catalog_version": "generated:" + "|".join(versions),
            "permission_version": self._principal_partition(principal),
            "rerank": {
                "used": False,
                "reason": "generated_search_index_unavailable",
            },
        }

    def search_meta(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scopes: Sequence[str] = ("design_thinking",),
    ) -> dict[str, Any]:
        self._require_principal(principal)
        versions: list[str] = []
        for raw_scope in dict.fromkeys(str(item).strip() for item in route_scopes):
            self._validate_id(raw_scope, "route_scope")
            if not _generated_route_search_enabled(raw_scope):
                raise GeneratedAssetValidationError(
                    "generated_search_route_scope_not_indexed"
                )
            pointer = self._read_active_json(
                self._search_pointer_target(raw_scope),
                {},
            )
            generation_id = str(pointer.get("generation_id", ""))
            versions.append(
                f"{raw_scope}:{int(pointer.get('catalog_high_watermark', 0) or 0)}:"
                f"{generation_id}"
            )
            if (
                not generation_id
                or pointer.get("index_schema_version")
                != GENERATED_SEARCH_INDEX_SCHEMA
            ) and self._generated_search_source_materialized(raw_scope):
                return {
                    "status": "index_unavailable",
                    "reason": (
                        "generated_search_generation_unavailable:"
                        f"{raw_scope}"
                    ),
                    "retryable": True,
                    "catalog_version": "generated:" + "|".join(versions),
                    "permission_version": self._principal_partition(
                        principal
                    ),
                    "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
                }
        return {
            "status": "ok",
            "reason": "",
            "retryable": False,
            "catalog_version": "generated:" + "|".join(versions),
            "permission_version": self._principal_partition(principal),
            "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
        }

    def resolve_design_subject_identity_catalog(
        self,
        principal: AuthenticatedPrincipal,
        *,
        governed_scope_ref: str,
        max_resources: int = _DESIGN_IDENTITY_CATALOG_SCAN_LIMIT,
    ) -> dict[str, Any]:
        """Return the complete ACL-visible Design identity catalog.

        This is an authority lookup, not Recall.  It fixes one immutable
        Generated search generation, enumerates every resource in the
        caller's exact current scope partition, and re-authorizes every exact
        selector against the current canonical manifest and revision access
        record.  Sparse lexical postings are intentionally not consulted.

        The method either returns a complete visible catalog or raises.  A
        caller must therefore map every exception to ``partial``; an error is
        never evidence that an identity was not obtained.
        """

        self._require_principal(principal)
        scope_ref = str(governed_scope_ref).strip()
        if not scope_ref:
            raise GeneratedAssetValidationError(
                "design_identity_governed_scope_required"
            )
        scan_limit = max(1, min(int(max_resources), 50_000))
        route_scope = "design_thinking"

        scope_fence: dict[str, Any]
        if self.scope_directory is not None:
            authorized = self.scope_directory.collect_authorized_governed_scopes(
                principal,
                "read",
                max_records=scan_limit,
            )
            matching_scopes = [
                dict(item)
                for item in authorized.get("items", [])
                if isinstance(item, Mapping)
                and str(item.get("scope_ref", "")) == scope_ref
            ]
            if len(matching_scopes) != 1:
                raise GovernanceAuthorizationError(
                    "design_identity_governed_scope_not_authorized"
                )
            scope = matching_scopes[0]
            acl_version = int(scope.get("acl_version", 0) or 0)
            lifecycle_epoch = int(scope.get("lifecycle_epoch", 0) or 0)
            partition = _generated_scope_partition(
                scope_ref,
                acl_version,
                lifecycle_epoch,
            )
            if not partition:
                raise GovernanceConflictError(
                    "design_identity_governed_scope_fence_invalid"
                )
            partitions = [partition]
            scope_fence = {
                "scope_catalog_revision": int(
                    authorized.get("catalog_revision", 0) or 0
                ),
                "scope_ref": scope_ref,
                "acl_version": acl_version,
                "lifecycle_epoch": lifecycle_epoch,
            }
        else:
            # Standalone repositories do not own a Scope Directory.  Their
            # immutable index still records the exact scope/principal grant,
            # and _search_selectors_for_entry performs the final grant check.
            partitions = [
                f"access-scope:{scope_ref}:user:{principal.user_id}",
                f"access-scope:{scope_ref}:team:{principal.team_id}",
            ]
            scope_fence = {
                "scope_catalog_revision": 0,
                "scope_ref": scope_ref,
                "acl_version": 0,
                "lifecycle_epoch": 0,
            }

        def current_scope_fence() -> dict[str, Any]:
            if self.scope_directory is None:
                return dict(scope_fence)
            current = (
                self.scope_directory.collect_authorized_governed_scopes(
                    principal,
                    "read",
                    max_records=scan_limit,
                )
            )
            matches = [
                dict(item)
                for item in current.get("items", [])
                if isinstance(item, Mapping)
                and str(item.get("scope_ref", "")) == scope_ref
            ]
            if len(matches) != 1:
                raise GovernanceAuthorizationError(
                    "design_identity_governed_scope_not_authorized"
                )
            selected = matches[0]
            return {
                "scope_catalog_revision": int(
                    current.get("catalog_revision", 0) or 0
                ),
                "scope_ref": scope_ref,
                "acl_version": int(selected.get("acl_version", 0) or 0),
                "lifecycle_epoch": int(
                    selected.get("lifecycle_epoch", 0) or 0
                ),
            }

        catalog_before = self._catalog(route_scope)
        pointer_before = self._read_active_json(
            self._search_pointer_target(route_scope),
            {},
        )
        generation_id = str(pointer_before.get("generation_id", ""))
        active_entries = [
            item
            for item in catalog_before.get("entries", [])
            if isinstance(item, Mapping)
            and item.get("lifecycle_status", "active") == "active"
        ]
        if not generation_id:
            if active_entries:
                raise GeneratedAssetConflictError(
                    "design_identity_generation_unavailable"
                )
            if (
                _canonical_json(catalog_before)
                != _canonical_json(self._catalog(route_scope))
                or _canonical_json(pointer_before)
                != _canonical_json(
                    self._read_active_json(
                        self._search_pointer_target(route_scope),
                        {},
                    )
                )
                or current_scope_fence() != scope_fence
            ):
                raise GovernanceConflictError(
                    "design_identity_empty_catalog_fence_changed"
                )
            permission_version = sha256_text(
                _canonical_json(
                    {
                        "principal_partition": self._principal_partition(
                            principal
                        ),
                        **scope_fence,
                    }
                )
            )
            return {
                "status": "ok",
                "reason": "",
                "resources": [],
                "candidate_scanned": 0,
                "candidate_total_hint": 0,
                "truncated": False,
                "catalog_version": (
                    "generated:design_thinking:"
                    f"{int(catalog_before.get('catalog_revision', 0) or 0)}:"
                    f"{int(catalog_before.get('high_watermark', 0) or 0)}"
                ),
                "permission_version": permission_version,
                "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
                "index_generation": "generated:design_thinking:empty",
                "scope_fence": dict(scope_fence),
            }
        if (
            pointer_before.get("index_schema_version")
            != GENERATED_SEARCH_INDEX_SCHEMA
            or pointer_before.get("route_scope") != route_scope
            or int(pointer_before.get("catalog_high_watermark", -1))
            != int(catalog_before.get("high_watermark", 0) or 0)
        ):
            raise GeneratedAssetConflictError(
                "design_identity_pointer_catalog_mismatch"
            )

        generation = self._read_active_json(
            self._search_generation_target(route_scope, generation_id),
            None,
        )
        if (
            not isinstance(generation, Mapping)
            or generation.get("index_schema_version")
            != GENERATED_SEARCH_INDEX_SCHEMA
            or generation.get("route_scope") != route_scope
            or generation.get("generation_id") != generation_id
            or int(generation.get("document_count", -1))
            != int(pointer_before.get("document_count", -2))
        ):
            raise GeneratedAssetConflictError(
                "design_identity_generation_metadata_invalid"
            )

        try:
            index_path = self.coordinator.resolve_committed_target(
                self._search_sqlite_target(route_scope, generation_id)
            )
        except FileNotFoundError as exc:
            raise GeneratedAssetConflictError(
                "design_identity_generation_index_missing"
            ) from exc
        connection = sqlite3.connect(
            index_path.as_uri() + "?mode=ro&immutable=1",
            uri=True,
        )
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            meta = {
                str(row["key"]): str(row["value"])
                for row in connection.execute(
                    "SELECT key, value FROM search_meta"
                )
            }
            if (
                meta.get("index_schema_version")
                != GENERATED_SEARCH_INDEX_SCHEMA
                or meta.get("route_scope") != route_scope
                or meta.get("generation_id") != generation_id
            ):
                raise GeneratedAssetConflictError(
                    "design_identity_generation_index_metadata_invalid"
                )
            global_count = int(
                connection.execute(
                    "SELECT COUNT(DISTINCT resource_id) FROM resource_partitions"
                ).fetchone()[0]
                or 0
            )
            if global_count != int(generation.get("document_count", 0) or 0):
                raise GeneratedAssetConflictError(
                    "design_identity_generation_document_count_mismatch"
                )
            marks = ",".join("?" for _ in partitions)
            visible_count = int(
                connection.execute(
                    "SELECT COUNT(DISTINCT resource_id) "
                    "FROM resource_partitions "
                    f"WHERE partition_key IN ({marks})",
                    partitions,
                ).fetchone()[0]
                or 0
            )
            if visible_count > scan_limit:
                raise GeneratedAssetConflictError(
                    "design_identity_catalog_scan_limit_exceeded"
                )
            rows = connection.execute(
                "SELECT DISTINCT resource_id FROM resource_partitions "
                f"WHERE partition_key IN ({marks}) "
                "ORDER BY resource_id",
                partitions,
            ).fetchall()
            resource_ids = [str(row["resource_id"]) for row in rows]
        except sqlite3.DatabaseError as exc:
            raise GeneratedAssetConflictError(
                "design_identity_generation_index_invalid"
            ) from exc
        finally:
            connection.close()
        if len(resource_ids) != visible_count:
            raise GeneratedAssetConflictError(
                "design_identity_visible_catalog_incomplete"
            )

        resources: list[dict[str, Any]] = []
        catalog_entries = {
            str(item.get("canonical_resource_id", "")): item
            for item in active_entries
            if str(item.get("canonical_resource_id", ""))
        }
        if len(catalog_entries) != len(active_entries):
            raise GeneratedAssetConflictError(
                "design_identity_catalog_identity_invalid"
            )
        for canonical_id in resource_ids:
            catalog_entry = catalog_entries.get(canonical_id)
            entry = self.get_manifest(canonical_id)
            if (
                not isinstance(catalog_entry, Mapping)
                or not isinstance(entry, Mapping)
                or entry.get("lifecycle_status", "active") != "active"
                or entry.get("route_scope") != route_scope
                or entry.get("resource_type") != "design_evolution"
                or _canonical_json(dict(entry))
                != _canonical_json(dict(catalog_entry))
                or int(entry.get("latest_canonical_revision", 0) or 0)
                != int(
                    catalog_entry.get("latest_canonical_revision", 0) or 0
                )
            ):
                raise GeneratedAssetConflictError(
                    "design_identity_canonical_manifest_mismatch"
                )
            document = self._read_active_json(
                self._search_document_target(
                    route_scope,
                    generation_id,
                    canonical_id,
                ),
                None,
            )
            if (
                not isinstance(document, Mapping)
                or document.get("canonical_resource_id") != canonical_id
                or document.get("route_scope") != route_scope
                or document.get("resource_type") != "design_evolution"
            ):
                raise GeneratedAssetConflictError(
                    "design_identity_generation_document_invalid"
                )
            selectors = [
                item
                for item in self._search_selectors_for_entry(principal, entry)
                if str(item.get("scope_ref", "")) == scope_ref
            ]
            matching_selectors = [
                item
                for item in selectors
                if int(item.get("exact_revision", 0) or 0)
                == int(document.get("canonical_revision", 0) or 0)
                and str(item.get("content_hash", ""))
                == str(document.get("canonical_content_hash", ""))
            ]
            if not matching_selectors:
                raise GeneratedAssetConflictError(
                    "design_identity_exact_selector_unavailable"
                )
            for selector in matching_selectors:
                revision = int(selector["exact_revision"])
                metadata = self.get_revision_metadata(canonical_id, revision)
                snapshot = (
                    metadata.get("revision_manifest_snapshot")
                    if isinstance(metadata, Mapping)
                    else None
                )
                if (
                    not isinstance(snapshot, Mapping)
                    or snapshot.get("route_scope") != route_scope
                    or snapshot.get("resource_type") != "design_evolution"
                ):
                    raise GeneratedAssetConflictError(
                        "design_identity_revision_manifest_invalid"
                    )
                search_projection = snapshot.get("search_projection", {})
                search_projection = (
                    dict(search_projection)
                    if isinstance(search_projection, Mapping)
                    else {}
                )
                identity_source = {**dict(snapshot), **search_projection}
                object_key = str(
                    identity_source.get("design_object_key", "")
                ).strip()
                canonical_name = str(
                    identity_source.get("canonical_name", "")
                ).strip()
                raw_aliases = identity_source.get("object_aliases", [])
                document_aliases = document.get("object_aliases", [])
                if (
                    not object_key
                    or not canonical_name
                    or not isinstance(raw_aliases, list)
                    or not isinstance(document_aliases, list)
                    or any(
                        not isinstance(item, str) or not item.strip()
                        for item in raw_aliases
                    )
                    or str(document.get("design_object_key", "")).strip()
                    != object_key
                    or str(document.get("canonical_name", "")).strip()
                    != canonical_name
                    or sorted(
                        str(item).strip()
                        for item in document_aliases
                    )
                    != sorted(str(item).strip() for item in raw_aliases)
                ):
                    raise GeneratedAssetConflictError(
                        "design_identity_projection_mismatch"
                    )
                exact_selector = validate_exact_resource_selector(
                    {
                        "selector_version": EXACT_RESOURCE_SELECTOR_VERSION,
                        "plane": "generated",
                        "resource_id": canonical_id,
                        "canonical_resource_id": canonical_id,
                        "canonical_revision": revision,
                        "content_digest": str(selector["content_hash"]),
                        "scope_ref": scope_ref,
                        "grant_id": str(selector.get("grant_id", "")),
                    },
                    expected_resource_id=canonical_id,
                )
                projected_metadata = {
                    key: _json_clone(value)
                    for key, value in identity_source.items()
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
                projected_metadata["governed_scope_ref"] = scope_ref
                resources.append(
                    {
                        "resource_id": canonical_id,
                        "resource_type": "design_evolution",
                        "governed_scope_ref": scope_ref,
                        "design_object_key": object_key,
                        "canonical_name": canonical_name,
                        "object_aliases": [
                            str(item).strip() for item in raw_aliases
                        ],
                        "source": {"metadata": projected_metadata},
                        "exact_selector": exact_selector,
                    }
                )
                if len(resources) > scan_limit:
                    raise GeneratedAssetConflictError(
                        "design_identity_catalog_scan_limit_exceeded"
                    )

        catalog_after = self._catalog(route_scope)
        pointer_after = self._read_active_json(
            self._search_pointer_target(route_scope),
            {},
        )
        if (
            _canonical_json(catalog_before) != _canonical_json(catalog_after)
            or _canonical_json(pointer_before) != _canonical_json(pointer_after)
            or current_scope_fence() != scope_fence
        ):
            raise GeneratedAssetConflictError(
                "design_identity_generation_changed"
            )
        permission_version = sha256_text(
            _canonical_json(
                {
                    "principal_partition": self._principal_partition(principal),
                    **scope_fence,
                }
            )
        )
        return {
            "status": "ok",
            "reason": "",
            "resources": resources,
            "candidate_scanned": len(resource_ids),
            "candidate_total_hint": visible_count,
            "truncated": False,
            "catalog_version": (
                "generated:design_thinking:"
                f"{int(catalog_before.get('catalog_revision', 0) or 0)}:"
                f"{int(catalog_before.get('high_watermark', 0) or 0)}"
            ),
            "permission_version": permission_version,
            "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
            "index_generation": (
                f"generated:design_thinking:{generation_id}"
            ),
            "scope_fence": dict(scope_fence),
        }

    def inspect_user_contributions(
        self,
        principal: AuthenticatedPrincipal,
        target_user_id: str,
        *,
        limit: int = 20,
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Return ACL-visible Design canonicals attributed to one user.

        Recall is target-specific inside immutable ACL partitions, preventing
        unrelated Design assets from starving the contributor's candidate
        budget.  Every hit is then rechecked against the current authoritative
        binding receipts, head/grant, immutable document revision and scope.
        """

        self._require_principal(principal)
        normalized_target = str(target_user_id).strip().casefold()
        if not _SAFE_ID.fullmatch(normalized_target):
            raise GeneratedAssetValidationError(
                "generated_contributor_user_id_invalid"
            )
        page_limit = max(1, min(50, int(limit)))
        route_scope = "design_thinking"
        pointer = self._read_active_json(
            self._search_pointer_target(route_scope), {}
        )
        generation_id = str(pointer.get("generation_id", ""))
        catalog_version = (
            f"generated:{route_scope}:"
            f"{int(pointer.get('catalog_high_watermark', 0) or 0)}:"
            f"{generation_id}"
        )
        if (
            not generation_id
            or pointer.get("index_schema_version")
            != GENERATED_SEARCH_INDEX_SCHEMA
        ):
            source_materialized = self._generated_search_source_materialized(
                route_scope
            )
            return {
                "status": (
                    "index_unavailable"
                    if source_materialized
                    else "not_found"
                ),
                "reason": (
                    "generated_search_generation_unavailable"
                    if source_materialized
                    else ""
                ),
                "retryable": source_materialized,
                "target_user_id": normalized_target,
                "resources": [],
                "count": 0,
                "candidate_scan_budget": (
                    _GENERATED_SEARCH_CANDIDATE_BUDGET
                ),
                "candidate_scanned": 0,
                "truncated": False,
                "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
                "catalog_version": catalog_version,
                "permission_version": self._principal_partition(
                    principal
                ),
                "source_plane": "design",
                "does_not_return_raw_text": True,
            }
        recalled = self._generated_contributor_candidate_ids(
            route_scope=route_scope,
            generation_id=generation_id,
            principal=principal,
            contributor_user_id=normalized_target,
            limit=_GENERATED_SEARCH_CANDIDATE_BUDGET,
            required_governed_scope_refs=(
                required_governed_scope_refs
            ),
        )
        visible: list[dict[str, Any]] = []
        candidate_scanned = 0
        for canonical_id in recalled["canonical_resource_ids"]:
            candidate_scanned += 1
            entry = self.get_manifest(canonical_id)
            if (
                not isinstance(entry, Mapping)
                or entry.get("route_scope") != route_scope
                or entry.get("lifecycle_status", "active") != "active"
            ):
                continue
            try:
                contributor_user_ids = _generated_contributor_user_ids(
                    entry
                )
            except GeneratedAssetValidationError:
                continue
            if normalized_target not in contributor_user_ids:
                continue
            selectors = [
                selector
                for selector in self._search_selectors_for_entry(
                    principal, entry
                )
                if self._generated_scope_matches(
                    "all",
                    selector,
                    required_governed_scope_refs=(
                        required_governed_scope_refs
                    ),
                )
            ]
            if not selectors:
                continue
            document = self._read_active_json(
                self._search_document_target(
                    route_scope,
                    generation_id,
                    canonical_id,
                ),
                None,
            )
            indexed_contributors = (
                document.get("contributor_user_ids", [])
                if isinstance(document, Mapping)
                else None
            )
            if (
                not isinstance(document, Mapping)
                or document.get("canonical_resource_id")
                != canonical_id
                or document.get("route_scope") != route_scope
                or not isinstance(indexed_contributors, list)
                or any(
                    not isinstance(value, str)
                    for value in indexed_contributors
                )
                or set(indexed_contributors)
                != set(contributor_user_ids)
            ):
                continue
            for selector in selectors:
                if (
                    int(document.get("canonical_revision", 0) or 0)
                    != int(selector["exact_revision"])
                    or str(document.get("canonical_content_hash", ""))
                    != str(selector["content_hash"])
                ):
                    continue
                projection = self._generated_resource_projection(
                    principal,
                    entry,
                    document,
                    selector,
                )
                projection["design_artifact_members"] = [
                    _json_clone(item)
                    for item in document.get("artifact_members", [])
                    if isinstance(item, Mapping)
                ]
                projection["design_artifact_member_count"] = int(
                    document.get("artifact_member_count", 0) or 0
                )
                projection["design_artifact_members_truncated"] = bool(
                    document.get("artifact_members_truncated", False)
                )
                projection["contributor_user_id"] = normalized_target
                projection["contribution_relation"] = (
                    "canonical_generated_binding"
                )
                projection["exact_selector"] = (
                    validate_exact_resource_selector(
                        {
                            "selector_version": (
                                EXACT_RESOURCE_SELECTOR_VERSION
                            ),
                            "plane": "generated",
                            "resource_id": canonical_id,
                            "canonical_resource_id": canonical_id,
                            "canonical_revision": int(
                                selector["exact_revision"]
                            ),
                            "content_digest": str(
                                selector["content_hash"]
                            ),
                            "scope_ref": str(
                                selector.get("scope_ref", "")
                            ),
                            "grant_id": str(
                                selector.get("grant_id", "")
                            ),
                        },
                        expected_resource_id=canonical_id,
                    )
                )
                visible.append(projection)
                if len(visible) > page_limit:
                    break
            if len(visible) > page_limit:
                break
        has_more = len(visible) > page_limit
        resources = visible[:page_limit]
        return {
            "status": "ok" if resources else "not_found",
            "target_user_id": normalized_target,
            "resources": resources,
            "count": len(resources),
            "candidate_scan_budget": (
                _GENERATED_SEARCH_CANDIDATE_BUDGET
            ),
            "candidate_scanned": candidate_scanned,
            "truncated": bool(recalled.get("truncated", False))
            or has_more,
            "index_kind": GENERATED_SEARCH_INDEX_SCHEMA,
            "catalog_version": catalog_version,
            "permission_version": self._principal_partition(principal),
            "source_plane": "design",
            "does_not_return_raw_text": True,
        }

    def get_visible_resource(
        self,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        *,
        exact_selector: Mapping[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        self._require_principal(principal)
        manifest = self.get_manifest(canonical_resource_id)
        if (
            not manifest
            or manifest.get("lifecycle_status", "active") != "active"
        ):
            return None
        route_scope = str(manifest.get("route_scope", ""))
        if not _generated_route_search_enabled(route_scope):
            # User cards have a richer, explicit Handbook selector contract.
            return None
        selectors = self._search_selectors_for_entry(principal, manifest)
        if exact_selector is not None:
            try:
                validated_selector = validate_exact_resource_selector(
                    exact_selector,
                    expected_resource_id=canonical_resource_id,
                )
            except (TypeError, ValueError):
                return None
            if validated_selector["plane"] != "generated":
                return None
            # Scope/grant is the authorization boundary.  If that current
            # binding is still authorized, hydrate the current projection and
            # let the HTTP exact-selector comparator report revision/hash
            # drift as ``stale``.  Filtering on the stale revision here would
            # collapse a known selected resource into ``not_found``.
            selectors = [
                item
                for item in selectors
                if str(item.get("scope_ref", ""))
                == str(validated_selector["scope_ref"])
                and str(item.get("grant_id", ""))
                == str(validated_selector["grant_id"])
            ]
        if len(selectors) != 1:
            return None
        pointer = self._read_active_json(
            self._search_pointer_target(route_scope),
            {},
        )
        generation_id = str(pointer.get("generation_id", ""))
        if (
            not generation_id
            or pointer.get("index_schema_version")
            != GENERATED_SEARCH_INDEX_SCHEMA
        ):
            return None
        document = self._read_active_json(
            self._search_document_target(
                route_scope,
                generation_id,
                canonical_resource_id,
            ),
            None,
        )
        selector = selectors[0]
        if (
            not isinstance(document, Mapping)
            or int(document.get("canonical_revision", 0) or 0)
            != int(selector["exact_revision"])
            or str(document.get("canonical_content_hash", ""))
            != str(selector["content_hash"])
        ):
            return None
        return self._generated_resource_projection(
            principal,
            manifest,
            document,
            selector,
        )

    def resolve_exact_design_artifact_member(
        self,
        principal: AuthenticatedPrincipal,
        *,
        parent_exact_selector: Mapping[str, Any],
        member_canonical_view_id: str,
    ) -> dict[str, Any]:
        """Resolve one member from the exact immutable parent revision.

        This is deliberately narrower than a Generated read.  It rechecks the
        current head/grant selected by search, but never reads the parent body.
        The member must exist in that exact revision's manifest snapshot; the
        mutable current Manifest is not allowed to supply or advance it.
        """

        self._require_principal(principal)
        if not re.fullmatch(r"cview_[A-Za-z0-9_.-]{1,185}", member_canonical_view_id):
            raise GeneratedAssetValidationError(
                "design_member_canonical_view_id_invalid"
            )
        validated = validate_exact_resource_selector(
            parent_exact_selector,
            expected_resource_id=str(
                parent_exact_selector.get("resource_id", "")
            ),
        )
        if validated["plane"] != "generated":
            raise GeneratedAssetValidationError(
                "design_member_parent_generated_selector_required"
            )
        canonical_id = str(validated["canonical_resource_id"])
        manifest = self.get_manifest(canonical_id)
        if (
            not isinstance(manifest, Mapping)
            or manifest.get("lifecycle_status", "active") != "active"
            or manifest.get("route_scope") != "design_thinking"
            or manifest.get("resource_type") != "design_evolution"
        ):
            raise GeneratedAssetAuthorizationError(
                "design_member_parent_not_available"
            )

        exact_revision = int(validated["canonical_revision"])
        exact_hash = str(validated["content_digest"])
        metadata = self.get_revision_metadata(canonical_id, exact_revision)
        if (
            not isinstance(metadata, Mapping)
            or str(metadata.get("canonical_content_hash", "")) != exact_hash
        ):
            raise GeneratedAssetConflictError(
                "design_member_parent_selector_stale"
            )

        current = self._search_selectors_for_entry(principal, manifest)
        selected = [
            item
            for item in current
            if int(item.get("exact_revision", 0) or 0) == exact_revision
            and str(item.get("content_hash", "")) == exact_hash
            and str(item.get("scope_ref", ""))
            == str(validated["scope_ref"])
            and str(item.get("grant_id", ""))
            == str(validated["grant_id"])
        ]
        if len(selected) != 1:
            if current:
                raise GeneratedAssetConflictError(
                    "design_member_parent_selector_stale"
                )
            raise GeneratedAssetAuthorizationError(
                "design_member_parent_permission_required"
            )

        snapshot = metadata.get("revision_manifest_snapshot")
        if (
            not isinstance(snapshot, Mapping)
            or snapshot.get("route_scope") != "design_thinking"
            or snapshot.get("resource_type") != "design_evolution"
        ):
            raise GeneratedAssetConflictError(
                "design_member_parent_revision_manifest_invalid"
            )
        raw_members = snapshot.get("artifact_members")
        if not isinstance(raw_members, list):
            raise GeneratedAssetConflictError(
                "design_member_parent_revision_members_invalid"
            )
        matching = []
        for raw_member in raw_members:
            if not isinstance(raw_member, Mapping):
                continue
            artifact_ref = raw_member.get("artifact_ref")
            if not isinstance(artifact_ref, Mapping):
                continue
            if str(artifact_ref.get("artifact_view_id", "")) == member_canonical_view_id:
                matching.append(raw_member)
        if len(matching) != 1:
            raise GeneratedAssetAuthorizationError(
                "design_member_not_in_exact_parent_revision"
            )
        member = matching[0]
        artifact_ref = member.get("artifact_ref")
        assert isinstance(artifact_ref, Mapping)
        parent_scope_ref = str(snapshot.get("governed_scope_ref", ""))
        digest = str(member.get("full_version_digest", ""))
        if (
            artifact_ref.get("identity_kind") != "canonical_artifact"
            or not str(artifact_ref.get("artifact_id", "")).startswith("cart_")
            or str(artifact_ref.get("artifact_view_id", ""))
            != member_canonical_view_id
            or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
            or not parent_scope_ref
            or str(member.get("governed_scope_ref", "")) != parent_scope_ref
            or (
                bool(validated["scope_ref"])
                and str(validated["scope_ref"]) != parent_scope_ref
            )
        ):
            raise GeneratedAssetConflictError(
                "design_member_parent_revision_contract_invalid"
            )
        compact = _compact_design_artifact_member(member)
        if compact is None:
            raise GeneratedAssetConflictError(
                "design_member_parent_revision_contract_invalid"
            )
        return {
            "parent_exact_selector": dict(validated),
            "member": compact,
        }

    def read_change_feed(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str,
        cursor: int,
        limit: int = 200,
        owner_sync_only: bool = False,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        state = self._feed_state(route_scope)
        floor = int(state.get("retention_floor", 1) or 1)
        high = int(state.get("high_watermark", 0) or 0)
        current = int(cursor)
        if current < floor - 1:
            return {
                "changes": [],
                "cursor": current,
                "high_watermark": high,
                "gap": True,
                "requires_catalog_reconcile": True,
                "owner_sync_only": bool(owner_sync_only),
            }
        changes: list[dict[str, Any]] = []
        stop = min(high, current + max(1, min(int(limit), 1000)))
        for change_cursor in range(current + 1, stop + 1):
            change = self._read_active_json(self._feed_change_target(route_scope, change_cursor), None)
            if not change:
                return {
                    "changes": changes,
                    "cursor": current,
                    "high_watermark": high,
                    "gap": True,
                    "requires_catalog_reconcile": True,
                    "owner_sync_only": bool(owner_sync_only),
                }
            manifest = dict(change.get("manifest", {}))
            if owner_sync_only:
                partition = dict(manifest.get("acl_partition", {}))
                if (
                    manifest.get("route_scope") != "user_distillation"
                    or partition.get("kind") != "project"
                    or manifest.get("owner_user_id") != principal.user_id
                ):
                    continue
            try:
                self._authorize_change(principal, manifest)
            except (GeneratedAssetAuthorizationError, GovernanceAuthorizationError, GovernanceConflictError):
                continue
            projected = self._project_change_for_principal(principal, change)
            changes.append(
                self._owner_sync_change_projection(projected)
                if owner_sync_only
                else projected
            )
        next_cursor = stop
        return {
            "changes": changes,
            "cursor": next_cursor,
            "next_cursor": next_cursor if next_cursor < high else None,
            "high_watermark": high,
            "gap": False,
            "requires_catalog_reconcile": False,
            "owner_sync_only": bool(owner_sync_only),
        }

    def list_open_reviews(
        self,
        principal: AuthenticatedPrincipal,
        route_scope: str,
        *,
        cursor: str = "",
        limit: int = 100,
    ) -> dict[str, Any]:
        self._require_principal(principal)
        self._validate_id(route_scope, "route_scope")
        page_limit = max(1, min(int(limit), 500))
        root = self.team_root / "proposals" / route_scope / "review"
        proposal_ids = sorted(path.stem for path in root.glob("*.json")) if root.exists() else []
        if cursor:
            proposal_ids = [item for item in proposal_ids if item > cursor]
        visible: list[dict[str, Any]] = []
        for proposal_id in proposal_ids:
            review = self._read_active_json(self._review_target(route_scope, proposal_id), None)
            if not review or review.get("owner_user_id") != principal.user_id:
                continue
            if review.get("status") != "open":
                continue
            visible.append(review)
            if len(visible) > page_limit:
                break
        page = visible[:page_limit]
        return {
            "items": page,
            "cursor": cursor,
            "next_cursor": str(page[-1]["proposal_id"]) if len(visible) > page_limit and page else None,
        }

    def commit_revision(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
        decision: GeneratedRouteDecision | Mapping[str, Any],
        *,
        _projection_retry: int = 0,
        _canonical_resource_id: str = "",
    ) -> dict[str, Any]:
        """Commit one strategy decision against the Proposal-declared base."""

        self._require_principal(principal)
        proposal_value = _json_clone(dict(proposal))
        decision_value = (
            decision
            if isinstance(decision, GeneratedRouteDecision)
            else generated_route_decision_from_mapping(decision)
        )
        self._validate_proposal(principal, proposal_value)
        try:
            require_clean_canonical_text(
                {
                    "content": decision_value.content,
                    "manifest": decision_value.manifest,
                    "search_projection": decision_value.search_projection,
                    "reason": decision_value.reason,
                },
                error_prefix="central_generated_decision_text_quality_invalid",
            )
        except ValueError as exc:
            raise GeneratedAssetTextQualityError(str(exc)) from exc
        proposal_id = str(proposal_value["proposal_id"])
        payload_hash = str(proposal_value["proposal_payload_hash"])
        terminal = self.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=payload_hash,
        )
        if terminal is not None:
            return dict(terminal["receipt_payload"])

        route_scope = str(proposal_value["route_scope"])
        canonical_id = (
            _canonical_resource_id
            or decision_value.canonical_resource_id
            or str(proposal_value.get("canonical_resource_id", ""))
            or self.allocate_canonical_resource_id()
        )
        self._validate_id(canonical_id, "canonical_resource_id")
        manifest_before, manifest_before_hash = self._read_active_json_with_hash(
            self._manifest_target(canonical_id),
            None,
        )
        heads_before, heads_before_hash = self._read_active_json_with_hash(
            self._heads_target(canonical_id),
            {
                "canonical_resource_id": canonical_id,
                "generation": 0,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {},
            },
        )
        if manifest_before:
            self._validate_existing_identity(proposal_value, manifest_before)
            self._authorize_manifest(
                principal,
                manifest_before,
                "propose",
                scope_ref=str(manifest_before.get("governed_scope_ref", "")),
            )

        head_name, grant_id = self._resolve_write_head(
            proposal_value,
            decision_value,
            manifest_before,
        )
        current_ref = self._write_head_ref(heads_before, head_name, grant_id)
        current_revision = int(current_ref.get("canonical_revision", 0) or 0) if current_ref else 0
        current_hash = str(current_ref.get("canonical_content_hash", "")) if current_ref else ""
        self._require_observed_target_is_current(
            decision_value,
            canonical_resource_id=canonical_id,
            current_ref=current_ref,
        )
        input_base_revision = int(proposal_value.get("base_canonical_revision", 0) or 0)
        input_base_hash = str(proposal_value.get("base_canonical_content_hash", ""))
        base_matches = input_base_revision == current_revision and input_base_hash == current_hash

        if decision_value.engine_action in {"bind_existing", "noop", "no_commit"}:
            return self._commit_no_revision_receipt(
                principal,
                proposal_value,
                decision_value,
                canonical_id if decision_value.engine_action != "no_commit" else "",
                current_ref,
            )

        content = decision_value.content or str(
            proposal_value.get("proposed_content_body", "")
        )
        if not content:
            raise GeneratedAssetValidationError(
                "canonical_generated_content_required"
            )
        content_hash = sha256_text(content)
        # A strategy may deliberately request a metadata-only revision (for
        # example, when a User card keeps the same body but upgrades one of its
        # structured method components).  The earlier bind/no-commit branch
        # already handles genuine duplicate/bind decisions.  Do not let a
        # content-hash shortcut erase an explicit create-revision decision.
        if (
            current_ref
            and content_hash == current_hash
            and decision_value.engine_action != "create_revision"
        ):
            noop_decision = GeneratedRouteDecision(
                route_decision_code=(
                    decision_value.route_decision_code or "duplicate"
                ),
                engine_action="noop",
                canonical_resource_id=canonical_id,
                manifest=_json_clone(decision_value.manifest),
                search_projection=_json_clone(
                    decision_value.search_projection
                ),
                reason=(
                    decision_value.reason or "proposal_already_absorbed"
                ),
                head_name=head_name,
                grant_id=grant_id,
                actual_candidate_id=decision_value.actual_candidate_id,
                observed_target_revision=(
                    decision_value.observed_target_revision
                ),
                observed_target_content_hash=(
                    decision_value.observed_target_content_hash
                ),
            )
            return self._commit_no_revision_receipt(
                principal,
                proposal_value,
                noop_decision,
                canonical_id,
                current_ref,
            )

        if not base_matches:
            if decision_value.stale_base_action == "review":
                return self._commit_review_receipt(
                    principal,
                    proposal_value,
                    decision_value,
                    canonical_id,
                    current_ref,
                    reason=decision_value.reason or "canonical_base_conflict",
                )
            if decision_value.stale_base_action != "rebase":
                raise GeneratedAssetConflictError(
                    f"canonical_base_conflict:{input_base_revision}:{current_revision}"
                )

        revision_number = int((manifest_before or {}).get("latest_canonical_revision", 0) or 0) + 1
        if revision_number < 1:
            revision_number = 1
        ref = CanonicalRevisionRef(revision_number, content_hash)
        acl_partition = self._proposal_partition(proposal_value, principal)
        revision_metadata = {
            "canonical_resource_id": canonical_id,
            "canonical_revision": revision_number,
            "canonical_content_hash": content_hash,
            "parent_canonical_revision": current_revision,
            "base_canonical_content_hash": current_hash,
            "input_base_revision": input_base_revision,
            "input_base_content_hash": input_base_hash,
            "proposal_ids": [proposal_id],
            "proposal_payload_hashes": [payload_hash],
            "governance_run_id": str(
                decision_value.manifest.get("governance_run_id", proposal_value.get("governance_run_id", ""))
            ),
            "principal_user_id": principal.user_id,
            "origin_endpoint_id": principal.endpoint_id,
            "acl_partition": acl_partition,
            "publish_records": self._revision_publish_records(acl_partition, head_name, grant_id),
            "summary": str(decision_value.manifest.get("summary", "")),
            "revision_manifest_snapshot": {
                **_json_clone(decision_value.manifest),
                "route_scope": route_scope,
                "resource_type": proposal_value.get("resource_type", ""),
                "owner_user_id": proposal_value.get("owner_user_id", principal.user_id),
                "search_projection": _json_clone(decision_value.search_projection),
            },
            "route_decision_code": decision_value.route_decision_code,
            "generated_at": now_iso(),
        }
        revision_access = self._initial_revision_access(
            principal,
            acl_partition,
            head_name,
            grant_id,
            revision_number,
            content_hash,
        )
        previous_access_update: dict[str, Any] | None = None
        previous_access_hash = ""
        if head_name == "latest_shared" and current_revision > 0:
            previous_access, previous_access_hash = (
                self._read_active_json_with_hash(
                    self._revision_access_target(
                        canonical_id,
                        current_revision,
                    ),
                    None,
                )
            )
            previous_grant = dict(
                dict(
                    (previous_access or {}).get(
                        "publication_grants",
                        {},
                    )
                ).get(grant_id, {})
            )
            if (
                not previous_access
                or previous_grant.get("scope_ref")
                != acl_partition.get("scope_ref")
                or previous_grant.get("state")
                not in {"active", "needs_refresh"}
                or int(previous_grant.get("exact_revision", 0) or 0)
                != current_revision
                or str(previous_grant.get("content_hash", ""))
                != current_hash
            ):
                raise GeneratedAssetConflictError(
                    "generated_previous_shared_revision_access_conflict"
                )
            previous_grant["state"] = "withdrawn"
            previous_grant["superseded_by_revision"] = revision_number
            previous_access_update = _json_clone(previous_access)
            previous_access_update.setdefault(
                "publication_grants",
                {},
            )[grant_id] = previous_grant
            previous_access_update["control_revision"] = int(
                previous_access.get("control_revision", 0) or 0
            ) + 1
            previous_access_update["updated_at"] = now_iso()
        heads_after = _json_clone(heads_before)
        heads_after["canonical_resource_id"] = canonical_id
        heads_after["generation"] = int(heads_before.get("generation", 0) or 0) + 1
        heads_after["updated_at"] = now_iso()
        self._set_write_head(heads_after, head_name, grant_id, ref, acl_partition)
        manifest_after = self._canonical_manifest(
            proposal_value,
            decision_value,
            principal,
            canonical_id,
            ref,
            heads_after,
            acl_partition,
            manifest_before,
        )
        catalog_before, catalog_before_hash = self._read_active_json_with_hash(
            self._catalog_target(route_scope),
            {
                "route_scope": route_scope,
                "catalog_revision": 0,
                "high_watermark": 0,
                "entries": [],
            },
        )
        feed_before, feed_before_hash = self._read_active_json_with_hash(
            self._feed_state_target(route_scope),
            {
                "route_scope": route_scope,
                "retention_floor": 1,
                "high_watermark": 0,
            },
        )
        change_cursor = max(
            int(catalog_before.get("high_watermark", 0) or 0),
            int(feed_before.get("high_watermark", 0) or 0),
        ) + 1
        feed_after = {
            "route_scope": route_scope,
            "retention_floor": int(feed_before.get("retention_floor", 1) or 1),
            "high_watermark": change_cursor,
            "updated_at": now_iso(),
        }
        receipt = self._receipt(
            proposal_value,
            decision_value,
            outcome="completed",
            canonical_resource_id=canonical_id,
            accepted_ref=ref,
            actual_committed_parent=current_revision,
            receipt_cursor=change_cursor,
            binding_action="created" if manifest_before is None else "bound",
        )
        manifest_after["binding_receipts"] = self._append_binding_receipt(
            manifest_before,
            proposal_value,
            receipt,
        )
        catalog_after = self._upsert_catalog_entry(catalog_before, manifest_after, change_cursor)
        change = {
            "cursor": change_cursor,
            "change_type": "upsert",
            "route_scope": route_scope,
            "canonical_resource_id": canonical_id,
            "manifest": manifest_after,
            "heads": heads_after,
            "terminal_receipt": receipt,
            "changed_at": now_iso(),
        }
        search_metadata: dict[str, Any] = {}
        search_commit_objects: list[CommitObject] = []
        if _generated_route_search_enabled(route_scope):
            _search_pointer_before, search_pointer_before_hash = (
                self._read_active_json_with_hash(
                    self._search_pointer_target(route_scope),
                    {},
                )
            )
            search_objects, search_metadata, search_pointer = (
                self._build_search_generation(
                    route_scope,
                    catalog_after,
                    canonical_id,
                    decision_value.search_projection,
                )
            )
            search_commit_objects = [
                *search_objects,
                self._mutable_json_object_at_hash(
                    self._search_pointer_target(route_scope),
                    search_pointer,
                    search_pointer_before_hash,
                ),
            ]
        previous_access_objects = (
            [
                self._mutable_json_object_at_hash(
                    self._revision_access_target(
                        canonical_id,
                        current_revision,
                    ),
                    previous_access_update,
                    previous_access_hash,
                )
            ]
            if previous_access_update is not None
            else []
        )
        objects = [
            CommitObject.from_text(
                self._revision_body_target(canonical_id, revision_number, content_hash),
                content,
                role="revision_body",
                immutable=True,
            ),
            CommitObject.from_json(
                self._revision_metadata_target(canonical_id, revision_number),
                revision_metadata,
                role="revision_metadata",
                immutable=True,
            ),
            CommitObject.from_json(
                self._timeline_target(canonical_id, revision_number),
                revision_metadata,
                role="timeline",
                immutable=True,
            ),
            self._mutable_json_object_at_hash(
                self._revision_access_target(canonical_id, revision_number),
                revision_access,
                "",
            ),
            *previous_access_objects,
            self._mutable_json_object_at_hash(
                self._heads_target(canonical_id), heads_after, heads_before_hash
            ),
            self._mutable_json_object_at_hash(
                self._manifest_target(canonical_id),
                manifest_after,
                manifest_before_hash,
            ),
            self._mutable_json_object_at_hash(
                self._catalog_target(route_scope),
                catalog_after,
                catalog_before_hash,
            ),
            self._mutable_json_object_at_hash(
                self._feed_state_target(route_scope),
                feed_after,
                feed_before_hash,
            ),
            CommitObject.from_json(
                self._feed_change_target(route_scope, change_cursor),
                change,
                role="change_feed",
                immutable=True,
            ),
            CommitObject.from_json(
                self._receipt_target(route_scope, proposal_id),
                receipt,
                role="terminal_receipt",
                immutable=True,
            ),
            *search_commit_objects,
        ]
        canonical_base = {
            "input_revision": input_base_revision,
            "input_content_hash": input_base_hash,
            "actual_revision": current_revision,
            "actual_content_hash": current_hash,
        }
        head_update = {
            "head_name": head_name,
            "grant_id": grant_id,
            **ref.as_dict(),
        }
        manifest_update = {
            "canonical_resource_id": canonical_id,
            "revision": revision_number,
        }
        plan_metadata = {
            "route_scope": route_scope,
            "change_cursor": change_cursor,
        }
        commit_id = _commit_id(
            proposal_id,
            payload_hash,
            "projection-"
            + _commit_variant_token(
                objects,
                receipt_payload=receipt,
                canonical_base=canonical_base,
                head_update=head_update,
                manifest_update=manifest_update,
                search_generation=search_metadata,
                metadata=plan_metadata,
            ),
        )
        plan = CommitPlan(
            commit_id=commit_id,
            proposal_id=proposal_id,
            proposal_payload_hash=payload_hash,
            objects=tuple(objects),
            receipt_payload=receipt,
            canonical_base=canonical_base,
            head_update=head_update,
            manifest_update=manifest_update,
            search_generation=search_metadata,
            metadata=plan_metadata,
        )
        try:
            journal = self._execute_plan(plan)
        except CommitCasConflictError as exc:
            observed_target_controls = {
                self._heads_target(canonical_id),
                self._manifest_target(canonical_id),
                self._revision_access_target(canonical_id, revision_number),
            }
            if current_revision > 0:
                observed_target_controls.add(
                    self._revision_access_target(
                        canonical_id,
                        current_revision,
                    )
                )
            if (
                self._decision_has_observed_target(decision_value)
                and exc.target_path in observed_target_controls
            ):
                raise GeneratedDecisionStaleError(
                    "generated_semantic_decision_target_advanced"
                ) from exc
            retryable_controls = {
                self._catalog_target(route_scope),
                self._feed_state_target(route_scope),
            }
            if _generated_route_search_enabled(route_scope):
                retryable_controls.add(
                    self._search_pointer_target(route_scope)
                )
            if decision_value.stale_base_action == "rebase":
                retryable_controls.update({
                    self._heads_target(canonical_id),
                    self._manifest_target(canonical_id),
                    self._revision_access_target(canonical_id, revision_number),
                })
                if current_revision > 0:
                    retryable_controls.add(
                        self._revision_access_target(
                            canonical_id,
                            current_revision,
                        )
                    )
            if exc.target_path in retryable_controls and _projection_retry < 5:
                return self.commit_revision(
                    principal,
                    proposal_value,
                    decision_value,
                    _projection_retry=_projection_retry + 1,
                    _canonical_resource_id=canonical_id,
                )
            raise GeneratedAssetConflictError(str(exc)) from exc
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc
        return dict(journal["receipt_payload"])

    def _commit_no_revision_receipt(
        self,
        principal: AuthenticatedPrincipal,
        proposal: dict[str, Any],
        decision: GeneratedRouteDecision,
        canonical_resource_id: str,
        current_ref: Mapping[str, Any] | None,
        *,
        _control_retry: int = 0,
    ) -> dict[str, Any]:
        route_scope = str(proposal["route_scope"])
        manifest_hash = ""
        heads_before: dict[str, Any] = {}
        manifest = None
        if canonical_resource_id:
            manifest, manifest_hash = self._read_active_json_with_hash(
                self._manifest_target(canonical_resource_id),
                None,
            )
            heads_before, _heads_before_hash = self._read_active_json_with_hash(
                self._heads_target(canonical_resource_id),
                {
                    "canonical_resource_id": canonical_resource_id,
                    "generation": 0,
                    "latest_owner": None,
                    "latest_owner_confirmed": None,
                    "latest_shared": {},
                },
            )
        if canonical_resource_id and not manifest:
            raise FileNotFoundError("canonical_generated_asset_not_found")
        if manifest:
            self._authorize_manifest(
                principal,
                manifest,
                "propose",
                scope_ref=str(manifest.get("governed_scope_ref", "")),
            )
            current_head_name, current_grant_id = self._resolve_write_head(
                proposal,
                decision,
                manifest,
            )
            current_ref = self._write_head_ref(
                heads_before,
                current_head_name,
                current_grant_id,
            )
        self._require_observed_target_is_current(
            decision,
            canonical_resource_id=canonical_resource_id,
            current_ref=current_ref,
        )
        feed_before, feed_before_hash = self._read_active_json_with_hash(
            self._feed_state_target(route_scope),
            {
                "route_scope": route_scope,
                "retention_floor": 1,
                "high_watermark": 0,
            },
        )
        catalog_before, catalog_before_hash = self._read_active_json_with_hash(
            self._catalog_target(route_scope),
            {
                "route_scope": route_scope,
                "catalog_revision": 0,
                "high_watermark": 0,
                "entries": [],
            },
        )
        cursor = max(
            int(feed_before.get("high_watermark", 0) or 0),
            int(catalog_before.get("high_watermark", 0) or 0),
        ) + 1
        ref = (
            CanonicalRevisionRef(
                int(current_ref.get("canonical_revision", 0)),
                str(current_ref.get("canonical_content_hash", "")),
            )
            if current_ref
            else None
        )
        outcome = "completed" if decision.engine_action in {"bind_existing", "noop"} else "rejected"
        receipt = self._receipt(
            proposal,
            decision,
            outcome=outcome,
            canonical_resource_id=canonical_resource_id,
            accepted_ref=ref,
            actual_committed_parent=ref.canonical_revision if ref else 0,
            receipt_cursor=cursor,
            binding_action="bound" if canonical_resource_id else "unchanged",
        )
        if (
            manifest
            and ref is not None
            and decision.engine_action in {"bind_existing", "noop"}
        ):
            visible_manifest = self._canonical_manifest(
                proposal,
                decision,
                principal,
                canonical_resource_id,
                ref,
                heads_before,
                self._proposal_partition(proposal, principal),
                manifest,
            )
        else:
            visible_manifest = (
                _json_clone(manifest)
                if manifest
                else self._receipt_partition_manifest(proposal, principal)
            )
        catalog_after: dict[str, Any] | None = None
        if manifest:
            visible_manifest["binding_receipts"] = self._append_binding_receipt(
                manifest,
                proposal,
                receipt,
            )
            visible_manifest["updated_at"] = now_iso()
            catalog_after = self._upsert_catalog_entry(catalog_before, visible_manifest, cursor)
        change = {
            "cursor": cursor,
            "change_type": "proposal_receipt",
            "route_scope": route_scope,
            "canonical_resource_id": canonical_resource_id,
            "manifest": visible_manifest,
            "terminal_receipt": receipt,
            "changed_at": now_iso(),
        }
        feed_after = {
            "route_scope": route_scope,
            "retention_floor": int(feed_before.get("retention_floor", 1) or 1),
            "high_watermark": cursor,
            "updated_at": now_iso(),
        }
        search_metadata: dict[str, Any] = {}
        search_commit_objects: list[CommitObject] = []
        if (
            manifest
            and catalog_after is not None
            and _generated_route_search_enabled(route_scope)
        ):
            _search_pointer_before, search_pointer_before_hash = (
                self._read_active_json_with_hash(
                    self._search_pointer_target(route_scope),
                    {},
                )
            )
            search_objects, search_metadata, search_pointer = (
                self._build_search_generation(
                    route_scope,
                    catalog_after,
                    canonical_resource_id,
                    dict(
                        visible_manifest.get("search_projection", {})
                    ),
                )
            )
            search_commit_objects = [
                *search_objects,
                self._mutable_json_object_at_hash(
                    self._search_pointer_target(route_scope),
                    search_pointer,
                    search_pointer_before_hash,
                ),
            ]
        objects: list[CommitObject] = [
            self._mutable_json_object_at_hash(
                self._feed_state_target(route_scope),
                feed_after,
                feed_before_hash,
            ),
            CommitObject.from_json(
                self._feed_change_target(route_scope, cursor),
                change,
                role="change_feed",
                immutable=True,
            ),
            CommitObject.from_json(
                self._receipt_target(route_scope, str(proposal["proposal_id"])),
                receipt,
                role="terminal_receipt",
                immutable=True,
            ),
            *search_commit_objects,
        ]
        if manifest and catalog_after is not None:
            objects.extend([
                self._mutable_json_object_at_hash(
                    self._manifest_target(canonical_resource_id),
                    visible_manifest,
                    manifest_hash,
                ),
                self._mutable_json_object_at_hash(
                    self._catalog_target(route_scope),
                    catalog_after,
                    catalog_before_hash,
                ),
            ])
        canonical_base = {
            "input_revision": int(
                proposal.get("base_canonical_revision", 0) or 0
            ),
            "actual_revision": ref.canonical_revision if ref else 0,
        }
        plan_metadata = {"route_scope": route_scope, "change_cursor": cursor}
        commit_id = _commit_id(
            str(proposal["proposal_id"]),
            str(proposal["proposal_payload_hash"]),
            "receipt-"
            + _commit_variant_token(
                objects,
                receipt_payload=receipt,
                canonical_base=canonical_base,
                search_generation=search_metadata,
                metadata=plan_metadata,
            ),
        )
        plan = CommitPlan(
            commit_id=commit_id,
            proposal_id=str(proposal["proposal_id"]),
            proposal_payload_hash=str(proposal["proposal_payload_hash"]),
            objects=tuple(objects),
            receipt_payload=receipt,
            canonical_base=canonical_base,
            search_generation=search_metadata,
            metadata=plan_metadata,
        )
        try:
            return dict(self._execute_plan(plan)["receipt_payload"])
        except CommitCasConflictError as exc:
            retryable = {
                self._feed_state_target(route_scope),
                self._catalog_target(route_scope),
            }
            if _generated_route_search_enabled(route_scope):
                retryable.add(
                    self._search_pointer_target(route_scope)
                )
            if canonical_resource_id:
                retryable.add(self._manifest_target(canonical_resource_id))
            if (
                canonical_resource_id
                and self._decision_has_observed_target(decision)
                and exc.target_path
                == self._manifest_target(canonical_resource_id)
            ):
                raise GeneratedDecisionStaleError(
                    "generated_semantic_decision_target_advanced"
                ) from exc
            if exc.target_path in retryable and _control_retry < 5:
                current_heads = self.get_heads(canonical_resource_id) if canonical_resource_id else {}
                current_manifest = self.get_manifest(canonical_resource_id) if canonical_resource_id else None
                retry_head = decision.head_name
                retry_grant = decision.grant_id
                if not retry_head and current_manifest:
                    retry_head = (
                        "latest_shared"
                        if dict(current_manifest.get("acl_partition", {})).get("kind") == "project"
                        else "latest_owner"
                    )
                if retry_head == "latest_shared" and not retry_grant:
                    retry_grant = next(iter(dict(current_heads.get("latest_shared", {}))), "")
                return self._commit_no_revision_receipt(
                    principal,
                    proposal,
                    decision,
                    canonical_resource_id,
                    self._write_head_ref(
                        current_heads,
                        retry_head or "latest_owner",
                        retry_grant,
                    ) if canonical_resource_id else None,
                    _control_retry=_control_retry + 1,
                )
            raise GeneratedAssetConflictError(str(exc)) from exc
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc

    def _commit_review_receipt(
        self,
        principal: AuthenticatedPrincipal,
        proposal: dict[str, Any],
        decision: GeneratedRouteDecision,
        canonical_resource_id: str,
        current_ref: Mapping[str, Any] | None,
        *,
        reason: str,
        _control_retry: int = 0,
    ) -> dict[str, Any]:
        route_scope = str(proposal["route_scope"])
        self._require_observed_target_is_current(
            decision,
            canonical_resource_id=canonical_resource_id,
            current_ref=current_ref,
        )
        target_guard_objects: list[CommitObject] = []
        if self._decision_has_observed_target(decision):
            guarded_manifest, guarded_manifest_hash = (
                self._read_active_json_with_hash(
                    self._manifest_target(canonical_resource_id),
                    None,
                )
            )
            if not isinstance(guarded_manifest, Mapping):
                raise GeneratedDecisionStaleError(
                    "generated_semantic_decision_target_advanced"
                )
            guarded_heads, _guarded_heads_hash = (
                self._read_active_json_with_hash(
                    self._heads_target(canonical_resource_id),
                    {
                        "canonical_resource_id": canonical_resource_id,
                        "generation": 0,
                        "latest_owner": None,
                        "latest_owner_confirmed": None,
                        "latest_shared": {},
                    },
                )
            )
            guarded_head_name, guarded_grant_id = self._resolve_write_head(
                proposal,
                decision,
                guarded_manifest,
            )
            current_ref = self._write_head_ref(
                guarded_heads,
                guarded_head_name,
                guarded_grant_id,
            )
            self._require_observed_target_is_current(
                decision,
                canonical_resource_id=canonical_resource_id,
                current_ref=current_ref,
            )
            target_guard_objects.append(
                self._mutable_json_object_at_hash(
                    self._manifest_target(canonical_resource_id),
                    guarded_manifest,
                    guarded_manifest_hash,
                )
            )
        feed_before, feed_before_hash = self._read_active_json_with_hash(
            self._feed_state_target(route_scope),
            {
                "route_scope": route_scope,
                "retention_floor": 1,
                "high_watermark": 0,
            },
        )
        cursor = int(feed_before.get("high_watermark", 0) or 0) + 1
        receipt = self._receipt(
            proposal,
            decision,
            outcome="review_required",
            canonical_resource_id="",
            accepted_ref=None,
            actual_committed_parent=int((current_ref or {}).get("canonical_revision", 0) or 0),
            receipt_cursor=cursor,
            binding_action="unchanged",
            reason=reason,
        )
        review = {
            "proposal_id": proposal["proposal_id"],
            "proposal_payload_hash": proposal["proposal_payload_hash"],
            "route_scope": route_scope,
            "candidate_canonical_resource_id": canonical_resource_id,
            "current_ref": dict(current_ref or {}),
            "reason": reason,
            "owner_user_id": principal.user_id,
            "proposal": _json_clone(proposal),
            "proposed_decision": _json_clone(decision.__dict__),
            "receipt_cursor": cursor,
            "status": "open",
            "created_at": now_iso(),
        }
        review_projection = {
            key: _json_clone(review[key])
            for key in (
                "proposal_id",
                "proposal_payload_hash",
                "route_scope",
                "candidate_canonical_resource_id",
                "current_ref",
                "reason",
                "owner_user_id",
                "receipt_cursor",
                "status",
                "created_at",
            )
        }
        change = {
            "cursor": cursor,
            "change_type": "review_required",
            "route_scope": route_scope,
            "canonical_resource_id": "",
            "manifest": self._receipt_partition_manifest(proposal, principal),
            "terminal_receipt": receipt,
            # The mutable owner-only review record retains the Proposal until
            # resolution.  Immutable change history carries selectors only.
            "review": review_projection,
            "changed_at": now_iso(),
        }
        feed_after = {
            "route_scope": route_scope,
            "retention_floor": int(feed_before.get("retention_floor", 1) or 1),
            "high_watermark": cursor,
            "updated_at": now_iso(),
        }
        proposal_id = str(proposal["proposal_id"])
        objects = (
            *target_guard_objects,
            self._mutable_json_object_at_hash(
                self._feed_state_target(route_scope),
                feed_after,
                feed_before_hash,
            ),
            CommitObject.from_json(
                self._feed_change_target(route_scope, cursor),
                change,
                role="change_feed",
                immutable=True,
            ),
            self._mutable_json_object(
                self._review_target(route_scope, proposal_id),
                review,
            ),
            CommitObject.from_json(
                self._receipt_target(route_scope, proposal_id),
                receipt,
                role="terminal_receipt",
                immutable=True,
            ),
        )
        canonical_base = {
            "input_revision": int(
                proposal.get("base_canonical_revision", 0) or 0
            ),
            "actual_revision": int(
                (current_ref or {}).get("canonical_revision", 0) or 0
            ),
        }
        plan_metadata = {
            "route_scope": route_scope,
            "change_cursor": cursor,
            "review_required": True,
        }
        plan = CommitPlan(
            commit_id=_commit_id(
                proposal_id,
                str(proposal["proposal_payload_hash"]),
                "review-"
                + _commit_variant_token(
                    objects,
                    receipt_payload=receipt,
                    canonical_base=canonical_base,
                    metadata=plan_metadata,
                ),
            ),
            proposal_id=proposal_id,
            proposal_payload_hash=str(proposal["proposal_payload_hash"]),
            objects=objects,
            receipt_payload=receipt,
            canonical_base=canonical_base,
            metadata=plan_metadata,
        )
        try:
            return dict(self._execute_plan(plan)["receipt_payload"])
        except CommitCasConflictError as exc:
            if (
                self._decision_has_observed_target(decision)
                and exc.target_path
                == self._manifest_target(canonical_resource_id)
            ):
                raise GeneratedDecisionStaleError(
                    "generated_semantic_decision_target_advanced"
                ) from exc
            if exc.target_path == self._feed_state_target(route_scope) and _control_retry < 5:
                return self._commit_review_receipt(
                    principal,
                    proposal,
                    decision,
                    canonical_resource_id,
                    current_ref,
                    reason=reason,
                    _control_retry=_control_retry + 1,
                )
            raise GeneratedAssetConflictError(str(exc)) from exc
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc

    def resolve_review(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
        *,
        effect_receipt: Mapping[str, Any] | None = None,
        _control_retry: int = 0,
    ) -> dict[str, Any]:
        """Finalize a review only after its requested effect is durably terminal."""

        self._require_principal(principal)
        value = _json_clone(dict(command))
        command_id = str(value.get("review_command_id", ""))
        proposal_id = str(value.get("proposal_id", ""))
        route_scope = str(value.get("route_scope", ""))
        action = str(value.get("action", ""))
        for item, name in ((command_id, "review_command_id"), (proposal_id, "proposal_id"), (route_scope, "route_scope")):
            self._validate_id(item, name)
        if action not in {"bind_existing", "create_new_sense", "submit_revised", "discard"}:
            raise GeneratedAssetValidationError("generated_review_action_invalid")
        terminal = self.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=str(value.get("proposal_payload_hash", "")),
        )
        if not terminal or terminal["receipt_payload"].get("outcome") != "review_required":
            raise FileNotFoundError("generated_review_not_found")
        original = terminal["receipt_payload"]
        if int(value.get("expected_receipt_cursor", 0) or 0) != int(original.get("receipt_cursor", 0) or 0):
            raise GeneratedAssetConflictError("generated_review_receipt_cursor_conflict")
        review = self._read_active_json(self._review_target(route_scope, proposal_id), None)
        if not review or review.get("owner_user_id") != principal.user_id:
            raise GeneratedAssetAuthorizationError("generated_review_owner_required")
        command_hash = _payload_hash(value, exclude={"command_payload_hash"})
        provided_hash = str(value.get("command_payload_hash", ""))
        if provided_hash and provided_hash != command_hash:
            raise GeneratedAssetConflictError("generated_review_command_hash_mismatch")
        existing = self._read_active_json(self._review_receipt_target(route_scope, command_id), None)
        if existing:
            if existing.get("command_payload_hash") != command_hash:
                raise GeneratedAssetConflictError("generated_review_command_id_conflict")
            return existing
        effect: dict[str, Any] = {}
        if action != "discard":
            if not isinstance(effect_receipt, Mapping):
                raise GeneratedAssetValidationError("generated_review_effect_receipt_required")
            effect = _json_clone(dict(effect_receipt))
            effect_proposal_id = str(effect.get("proposal_id", ""))
            effect_payload_hash = str(effect.get("proposal_payload_hash", ""))
            terminal_effect = self.coordinator.read_terminal_receipt(
                effect_proposal_id,
                proposal_payload_hash=effect_payload_hash,
            )
            if not terminal_effect or terminal_effect.get("receipt_payload") != effect:
                raise GeneratedAssetConflictError("generated_review_effect_not_committed")
            if effect.get("route_scope") != route_scope:
                raise GeneratedAssetConflictError("generated_review_effect_route_mismatch")
            if effect.get("owner_user_id") != principal.user_id:
                raise GeneratedAssetAuthorizationError("generated_review_effect_owner_mismatch")
            if action in {"bind_existing", "create_new_sense"} and effect.get("outcome") != "completed":
                raise GeneratedAssetConflictError("generated_review_effect_not_completed")
            if action == "bind_existing":
                target_id = str(value.get("target_canonical_resource_id", ""))
                if not target_id or effect.get("canonical_resource_id") != target_id:
                    raise GeneratedAssetConflictError("generated_review_bind_effect_mismatch")
        original_proposal = dict(review.get("proposal", {}))
        feed_before = self._feed_state(route_scope)
        cursor = int(feed_before.get("high_watermark", 0) or 0) + 1
        review_receipt = {
            "review_command_id": command_id,
            "command_payload_hash": command_hash,
            "proposal_id": proposal_id,
            "owner_user_id": principal.user_id,
            "outcome": "completed",
            "resolved_action": action,
            "canonical_resource_id": str(effect.get("canonical_resource_id", "")),
            "effect_terminal_receipt": {
                key: effect.get(key)
                for key in (
                    "proposal_id",
                    "proposal_payload_hash",
                    "outcome",
                    "engine_action",
                    "route_decision_code",
                    "canonical_resource_id",
                    "accepted_canonical_revision",
                    "accepted_canonical_content_hash",
                    "receipt_cursor",
                )
                if key in effect
            },
            "completed_at": now_iso(),
            "change_feed_cursor": cursor,
        }
        resolved_review = {
            key: item
            for key, item in review.items()
            if key not in {"proposal", "proposed_decision"}
        }
        resolved_review.update(
            {
                "status": "resolved",
                "resolved_action": action,
                "resolution_receipt_ref": command_id,
                "payload_purged_at": now_iso(),
                "resolved_at": now_iso(),
            }
        )
        feed_after = {
            "route_scope": route_scope,
            "retention_floor": int(feed_before.get("retention_floor", 1) or 1),
            "high_watermark": cursor,
            "updated_at": now_iso(),
        }
        change = {
            "cursor": cursor,
            "change_type": "review_resolved",
            "route_scope": route_scope,
            "canonical_resource_id": review_receipt["canonical_resource_id"],
            "manifest": self._receipt_partition_manifest(original_proposal, principal),
            "review_receipt": review_receipt,
            "changed_at": now_iso(),
        }
        synthetic_proposal_id = f"review_{command_id}"
        synthetic_hash = _payload_hash(value)
        plan = CommitPlan(
            commit_id=_commit_id(synthetic_proposal_id, synthetic_hash, f"review-control-{_control_retry}"),
            proposal_id=synthetic_proposal_id,
            proposal_payload_hash=synthetic_hash,
            objects=(
                self._mutable_json_object(self._feed_state_target(route_scope), feed_after),
                self._mutable_json_object(self._review_target(route_scope, proposal_id), resolved_review),
                CommitObject.from_json(
                    self._feed_change_target(route_scope, cursor),
                    change,
                    role="change_feed",
                    immutable=True,
                ),
                CommitObject.from_json(
                    self._review_receipt_target(route_scope, command_id),
                    review_receipt,
                    role="review_receipt",
                    immutable=True,
                ),
            ),
            receipt_payload=review_receipt,
            metadata={"route_scope": route_scope, "change_cursor": cursor, "review_resolution": True},
        )
        try:
            return dict(self._execute_plan(plan)["receipt_payload"])
        except CommitCasConflictError as exc:
            if exc.target_path == self._feed_state_target(route_scope) and _control_retry < 5:
                return self.resolve_review(
                    principal,
                    value,
                    effect_receipt=effect,
                    _control_retry=_control_retry + 1,
                )
            raise GeneratedAssetConflictError(str(exc)) from exc
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc

    def get_review_resolution(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str,
        review_command_id: str,
    ) -> dict[str, Any] | None:
        self._require_principal(principal)
        self._validate_id(route_scope, "route_scope")
        self._validate_id(review_command_id, "review_command_id")
        receipt = self._read_active_json(
            self._review_receipt_target(route_scope, review_command_id),
            None,
        )
        if receipt and receipt.get("owner_user_id") != principal.user_id:
            raise GeneratedAssetAuthorizationError("generated_review_owner_required")
        return receipt

    def apply_control_transition(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
        *,
        _control_retry: int = 0,
    ) -> dict[str, Any]:
        """Apply a route-neutral generated-asset control command atomically.

        Supported operations are ``confirm``, ``share``, ``unshare``,
        ``mark_needs_refresh``, ``mark_clean``, ``revoke``, ``delete``, and
        ``purge``.  The command always uses exact revision/hash and control CAS
        where the operation touches a revision or a named head.
        """

        self._require_principal(principal)
        value = _json_clone(dict(command))
        command_id = str(value.get("command_id", ""))
        canonical_id = str(value.get("canonical_resource_id", ""))
        operation = str(value.get("operation", ""))
        route_scope = str(value.get("route_scope", ""))
        for item, name in (
            (command_id, "command_id"),
            (canonical_id, "canonical_resource_id"),
            (route_scope, "route_scope"),
        ):
            self._validate_id(item, name)
        if operation not in {
            "confirm",
            "share",
            "unshare",
            "mark_needs_refresh",
            "mark_clean",
            "revoke",
            "delete",
            "purge",
        }:
            raise GeneratedAssetValidationError("generated_control_operation_invalid")
        command_hash = _payload_hash(value, exclude={"command_payload_hash"})
        if str(value.get("command_payload_hash", "")) != command_hash:
            raise GeneratedAssetConflictError("generated_control_command_hash_mismatch")
        proposal_id = f"control_{command_id}"
        existing = self.coordinator.read_terminal_receipt(proposal_id)
        if existing:
            if existing["proposal_payload_hash"] != command_hash:
                raise GeneratedAssetConflictError("generated_control_command_id_conflict")
            return dict(existing["receipt_payload"])

        manifest_target = self._manifest_target(canonical_id)
        manifest_before, manifest_before_hash = (
            self._read_active_json_with_hash(manifest_target, None)
        )
        if not manifest_before:
            raise FileNotFoundError("canonical_generated_asset_not_found")
        if manifest_before.get("route_scope") != route_scope:
            raise GeneratedAssetConflictError("generated_control_route_scope_mismatch")
        partition = dict(manifest_before.get("acl_partition", {}))
        owner_user_id = str(partition.get("owner_user_id", ""))
        if route_scope == "user_distillation" and not owner_user_id:
            owner_user_id = str(manifest_before.get("owner_user_id", ""))
        owner_operation = operation in {"confirm", "share", "unshare", "revoke", "delete", "purge"}
        if owner_operation and owner_user_id and principal.user_id != owner_user_id:
            raise GeneratedAssetAuthorizationError("generated_control_owner_required")
        if partition.get("kind") != "owner_private":
            self._authorize_manifest(
                principal,
                manifest_before,
                "delete" if operation in {"revoke", "delete", "purge"} else "propose",
                scope_ref=str(partition.get("scope_ref", "")),
                allow_tombstone=operation == "purge",
            )
        lifecycle_before = str(manifest_before.get("lifecycle_status", "active"))
        if operation == "purge":
            if lifecycle_before != "deleted_tombstone":
                raise GeneratedAssetConflictError("generated_purge_requires_deleted_tombstone")
        elif lifecycle_before != "active":
            raise GeneratedAssetConflictError("generated_control_requires_active_resource")

        heads_target = self._heads_target(canonical_id)
        heads_before, heads_before_hash = self._read_active_json_with_hash(
            heads_target,
            {
                "canonical_resource_id": canonical_id,
                "generation": 0,
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {},
            },
        )
        expected_generation = int(value.get("expected_head_generation", -1))
        if expected_generation != int(heads_before.get("generation", 0) or 0):
            raise GeneratedAssetConflictError("canonical_head_generation_conflict")
        expected_lifecycle_epoch = int(value.get("expected_lifecycle_epoch", 0) or 0)
        actual_lifecycle_epoch = int(manifest_before.get("lifecycle_epoch", 1) or 1)
        if expected_lifecycle_epoch != actual_lifecycle_epoch:
            raise GeneratedAssetConflictError("canonical_lifecycle_epoch_conflict")

        exact_revision = int(value.get("exact_canonical_revision", 0) or 0)
        exact_hash = str(value.get("exact_canonical_content_hash", ""))
        revision_access_before: dict[str, Any] | None = None
        revision_access_before_hash = ""
        if operation in {
            "confirm",
            "share",
            "unshare",
            "mark_needs_refresh",
            "mark_clean",
            "revoke",
            "delete",
        }:
            if exact_revision < 1 or not exact_hash:
                raise GeneratedAssetValidationError("generated_control_exact_revision_required")
            metadata = self.get_revision_metadata(canonical_id, exact_revision)
            if not metadata or metadata.get("canonical_content_hash") != exact_hash:
                raise GeneratedAssetConflictError("generated_control_exact_revision_conflict")
            revision_access_before, revision_access_before_hash = (
                self._read_active_json_with_hash(
                    self._revision_access_target(
                        canonical_id,
                        exact_revision,
                    ),
                    None,
                )
            )
            if not revision_access_before:
                raise GeneratedAssetConflictError("generated_revision_access_record_missing")

        heads_after = _json_clone(heads_before)
        manifest_after = _json_clone(manifest_before)
        revision_access_after = _json_clone(revision_access_before) if revision_access_before else None
        additional_revision_access_after: dict[int, dict[str, Any]] = {}
        additional_revision_access_before_hashes: dict[int, str] = {}
        grant_id = str(value.get("grant_id", ""))
        scope_ref = str(value.get("scope_ref", ""))
        control_action = operation

        if operation == "confirm":
            owner_private = partition.get("kind") == "owner_private"
            owner_team_handbook = (
                partition.get("kind") == "project"
                and route_scope == "user_distillation"
                and owner_user_id == principal.user_id
            )
            if not owner_private and not owner_team_handbook:
                raise GeneratedAssetValidationError("confirm_requires_owner_private_canonical")
            if owner_team_handbook:
                current_shared_refs = [
                    dict(item)
                    for item in dict(
                        heads_before.get("latest_shared", {})
                    ).values()
                    if isinstance(item, Mapping)
                    and item.get("scope_ref") == partition.get("scope_ref")
                    and item.get("state") in {"active", "needs_refresh"}
                    and int(item.get("canonical_revision", 0) or 0)
                    == exact_revision
                    and str(item.get("canonical_content_hash", ""))
                    == exact_hash
                ]
                if len(current_shared_refs) != 1:
                    raise GeneratedAssetConflictError(
                        "owner_team_handbook_confirm_head_conflict"
                    )
            revision_access_after["confirmation_state"] = "owner_confirmed"
            if owner_private:
                current = heads_before.get("latest_owner_confirmed")
                if not current or exact_revision > int(current.get("canonical_revision", 0) or 0):
                    heads_after["latest_owner_confirmed"] = {
                        "canonical_revision": exact_revision,
                        "canonical_content_hash": exact_hash,
                    }
        elif operation == "share":
            if partition.get("kind") != "owner_private":
                raise GeneratedAssetValidationError("share_requires_owner_private_canonical")
            if not scope_ref:
                raise GeneratedAssetValidationError("generated_share_scope_required")
            expected_acl_version = int(value.get("expected_acl_version", 0) or 0)
            expected_scope_lifecycle_epoch = int(
                value.get("expected_scope_lifecycle_epoch", 0) or 0
            )
            access_principals = list(value.get("access_principals", []))
            if (
                self.scope_directory is not None
                and principal.team_id != "unknown"
            ):
                scope = self.scope_directory.authorize_governed_scope(
                    principal,
                    scope_ref,
                    "share",
                    expected_acl_version,
                    expected_scope_lifecycle_epoch,
                )
                access_principals = sorted(set(scope.access_principals))
            elif not _principal_matches_access(
                principal,
                access_principals,
            ):
                raise GeneratedAssetAuthorizationError(
                    "generated_share_scope_access_required"
                )
            _validate_user_share_scope_contract(
                manifest_before,
                metadata,
                scope_ref=scope_ref,
                expected_acl_version=expected_acl_version,
                expected_scope_lifecycle_epoch=(
                    expected_scope_lifecycle_epoch
                ),
            )
            grants_for_scope = [
                (key, item)
                for key, item in dict(heads_before.get("latest_shared", {})).items()
                if item.get("scope_ref") == scope_ref
            ]
            active_for_scope = [
                (key, item)
                for key, item in grants_for_scope
                if item.get("state") != "withdrawn"
            ]
            if len(active_for_scope) > 1:
                raise GeneratedAssetConflictError(
                    "generated_share_scope_grant_state_inconsistent"
                )
            if active_for_scope:
                existing_grant_id = active_for_scope[0][0]
                if not grant_id:
                    raise GeneratedAssetConflictError(
                        "generated_share_existing_scope_exact_grant_id_required"
                    )
                if grant_id != existing_grant_id:
                    raise GeneratedAssetConflictError(
                        "generated_share_existing_scope_grant_id_conflict"
                    )
                grant_id = existing_grant_id
            else:
                withdrawn_ids = {key for key, _item in grants_for_scope}
                if grant_id and grant_id in withdrawn_ids:
                    raise GeneratedAssetConflictError(
                        "generated_share_withdrawn_grant_cannot_reactivate"
                    )
                grant_id = grant_id or _grant_id(
                    f"{canonical_id}:{scope_ref}:{value['command_id']}"
                )
                existing_by_id = dict(heads_before.get("latest_shared", {})).get(
                    grant_id
                )
                if existing_by_id:
                    raise GeneratedAssetConflictError(
                        "generated_share_grant_id_already_bound"
                    )
            self._validate_id(grant_id, "grant_id")
            previous_grant = dict(
                dict(heads_before.get("latest_shared", {})).get(grant_id, {})
            )
            previous_revision = int(previous_grant.get("canonical_revision", 0) or 0)
            previous_hash = str(previous_grant.get("canonical_content_hash", ""))
            if previous_revision and previous_revision != exact_revision:
                previous_access, previous_access_before_hash = (
                    self._read_active_json_with_hash(
                        self._revision_access_target(
                            canonical_id,
                            previous_revision,
                        ),
                        None,
                    )
                )
                previous_metadata = self.get_revision_metadata(
                    canonical_id,
                    previous_revision,
                )
                previous_access_grant = dict(
                    dict((previous_access or {}).get("publication_grants", {})).get(
                        grant_id,
                        {},
                    )
                )
                if (
                    not previous_access
                    or not previous_metadata
                    or previous_hash
                    != str(previous_metadata.get("canonical_content_hash", ""))
                    or int(previous_access_grant.get("exact_revision", 0) or 0)
                    != previous_revision
                    or str(previous_access_grant.get("content_hash", "")) != previous_hash
                ):
                    raise GeneratedAssetConflictError(
                        "generated_previous_publication_grant_inconsistent"
                    )
                previous_access_grant["state"] = "withdrawn"
                previous_access_grant["superseded_by_revision"] = exact_revision
                previous_access.setdefault("publication_grants", {})[
                    grant_id
                ] = previous_access_grant
                previous_access["control_revision"] = int(
                    previous_access.get("control_revision", 0) or 0
                ) + 1
                previous_access["updated_at"] = now_iso()
                additional_revision_access_after[previous_revision] = previous_access
                additional_revision_access_before_hashes[
                    previous_revision
                ] = previous_access_before_hash
            grant = {
                "grant_id": grant_id,
                "scope_ref": scope_ref,
                "canonical_revision": exact_revision,
                "canonical_content_hash": exact_hash,
                "acl_version": expected_acl_version,
                "scope_lifecycle_epoch": (
                    expected_scope_lifecycle_epoch
                ),
                "access_principals": sorted(set(access_principals)),
                "state": "active",
            }
            shared = dict(heads_after.get("latest_shared", {}))
            shared[grant_id] = grant
            heads_after["latest_shared"] = shared
            revision_access_after.setdefault("publication_grants", {})[grant_id] = {
                "grant_id": grant_id,
                "scope_ref": scope_ref,
                "exact_revision": exact_revision,
                "content_hash": exact_hash,
                "acl_version": expected_acl_version,
                "scope_lifecycle_epoch": (
                    expected_scope_lifecycle_epoch
                ),
                "access_principals": sorted(set(access_principals)),
                "state": "active",
            }
        elif operation in {"unshare", "mark_needs_refresh", "mark_clean"}:
            if operation in {"mark_needs_refresh", "mark_clean"} and not grant_id:
                manifest_after["maintenance_state"] = (
                    "needs_refresh" if operation == "mark_needs_refresh" else "clean"
                )
                revoked_refs = {
                    str(item)
                    for item in value.get("revoke_attestation_refs", [])
                    if str(item)
                }
                if revoked_refs:
                    attestations = []
                    for attestation in manifest_after.get("evidence_attestations", []):
                        copied = dict(attestation)
                        if copied.get("attestation_ref") in revoked_refs:
                            copied["state"] = "revoked"
                            copied["revoked_at"] = now_iso()
                        attestations.append(copied)
                    manifest_after["evidence_attestations"] = attestations
            else:
                self._validate_id(grant_id, "grant_id")
                shared = dict(heads_after.get("latest_shared", {}))
                head_grant = dict(shared.get(grant_id, {}))
                access_grant = dict(revision_access_after.get("publication_grants", {}).get(grant_id, {}))
                if not head_grant or not access_grant:
                    raise FileNotFoundError("generated_publication_grant_not_found")
                if (
                    int(head_grant.get("canonical_revision", 0) or 0) != exact_revision
                    or head_grant.get("canonical_content_hash") != exact_hash
                ):
                    raise GeneratedAssetConflictError("generated_publication_grant_revision_conflict")
                if scope_ref and (
                    head_grant.get("scope_ref") != scope_ref
                    or access_grant.get("scope_ref") != scope_ref
                ):
                    raise GeneratedAssetConflictError("generated_publication_grant_scope_conflict")
                target_state = {
                    "unshare": "withdrawn",
                    "mark_needs_refresh": "needs_refresh",
                    "mark_clean": "active",
                }[operation]
                head_grant["state"] = target_state
                access_grant["state"] = target_state
                shared[grant_id] = head_grant
                heads_after["latest_shared"] = shared
                revision_access_after.setdefault("publication_grants", {})[grant_id] = access_grant
        elif operation in {"revoke", "delete"}:
            new_lifecycle = "revoked" if operation == "revoke" else "deleted_tombstone"
            manifest_after["lifecycle_status"] = new_lifecycle
            manifest_after["lifecycle_epoch"] = actual_lifecycle_epoch + 1
            manifest_after["summary"] = "" if operation == "delete" else manifest_after.get("summary", "")
            manifest_after["description"] = "" if operation == "delete" else manifest_after.get("description", "")
            manifest_after["search_projection"] = {}
            heads_after["latest_owner"] = None
            heads_after["latest_owner_confirmed"] = None
            withdrawn = {}
            for key, item in dict(heads_after.get("latest_shared", {})).items():
                withdrawn[key] = {**item, "state": "withdrawn"}
            heads_after["latest_shared"] = withdrawn
        elif operation == "purge":
            self._purge_revision_files(canonical_id)

        heads_after["generation"] = int(heads_before.get("generation", 0) or 0) + 1
        heads_after["updated_at"] = now_iso()
        if revision_access_after is not None:
            revision_access_after["control_revision"] = int(
                revision_access_before.get("control_revision", 0) or 0
            ) + 1
            revision_access_after["updated_at"] = now_iso()
        manifest_after["heads"] = {
            "latest_owner": heads_after.get("latest_owner"),
            "latest_owner_confirmed": heads_after.get("latest_owner_confirmed"),
            "latest_shared": heads_after.get("latest_shared", {}),
        }
        manifest_after["updated_at"] = now_iso()

        catalog_before, catalog_before_hash = self._read_active_json_with_hash(
            self._catalog_target(route_scope),
            {
                "route_scope": route_scope,
                "catalog_revision": 0,
                "high_watermark": 0,
                "entries": [],
            },
        )
        feed_before, feed_before_hash = self._read_active_json_with_hash(
            self._feed_state_target(route_scope),
            {
                "route_scope": route_scope,
                "retention_floor": 1,
                "high_watermark": 0,
            },
        )
        search_before: dict[str, Any] = {}
        search_before_hash = ""
        if _generated_route_search_enabled(route_scope):
            search_before, search_before_hash = (
                self._read_active_json_with_hash(
                    self._search_pointer_target(route_scope),
                    {},
                )
            )
        cursor = max(
            int(catalog_before.get("high_watermark", 0) or 0),
            int(feed_before.get("high_watermark", 0) or 0),
        ) + 1
        catalog_after = self._upsert_catalog_entry(catalog_before, manifest_after, cursor)
        feed_after = {
            "route_scope": route_scope,
            "retention_floor": int(feed_before.get("retention_floor", 1) or 1),
            "high_watermark": cursor,
            "updated_at": now_iso(),
        }
        receipt = {
            "command_id": command_id,
            "command_payload_hash": command_hash,
            "operation": operation,
            "outcome": "purge_pending" if operation == "delete" else "completed",
            "canonical_resource_id": canonical_id,
            "exact_canonical_revision": exact_revision,
            "exact_canonical_content_hash": exact_hash,
            "grant_id": grant_id,
            "scope_ref": scope_ref,
            "head_generation": heads_after["generation"],
            "lifecycle_epoch": int(manifest_after.get("lifecycle_epoch", actual_lifecycle_epoch)),
            "change_feed_cursor": cursor,
            "completed_at": now_iso(),
        }
        change = {
            "cursor": cursor,
            "change_type": f"control_{control_action}",
            "route_scope": route_scope,
            "canonical_resource_id": canonical_id,
            "manifest": manifest_after,
            "heads": heads_after,
            "control_receipt": receipt,
            "changed_at": now_iso(),
        }
        search_metadata: dict[str, Any] = {}
        search_commit_objects: list[CommitObject] = []
        if _generated_route_search_enabled(route_scope):
            search_objects, search_metadata, search_pointer = (
                self._build_search_generation(
                    route_scope,
                    catalog_after,
                    canonical_id,
                    dict(manifest_after.get("search_projection", {})),
                    current_pointer=search_before,
                )
            )
            search_commit_objects = [
                *search_objects,
                self._mutable_json_object_at_hash(
                    self._search_pointer_target(route_scope),
                    search_pointer,
                    search_before_hash,
                ),
            ]
        objects: list[CommitObject] = [
            self._mutable_json_object_at_hash(
                heads_target,
                heads_after,
                heads_before_hash,
            ),
            self._mutable_json_object_at_hash(
                manifest_target,
                manifest_after,
                manifest_before_hash,
            ),
            self._mutable_json_object_at_hash(
                self._catalog_target(route_scope),
                catalog_after,
                catalog_before_hash,
            ),
            self._mutable_json_object_at_hash(
                self._feed_state_target(route_scope),
                feed_after,
                feed_before_hash,
            ),
            CommitObject.from_json(
                self._feed_change_target(route_scope, cursor),
                change,
                role="change_feed",
                immutable=True,
            ),
            CommitObject.from_json(
                self._command_receipt_target(route_scope, command_id),
                receipt,
                role="command_receipt",
                immutable=True,
            ),
            *search_commit_objects,
        ]
        if revision_access_after is not None:
            objects.append(
                self._mutable_json_object_at_hash(
                    self._revision_access_target(canonical_id, exact_revision),
                    revision_access_after,
                    revision_access_before_hash,
                )
            )
        for revision_number, access_value in sorted(
            additional_revision_access_after.items()
        ):
            objects.append(
                self._mutable_json_object_at_hash(
                    self._revision_access_target(canonical_id, revision_number),
                    access_value,
                    additional_revision_access_before_hashes[
                        revision_number
                    ],
                )
            )
        plan = CommitPlan(
            commit_id=_commit_id(proposal_id, command_hash, f"control-{_control_retry}"),
            proposal_id=proposal_id,
            proposal_payload_hash=command_hash,
            objects=tuple(objects),
            receipt_payload=receipt,
            head_update={
                "canonical_resource_id": canonical_id,
                "head_generation": heads_after["generation"],
                "operation": operation,
            },
            manifest_update={
                "canonical_resource_id": canonical_id,
                "lifecycle_status": manifest_after.get("lifecycle_status", "active"),
            },
            search_generation=search_metadata,
            metadata={"route_scope": route_scope, "change_cursor": cursor, "control_operation": operation},
        )
        try:
            return dict(self._execute_plan(plan)["receipt_payload"])
        except CommitCasConflictError as exc:
            retryable_controls = {
                self._catalog_target(route_scope),
                self._feed_state_target(route_scope),
            }
            if _generated_route_search_enabled(route_scope):
                retryable_controls.add(
                    self._search_pointer_target(route_scope)
                )
            if exc.target_path in retryable_controls and _control_retry < 5:
                return self.apply_control_transition(
                    principal,
                    value,
                    _control_retry=_control_retry + 1,
                )
            raise GeneratedAssetConflictError(str(exc)) from exc
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc

    def apply_control_transitions(
        self,
        principal: AuthenticatedPrincipal,
        commands: Sequence[Mapping[str, Any]],
        *,
        batch_id: str,
        _control_retry: int = 0,
    ) -> dict[str, Any]:
        """Commit evidence-driven controls for several canonicals as one effect.

        Every card CAS, mutable projection, feed row, search generation, and
        command receipt is staged in one :class:`CommitPlan`.  The coordinator's
        single WAL control transaction is therefore the only visibility
        boundary: a conflict on any card leaves every card on its previous
        committed manifest, head, and revision-access record.

        This batch API intentionally accepts only the two route-neutral
        maintenance transitions used by evidence deletion.  Owner-facing
        confirm/share/lifecycle operations keep their single-resource command
        contract and cannot be smuggled into a multi-card delete effect.
        """

        self._require_principal(principal)
        self._validate_id(batch_id, "batch_id")
        if (
            not isinstance(commands, Sequence)
            or isinstance(commands, (str, bytes))
            or not commands
            or len(commands) > 256
        ):
            raise GeneratedAssetValidationError(
                "generated_control_batch_commands_invalid"
            )
        values = [_json_clone(dict(item)) for item in commands]
        values.sort(key=lambda item: str(item.get("canonical_resource_id", "")))
        canonical_ids = [
            str(item.get("canonical_resource_id", "")) for item in values
        ]
        command_ids = [str(item.get("command_id", "")) for item in values]
        if (
            len(set(canonical_ids)) != len(canonical_ids)
            or len(set(command_ids)) != len(command_ids)
        ):
            raise GeneratedAssetValidationError(
                "generated_control_batch_identity_conflict"
            )
        for value in values:
            for item, name in (
                (str(value.get("command_id", "")), "command_id"),
                (
                    str(value.get("canonical_resource_id", "")),
                    "canonical_resource_id",
                ),
                (str(value.get("route_scope", "")), "route_scope"),
            ):
                self._validate_id(item, name)
            if value.get("operation") not in {
                "mark_needs_refresh",
                "mark_clean",
            }:
                raise GeneratedAssetValidationError(
                    "generated_control_batch_operation_invalid"
                )
            command_hash = _payload_hash(
                value,
                exclude={"command_payload_hash"},
            )
            if str(value.get("command_payload_hash", "")) != command_hash:
                raise GeneratedAssetConflictError(
                    "generated_control_command_hash_mismatch"
                )

        route_scopes = {str(item["route_scope"]) for item in values}
        if len(route_scopes) != 1:
            raise GeneratedAssetValidationError(
                "generated_control_batch_route_scope_mismatch"
            )
        route_scope = next(iter(route_scopes))
        if route_scope != "user_distillation":
            raise GeneratedAssetValidationError(
                "generated_evidence_maintenance_route_scope_invalid"
            )
        batch_hash = _payload_hash(
            {"batch_id": batch_id, "commands": values}
        )
        proposal_id = (
            "controlbatch_"
            f"{_digest_token(sha256_text(batch_id))[:32]}"
        )
        existing = self.coordinator.read_terminal_receipt(proposal_id)
        if existing:
            if existing["proposal_payload_hash"] != batch_hash:
                raise GeneratedAssetConflictError(
                    "generated_control_batch_id_conflict"
                )
            return dict(existing["receipt_payload"])

        catalog_before, catalog_before_hash = self._read_active_json_with_hash(
            self._catalog_target(route_scope),
            {
                "route_scope": route_scope,
                "catalog_revision": 0,
                "high_watermark": 0,
                "entries": [],
            },
        )
        feed_before, feed_before_hash = self._read_active_json_with_hash(
            self._feed_state_target(route_scope),
            {
                "route_scope": route_scope,
                "retention_floor": 1,
                "high_watermark": 0,
            },
        )
        search_before: dict[str, Any] = {}
        search_before_hash = ""
        if _generated_route_search_enabled(route_scope):
            search_before, search_before_hash = (
                self._read_active_json_with_hash(
                    self._search_pointer_target(route_scope),
                    {},
                )
            )
        catalog_after = _json_clone(catalog_before)
        cursor = max(
            int(catalog_before.get("high_watermark", 0) or 0),
            int(feed_before.get("high_watermark", 0) or 0),
        )
        changed_at = now_iso()
        objects: list[CommitObject] = []
        receipts: list[dict[str, Any]] = []
        head_updates: list[dict[str, Any]] = []
        manifest_updates: list[dict[str, Any]] = []

        for value in values:
            command_id = str(value["command_id"])
            canonical_id = str(value["canonical_resource_id"])
            operation = str(value["operation"])
            command_hash = str(value["command_payload_hash"])
            manifest_target = self._manifest_target(canonical_id)
            heads_target = self._heads_target(canonical_id)
            manifest_before, manifest_before_hash = (
                self._read_active_json_with_hash(manifest_target, None)
            )
            if not manifest_before:
                raise FileNotFoundError("canonical_generated_asset_not_found")
            if manifest_before.get("route_scope") != route_scope:
                raise GeneratedAssetConflictError(
                    "generated_control_route_scope_mismatch"
                )
            partition = dict(manifest_before.get("acl_partition", {}))
            scope_ref = str(partition.get("scope_ref", ""))
            if (
                partition.get("kind") != "project"
                or not scope_ref
                or manifest_before.get("owner_user_id") != principal.user_id
            ):
                raise GeneratedAssetAuthorizationError(
                    "generated_control_owner_required"
                )
            self._authorize_manifest(
                principal,
                manifest_before,
                "propose",
                scope_ref=scope_ref,
            )
            if manifest_before.get("lifecycle_status", "active") != "active":
                raise GeneratedAssetConflictError(
                    "generated_control_requires_active_resource"
                )

            heads_before, heads_before_hash = self._read_active_json_with_hash(
                heads_target,
                {
                    "canonical_resource_id": canonical_id,
                    "generation": 0,
                    "latest_owner": None,
                    "latest_owner_confirmed": None,
                    "latest_shared": {},
                },
            )
            expected_generation = int(
                value.get("expected_head_generation", -1)
            )
            if expected_generation != int(
                heads_before.get("generation", 0) or 0
            ):
                raise GeneratedAssetConflictError(
                    "canonical_head_generation_conflict"
                )
            expected_lifecycle_epoch = int(
                value.get("expected_lifecycle_epoch", 0) or 0
            )
            actual_lifecycle_epoch = int(
                manifest_before.get("lifecycle_epoch", 1) or 1
            )
            if expected_lifecycle_epoch != actual_lifecycle_epoch:
                raise GeneratedAssetConflictError(
                    "canonical_lifecycle_epoch_conflict"
                )

            exact_revision = int(
                value.get("exact_canonical_revision", 0) or 0
            )
            exact_hash = str(
                value.get("exact_canonical_content_hash", "")
            )
            if exact_revision < 1 or not exact_hash:
                raise GeneratedAssetValidationError(
                    "generated_control_exact_revision_required"
                )
            metadata, _metadata_hash = self._read_active_json_with_hash(
                self._revision_metadata_target(canonical_id, exact_revision),
                None,
            )
            if (
                not metadata
                or metadata.get("canonical_content_hash") != exact_hash
            ):
                raise GeneratedAssetConflictError(
                    "generated_control_exact_revision_conflict"
                )
            matching_grants = [
                (str(grant_id), dict(raw))
                for grant_id, raw in dict(
                    heads_before.get("latest_shared", {})
                ).items()
                if isinstance(raw, Mapping)
                and raw.get("scope_ref") == scope_ref
                and raw.get("state") in {"active", "needs_refresh"}
                and int(raw.get("canonical_revision", 0) or 0)
                == exact_revision
                and str(raw.get("canonical_content_hash", ""))
                == exact_hash
            ]
            if len(matching_grants) != 1:
                raise GeneratedAssetConflictError(
                    "generated_control_current_shared_head_conflict"
                )
            grant_id, head_grant = matching_grants[0]
            access_target = self._revision_access_target(
                canonical_id,
                exact_revision,
            )
            revision_access_before, revision_access_before_hash = (
                self._read_active_json_with_hash(access_target, None)
            )
            if not revision_access_before:
                raise GeneratedAssetConflictError(
                    "generated_revision_access_record_missing"
                )
            access_grant = dict(
                dict(
                    revision_access_before.get("publication_grants", {})
                ).get(grant_id, {})
            )
            if (
                access_grant.get("scope_ref") != scope_ref
                or access_grant.get("state")
                not in {"active", "needs_refresh"}
                or int(access_grant.get("exact_revision", 0) or 0)
                != exact_revision
                or str(access_grant.get("content_hash", "")) != exact_hash
                or int(head_grant.get("acl_version", 0) or 0)
                != int(access_grant.get("acl_version", 0) or 0)
                or int(
                    head_grant.get("scope_lifecycle_epoch", 0) or 0
                )
                != int(
                    access_grant.get("scope_lifecycle_epoch", 0) or 0
                )
            ):
                raise GeneratedAssetConflictError(
                    "generated_control_current_publication_grant_conflict"
                )

            raw_refs = value.get("revoke_attestation_refs")
            if (
                not isinstance(raw_refs, list)
                or not raw_refs
                or any(not isinstance(item, str) or not item for item in raw_refs)
                or len(set(raw_refs)) != len(raw_refs)
            ):
                raise GeneratedAssetValidationError(
                    "generated_control_batch_attestation_refs_invalid"
                )
            revoked_refs = set(raw_refs)
            attestations = manifest_before.get("evidence_attestations", [])
            if not isinstance(attestations, list) or any(
                not isinstance(item, Mapping) for item in attestations
            ):
                raise GeneratedAssetConflictError(
                    "generated_evidence_attestations_invalid"
                )
            active_refs = {
                str(item.get("attestation_ref", ""))
                for item in attestations
                if item.get("state", "active") == "active"
            }
            if not revoked_refs.issubset(active_refs):
                raise GeneratedAssetConflictError(
                    "generated_control_attestation_ref_conflict"
                )

            heads_after = _json_clone(heads_before)
            heads_after["generation"] = expected_generation + 1
            heads_after["updated_at"] = changed_at
            manifest_after = _json_clone(manifest_before)
            manifest_after["maintenance_state"] = (
                "needs_refresh"
                if operation == "mark_needs_refresh"
                else "clean"
            )
            updated_attestations: list[dict[str, Any]] = []
            for attestation in attestations:
                copied = dict(attestation)
                if copied.get("attestation_ref") in revoked_refs:
                    copied["state"] = "revoked"
                    copied["revoked_at"] = changed_at
                updated_attestations.append(copied)
            manifest_after["evidence_attestations"] = updated_attestations
            manifest_after["heads"] = {
                "latest_owner": heads_after.get("latest_owner"),
                "latest_owner_confirmed": heads_after.get(
                    "latest_owner_confirmed"
                ),
                "latest_shared": heads_after.get("latest_shared", {}),
            }
            manifest_after["updated_at"] = changed_at
            revision_access_after = _json_clone(revision_access_before)
            revision_access_after["control_revision"] = int(
                revision_access_before.get("control_revision", 0) or 0
            ) + 1
            revision_access_after["updated_at"] = changed_at

            cursor += 1
            catalog_after = self._upsert_catalog_entry(
                catalog_after,
                manifest_after,
                cursor,
            )
            receipt = {
                "command_id": command_id,
                "command_payload_hash": command_hash,
                "operation": operation,
                "outcome": "completed",
                "canonical_resource_id": canonical_id,
                "exact_canonical_revision": exact_revision,
                "exact_canonical_content_hash": exact_hash,
                "grant_id": grant_id,
                "scope_ref": scope_ref,
                "head_generation": heads_after["generation"],
                "lifecycle_epoch": actual_lifecycle_epoch,
                "change_feed_cursor": cursor,
                "revoked_attestation_refs": sorted(revoked_refs),
                "completed_at": changed_at,
            }
            change = {
                "cursor": cursor,
                "change_type": f"control_{operation}",
                "route_scope": route_scope,
                "canonical_resource_id": canonical_id,
                "manifest": manifest_after,
                "heads": heads_after,
                "control_receipt": receipt,
                "changed_at": changed_at,
            }
            objects.extend(
                (
                    self._mutable_json_object_at_hash(
                        heads_target,
                        heads_after,
                        heads_before_hash,
                    ),
                    self._mutable_json_object_at_hash(
                        manifest_target,
                        manifest_after,
                        manifest_before_hash,
                    ),
                    self._mutable_json_object_at_hash(
                        access_target,
                        revision_access_after,
                        revision_access_before_hash,
                    ),
                    CommitObject.from_json(
                        self._feed_change_target(route_scope, cursor),
                        change,
                        role="change_feed",
                        immutable=True,
                    ),
                    CommitObject.from_json(
                        self._command_receipt_target(
                            route_scope,
                            command_id,
                        ),
                        receipt,
                        role="command_receipt",
                        immutable=True,
                    ),
                )
            )
            receipts.append(receipt)
            head_updates.append(
                {
                    "canonical_resource_id": canonical_id,
                    "head_generation": heads_after["generation"],
                    "operation": operation,
                }
            )
            manifest_updates.append(
                {
                    "canonical_resource_id": canonical_id,
                    "lifecycle_status": manifest_after.get(
                        "lifecycle_status",
                        "active",
                    ),
                    "maintenance_state": manifest_after[
                        "maintenance_state"
                    ],
                }
            )

        feed_after = {
            "route_scope": route_scope,
            "retention_floor": int(
                feed_before.get("retention_floor", 1) or 1
            ),
            "high_watermark": cursor,
            "updated_at": changed_at,
        }
        search_metadata: dict[str, Any] = {}
        search_commit_objects: list[CommitObject] = []
        if _generated_route_search_enabled(route_scope):
            search_objects, search_metadata, search_pointer = (
                self._build_search_generation(
                    route_scope,
                    catalog_after,
                    "",
                    {},
                    current_pointer=search_before,
                )
            )
            search_commit_objects = [
                *search_objects,
                self._mutable_json_object_at_hash(
                    self._search_pointer_target(route_scope),
                    search_pointer,
                    search_before_hash,
                ),
            ]
        objects.extend(
            (
                self._mutable_json_object_at_hash(
                    self._catalog_target(route_scope),
                    catalog_after,
                    catalog_before_hash,
                ),
                self._mutable_json_object_at_hash(
                    self._feed_state_target(route_scope),
                    feed_after,
                    feed_before_hash,
                ),
                *search_commit_objects,
            )
        )
        batch_receipt = {
            "batch_id": batch_id,
            "batch_payload_hash": batch_hash,
            "operation": "atomic_control_batch",
            "outcome": "completed",
            "route_scope": route_scope,
            "control_receipts": receipts,
            "change_feed_cursor": cursor,
            "completed_at": changed_at,
        }
        plan = CommitPlan(
            commit_id=_commit_id(
                proposal_id,
                batch_hash,
                f"control-batch-{_control_retry}",
            ),
            proposal_id=proposal_id,
            proposal_payload_hash=batch_hash,
            objects=tuple(objects),
            receipt_payload=batch_receipt,
            head_update={"batch_id": batch_id, "updates": head_updates},
            manifest_update={
                "batch_id": batch_id,
                "updates": manifest_updates,
            },
            search_generation=search_metadata,
            metadata={
                "route_scope": route_scope,
                "change_cursor": cursor,
                "control_operation": "atomic_control_batch",
                "control_count": len(values),
            },
        )
        try:
            return dict(self._execute_plan(plan)["receipt_payload"])
        except CommitCasConflictError as exc:
            retryable_controls = {
                self._catalog_target(route_scope),
                self._feed_state_target(route_scope),
            }
            if _generated_route_search_enabled(route_scope):
                retryable_controls.add(
                    self._search_pointer_target(route_scope)
                )
            if exc.target_path in retryable_controls and _control_retry < 5:
                return self.apply_control_transitions(
                    principal,
                    values,
                    batch_id=batch_id,
                    _control_retry=_control_retry + 1,
                )
            raise GeneratedAssetConflictError(str(exc)) from exc
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc

    def compact_change_feed(
        self,
        route_scope: str,
        *,
        retain_from_cursor: int,
    ) -> dict[str, Any]:
        """Advance the retained feed floor; old immutable records become unreachable."""

        state = self._feed_state(route_scope)
        floor = int(retain_from_cursor)
        high = int(state.get("high_watermark", 0) or 0)
        if floor < 1 or floor > high + 1:
            raise GeneratedAssetValidationError("generated_change_feed_retention_floor_invalid")
        updated = {**state, "retention_floor": floor, "updated_at": now_iso()}
        proposal_id = f"compact_{uuid.uuid4().hex}"
        payload_hash = sha256_text(f"{route_scope}:{floor}:{high}")
        plan = CommitPlan(
            commit_id=_commit_id(proposal_id, payload_hash),
            proposal_id=proposal_id,
            proposal_payload_hash=payload_hash,
            objects=(self._mutable_json_object(self._feed_state_target(route_scope), updated),),
            receipt_payload={
                "operation": "compact_change_feed",
                "route_scope": route_scope,
                "retention_floor": floor,
                "high_watermark": high,
                "outcome": "completed",
            },
            metadata={"route_scope": route_scope},
        )
        try:
            return dict(self.coordinator.execute(plan)["receipt_payload"])
        except CommitConflictError as exc:
            raise GeneratedAssetConflictError(str(exc)) from exc

    def candidate_manifests(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        route_scope = str(proposal.get("route_scope", ""))
        resource_type = str(proposal.get("resource_type", ""))
        desired_partition = self._proposal_partition(proposal, principal)
        result: list[dict[str, Any]] = []
        for entry in self._catalog(route_scope).get("entries", []):
            if entry.get("lifecycle_status", "active") != "active":
                continue
            if resource_type and entry.get("resource_type") != resource_type:
                continue
            if entry.get("acl_partition") != desired_partition:
                continue
            result.append(entry)
        return result

    def _validate_proposal(
        self,
        principal: AuthenticatedPrincipal,
        proposal: dict[str, Any],
    ) -> None:
        for name in ("proposal_id", "route_scope", "local_resource_id", "resource_type"):
            value = str(proposal.get(name, ""))
            self._validate_id(value, name)
        if proposal.get("owner_user_id") != principal.user_id:
            raise GeneratedAssetAuthorizationError("generated_proposal_owner_principal_mismatch")
        if proposal.get("origin_endpoint_id") != principal.endpoint_id:
            raise GeneratedAssetAuthorizationError("generated_proposal_endpoint_principal_mismatch")
        payload_hash = str(proposal.get("proposal_payload_hash", ""))
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", payload_hash):
            raise GeneratedAssetValidationError("generated_proposal_payload_hash_invalid")
        actual_hash = _payload_hash(proposal, exclude={"proposal_payload_hash", "submitted_at"})
        if actual_hash != payload_hash:
            raise GeneratedAssetConflictError("generated_proposal_payload_hash_mismatch")
        content = str(proposal.get("proposed_content_body", ""))
        local_hash = str(proposal.get("local_content_hash", ""))
        if not content or sha256_text(content) != local_hash:
            raise GeneratedAssetConflictError("generated_proposal_local_body_hash_mismatch")
        try:
            require_clean_canonical_text(
                {
                    "content": content,
                    "route_payload": proposal.get("route_payload", {}),
                },
                error_prefix="central_generated_proposal_text_quality_invalid",
            )
        except ValueError as exc:
            raise GeneratedAssetValidationError(str(exc)) from exc
        if int(proposal.get("local_revision", 0) or 0) < 1:
            raise GeneratedAssetValidationError("generated_proposal_local_revision_invalid")

    def _validate_existing_identity(
        self,
        proposal: Mapping[str, Any],
        manifest: Mapping[str, Any],
    ) -> None:
        if (
            manifest.get("route_scope") != proposal.get("route_scope")
            or manifest.get("resource_type") != proposal.get("resource_type")
        ):
            raise GeneratedAssetConflictError("canonical_generated_asset_identity_conflict")
        proposed_partition = self._proposal_partition(
            proposal,
            AuthenticatedPrincipal(
                user_id=str(proposal.get("owner_user_id", "")),
                endpoint_id=str(proposal.get("origin_endpoint_id", "")),
                team_id=str(manifest.get("team_id", "unknown")),
            ),
        )
        if manifest.get("acl_partition") != proposed_partition:
            raise GeneratedAssetAuthorizationError("canonical_generated_asset_partition_mismatch")

    def _proposal_partition(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        route_payload = dict(proposal.get("route_payload", {}))
        manifest = dict(route_payload.get("manifest", {}))
        explicit = proposal.get("acl_partition") or route_payload.get("acl_partition")
        if isinstance(explicit, dict):
            partition = _json_clone(explicit)
        else:
            scope_ref = str(proposal.get("governed_scope_ref", ""))
            discover = set(manifest.get("discover_principals", []))
            shared = any(not str(item).startswith(f"user:{principal.user_id}") for item in discover)
            if shared:
                partition = {
                    "kind": "project",
                    "scope_ref": scope_ref,
                    "acl_version": int(proposal.get("expected_acl_version", 0) or 0),
                    "lifecycle_epoch": int(proposal.get("observed_scope_lifecycle_epoch", 0) or 0),
                    "access_principals": [f"user:{principal.user_id}"],
                }
            else:
                partition = {"kind": "owner_private", "owner_user_id": principal.user_id}
        kind = str(partition.get("kind", ""))
        if kind == "owner_private":
            if partition.get("owner_user_id") != principal.user_id:
                raise GeneratedAssetAuthorizationError("owner_private_partition_mismatch")
        elif kind == "project":
            if not partition.get("scope_ref"):
                raise GeneratedAssetValidationError("project_partition_scope_required")
            if (
                self.scope_directory is not None
                and principal.team_id != "unknown"
            ):
                scope = self.scope_directory.authorize_governed_scope(
                    principal,
                    str(partition["scope_ref"]),
                    "propose",
                    int(partition.get("acl_version", 0) or 0),
                    int(partition.get("lifecycle_epoch", 0) or 0),
                )
                partition["access_principals"] = sorted(
                    set(scope.access_principals)
                )
        else:
            raise GeneratedAssetValidationError("generated_acl_partition_invalid")
        return partition

    def _authorize_manifest(
        self,
        principal: AuthenticatedPrincipal,
        manifest: Mapping[str, Any],
        operation: str,
        *,
        scope_ref: str = "",
        allow_tombstone: bool = False,
        allow_needs_refresh: bool = False,
    ) -> None:
        if not allow_tombstone and manifest.get("lifecycle_status", "active") != "active":
            raise GeneratedAssetAuthorizationError("canonical_generated_asset_inactive")
        partition = dict(manifest.get("acl_partition", {}))
        kind = partition.get("kind")
        if kind == "owner_private":
            if partition.get("owner_user_id") == principal.user_id:
                return
            if not scope_ref:
                raise GeneratedAssetAuthorizationError("canonical_generated_asset_owner_or_grant_required")
            grants = [
                item
                for item in dict(manifest.get("heads", {})).get("latest_shared", {}).values()
                if item.get("scope_ref") == scope_ref
                and (
                    item.get("state") == "active"
                    or allow_needs_refresh and item.get("state") == "needs_refresh"
                )
            ]
            if not grants:
                raise GeneratedAssetAuthorizationError("canonical_generated_asset_active_grant_required")
            if self.scope_directory is not None:
                grant = grants[0]
                self.scope_directory.authorize_governed_scope(
                    principal,
                    scope_ref,
                    operation,
                    int(grant.get("acl_version", 0) or 0),
                    int(
                        grant.get("scope_lifecycle_epoch", 0) or 0
                    ),
                )
                return
            if not any(
                _principal_matches_access(
                    principal,
                    item.get("access_principals", []),
                )
                for item in grants
            ):
                raise GeneratedAssetAuthorizationError(
                    "canonical_generated_asset_grant_access_required"
                )
            return
        if kind != "project":
            raise GeneratedAssetAuthorizationError("canonical_generated_asset_partition_invalid")
        actual_scope = str(partition.get("scope_ref", ""))
        if scope_ref and scope_ref != actual_scope:
            raise GeneratedAssetAuthorizationError("canonical_generated_asset_scope_mismatch")
        if self.scope_directory is not None:
            self.scope_directory.authorize_governed_scope(
                principal,
                actual_scope,
                operation,
                int(partition.get("acl_version", 0) or 0),
                int(partition.get("lifecycle_epoch", 0) or 0),
            )
            return
        if not _principal_matches_access(
            principal,
            partition.get("access_principals", []),
        ):
            raise GeneratedAssetAuthorizationError(
                "canonical_generated_asset_scope_access_required"
            )

    def _authorize_revision(
        self,
        principal: AuthenticatedPrincipal,
        manifest: Mapping[str, Any],
        metadata: Mapping[str, Any],
        revision_access: Mapping[str, Any],
        *,
        scope_ref: str,
        grant_id: str,
    ) -> None:
        partition = dict(metadata.get("acl_partition", manifest.get("acl_partition", {})))
        if partition.get("kind") == "owner_private":
            if partition.get("owner_user_id") == principal.user_id:
                if revision_access.get("owner_read_state", "active") != "active":
                    raise GeneratedAssetAuthorizationError("canonical_revision_owner_read_inactive")
                return
        if not scope_ref or not grant_id:
            raise GeneratedAssetAuthorizationError("shared_revision_scope_and_grant_required")
        grant = dict(revision_access.get("publication_grants", {})).get(grant_id)
        if not grant or grant.get("scope_ref") != scope_ref:
            raise GeneratedAssetAuthorizationError("canonical_revision_not_published_to_grant")
        if grant.get("state") == "withdrawn":
            raise GeneratedAssetAuthorizationError("canonical_revision_grant_withdrawn")
        if grant.get("state") == "needs_refresh":
            # Stale shared revisions are never discoverable by default, but an
            # explicit exact read remains available to an authorized caller.
            pass
        elif grant.get("state") != "active":
            raise GeneratedAssetAuthorizationError("canonical_revision_grant_inactive")
        self._authorize_manifest(
            principal,
            manifest,
            "read",
            scope_ref=scope_ref,
            allow_needs_refresh=grant.get("state") == "needs_refresh",
        )

    def _resolve_head(
        self,
        manifest: Mapping[str, Any],
        heads: Mapping[str, Any],
        requested_head: str,
        *,
        scope_ref: str,
        grant_id: str,
    ) -> dict[str, Any]:
        if requested_head in {"latest_owner", "latest_owner_confirmed"}:
            if dict(manifest.get("acl_partition", {})).get("kind") != "owner_private":
                raise GeneratedAssetAuthorizationError("owner_head_not_available_for_shared_asset")
            ref = heads.get(requested_head)
        elif requested_head == "latest_shared":
            if not scope_ref or not grant_id:
                raise GeneratedAssetAuthorizationError("shared_head_scope_and_grant_required")
            ref = dict(heads.get("latest_shared", {})).get(grant_id)
            if ref and (
                ref.get("scope_ref") != scope_ref
                or ref.get("state") != "active"
            ):
                ref = None
        else:
            raise GeneratedAssetValidationError("canonical_generated_head_invalid")
        if not isinstance(ref, dict):
            raise FileNotFoundError("canonical_generated_head_not_found")
        return ref

    def _resolve_write_head(
        self,
        proposal: Mapping[str, Any],
        decision: GeneratedRouteDecision,
        manifest: Mapping[str, Any] | None,
    ) -> tuple[str, str]:
        partition = dict((manifest or {}).get("acl_partition") or self._proposal_partition(
            proposal,
            AuthenticatedPrincipal(
                user_id=str(proposal["owner_user_id"]),
                endpoint_id=str(proposal["origin_endpoint_id"]),
                team_id=str((manifest or {}).get("team_id", "unknown")),
            ),
        ))
        if partition.get("kind") == "owner_private":
            head_name = decision.head_name or "latest_owner"
            if head_name not in {"latest_owner", "latest_owner_confirmed"}:
                raise GeneratedAssetValidationError("owner_generated_head_invalid")
            return head_name, ""
        head_name = decision.head_name or "latest_shared"
        if head_name != "latest_shared":
            raise GeneratedAssetValidationError("project_generated_head_invalid")
        grant_id = decision.grant_id or _grant_id(str(partition.get("scope_ref", "")))
        return head_name, grant_id

    @staticmethod
    def _decision_observed_target_ref(
        decision: GeneratedRouteDecision,
    ) -> CanonicalRevisionRef | None:
        revision = decision.observed_target_revision
        content_hash = decision.observed_target_content_hash
        if isinstance(revision, bool) or not isinstance(revision, int):
            raise GeneratedAssetValidationError(
                "generated_decision_observed_target_revision_invalid"
            )
        if revision == 0 and not content_hash:
            return None
        if revision < 1 or re.fullmatch(
            r"sha256:[0-9a-f]{64}",
            str(content_hash),
        ) is None:
            raise GeneratedAssetValidationError(
                "generated_decision_observed_target_ref_invalid"
            )
        if not decision.actual_candidate_id:
            raise GeneratedAssetValidationError(
                "generated_decision_observed_target_id_required"
            )
        return CanonicalRevisionRef(revision, str(content_hash))

    @classmethod
    def _require_observed_target_is_current(
        cls,
        decision: GeneratedRouteDecision,
        *,
        canonical_resource_id: str,
        current_ref: Mapping[str, Any] | None,
    ) -> None:
        observed = cls._decision_observed_target_ref(decision)
        if observed is None:
            return
        if (
            decision.actual_candidate_id != canonical_resource_id
            or current_ref is None
            or int(current_ref.get("canonical_revision", 0) or 0)
            != observed.canonical_revision
            or str(current_ref.get("canonical_content_hash", ""))
            != observed.canonical_content_hash
        ):
            raise GeneratedDecisionStaleError(
                "generated_semantic_decision_target_advanced"
            )

    @classmethod
    def _decision_has_observed_target(
        cls,
        decision: GeneratedRouteDecision,
    ) -> bool:
        return cls._decision_observed_target_ref(decision) is not None

    def _write_head_ref(
        self,
        heads: Mapping[str, Any],
        head_name: str,
        grant_id: str,
    ) -> dict[str, Any] | None:
        if head_name == "latest_shared":
            value = dict(heads.get("latest_shared", {})).get(grant_id)
        else:
            value = heads.get(head_name)
        return dict(value) if isinstance(value, dict) else None

    def _set_write_head(
        self,
        heads: dict[str, Any],
        head_name: str,
        grant_id: str,
        ref: CanonicalRevisionRef,
        partition: Mapping[str, Any],
    ) -> None:
        if head_name == "latest_shared":
            shared = dict(heads.get("latest_shared", {}))
            shared[grant_id] = {
                **ref.as_dict(),
                "grant_id": grant_id,
                "scope_ref": partition.get("scope_ref", ""),
                "acl_version": int(partition.get("acl_version", 0) or 0),
                "scope_lifecycle_epoch": int(
                    partition.get("lifecycle_epoch", 0) or 0
                ),
                "access_principals": list(
                    partition.get("access_principals", [])
                ),
                "state": "active",
            }
            heads["latest_shared"] = shared
        else:
            heads[head_name] = ref.as_dict()

    def _revision_publish_records(
        self,
        partition: Mapping[str, Any],
        head_name: str,
        grant_id: str,
    ) -> list[dict[str, Any]]:
        if partition.get("kind") == "owner_private":
            return [{"kind": "owner_private", "owner_user_id": partition.get("owner_user_id", "")}]
        return [{
            "kind": "scope_grant",
            "grant_id": grant_id,
            "scope_ref": partition.get("scope_ref", ""),
            "acl_version": int(partition.get("acl_version", 0) or 0),
            "scope_lifecycle_epoch": int(
                partition.get("lifecycle_epoch", 0) or 0
            ),
            "state": "active",
        }]

    def _initial_revision_access(
        self,
        principal: AuthenticatedPrincipal,
        partition: Mapping[str, Any],
        head_name: str,
        grant_id: str,
        revision: int,
        content_hash: str,
    ) -> dict[str, Any]:
        grants: dict[str, Any] = {}
        if head_name == "latest_shared":
            grants[grant_id] = {
                "grant_id": grant_id,
                "scope_ref": partition.get("scope_ref", ""),
                "exact_revision": revision,
                "content_hash": content_hash,
                "acl_version": int(partition.get("acl_version", 0) or 0),
                "scope_lifecycle_epoch": int(
                    partition.get("lifecycle_epoch", 0) or 0
                ),
                "access_principals": list(
                    partition.get("access_principals", [])
                ),
                "state": "active",
            }
        return {
            "canonical_revision": revision,
            "canonical_content_hash": content_hash,
            "owner_user_id": (
                principal.user_id if partition.get("kind") == "owner_private" else ""
            ),
            "owner_read_state": "active",
            "confirmation_state": "inferred",
            "publication_grants": grants,
            "control_revision": 1,
            "updated_at": now_iso(),
        }

    def _canonical_manifest(
        self,
        proposal: Mapping[str, Any],
        decision: GeneratedRouteDecision,
        principal: AuthenticatedPrincipal,
        canonical_resource_id: str,
        ref: CanonicalRevisionRef,
        heads: Mapping[str, Any],
        partition: Mapping[str, Any],
        previous: Mapping[str, Any] | None,
    ) -> dict[str, Any]:
        supplied = _json_clone(decision.manifest)
        forbidden = {
            "locator",
            "path_display",
            "relative_path",
            "repo_fingerprint",
            "snapshot_policy",
            "source",
        }
        if forbidden.intersection(supplied):
            raise GeneratedAssetValidationError("generated_manifest_contains_artifact_source_fields")
        route_payload_manifest = dict(dict(proposal.get("route_payload", {})).get("manifest", {}))
        merged = {**route_payload_manifest, **supplied}
        governed_scope_ref = str(proposal.get("governed_scope_ref", ""))
        return {
            **{
                key: value
                for key, value in merged.items()
                if key not in forbidden
                and key not in {"resource_ref", "revision_ref", "identity_kind", "manifest_kind"}
            },
            "manifest_kind": "generated_route_asset",
            "identity_kind": "canonical_generated_asset",
            "route_scope": proposal["route_scope"],
            "owner_user_id": proposal.get("owner_user_id", ""),
            "origin_endpoint_id": proposal.get("origin_endpoint_id", ""),
            "local_resource_id": proposal.get("local_resource_id", ""),
            "local_revision": int(proposal.get("local_revision", 0) or 0),
            "local_content_hash": proposal.get("local_content_hash", ""),
            "resource_type": proposal["resource_type"],
            "canonical_resource_id": canonical_resource_id,
            "resource_ref": canonical_resource_id,
            "owner_user_id": principal.user_id,
            "team_id": principal.team_id,
            "governed_scope_ref": governed_scope_ref,
            "acl_partition": _json_clone(partition),
            "revision_ref": {
                "requested_head": "latest_owner" if partition.get("kind") == "owner_private" else "latest_shared",
                "resolved_canonical_revision": ref.canonical_revision,
                "canonical_content_hash": ref.canonical_content_hash,
            },
            "heads": {
                "latest_owner": heads.get("latest_owner"),
                "latest_owner_confirmed": heads.get("latest_owner_confirmed"),
                "latest_shared": heads.get("latest_shared", {}),
            },
            "latest_canonical_revision": ref.canonical_revision,
            "search_projection": _json_clone(decision.search_projection),
            "maintenance_state": str(
                merged.get("maintenance_state")
                or (previous or {}).get("maintenance_state", "clean")
            ),
            "lifecycle_status": "active",
            "lifecycle_epoch": int((previous or {}).get("lifecycle_epoch", 1) or 1),
            "created_at": str((previous or {}).get("created_at") or now_iso()),
            "updated_at": now_iso(),
        }

    def _receipt(
        self,
        proposal: Mapping[str, Any],
        decision: GeneratedRouteDecision,
        *,
        outcome: str,
        canonical_resource_id: str,
        accepted_ref: CanonicalRevisionRef | None,
        actual_committed_parent: int,
        receipt_cursor: int,
        binding_action: str,
        reason: str = "",
    ) -> dict[str, Any]:
        if outcome not in _TERMINAL_OUTCOMES:
            raise GeneratedAssetValidationError("generated_receipt_outcome_invalid")
        return {
            "proposal_id": proposal["proposal_id"],
            "proposal_payload_hash": proposal["proposal_payload_hash"],
            "route_scope": proposal["route_scope"],
            "owner_user_id": proposal.get("owner_user_id", ""),
            "origin_endpoint_id": proposal.get("origin_endpoint_id", ""),
            "local_resource_id": proposal.get("local_resource_id", ""),
            "local_revision": int(proposal.get("local_revision", 0) or 0),
            "local_content_hash": proposal.get("local_content_hash", ""),
            "outcome": outcome,
            "engine_action": decision.engine_action,
            "route_decision_code": decision.route_decision_code,
            "canonical_resource_id": canonical_resource_id,
            "accepted_canonical_revision": accepted_ref.canonical_revision if accepted_ref else 0,
            "accepted_canonical_content_hash": accepted_ref.canonical_content_hash if accepted_ref else "",
            "binding_action": binding_action,
            "input_base_revision": int(proposal.get("base_canonical_revision", 0) or 0),
            "input_base_content_hash": str(proposal.get("base_canonical_content_hash", "")),
            "actual_committed_parent": actual_committed_parent,
            "reason": reason or decision.reason,
            "completed_at": now_iso(),
            "receipt_cursor": receipt_cursor,
        }

    def _append_binding_receipt(
        self,
        previous_manifest: Mapping[str, Any] | None,
        proposal: Mapping[str, Any],
        receipt: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        rows = [
            item
            for item in _generated_binding_receipts(previous_manifest or {})
            if item.get("proposal_id") != proposal.get("proposal_id")
        ]
        rows.append({
            "proposal_id": proposal.get("proposal_id", ""),
            "proposal_payload_hash": proposal.get("proposal_payload_hash", ""),
            "owner_user_id": proposal.get("owner_user_id", ""),
            "origin_endpoint_id": proposal.get("origin_endpoint_id", ""),
            "local_resource_id": proposal.get("local_resource_id", ""),
            "local_revision": int(proposal.get("local_revision", 0) or 0),
            "local_content_hash": proposal.get("local_content_hash", ""),
            "canonical_resource_id": receipt.get("canonical_resource_id", ""),
            "accepted_canonical_revision": int(receipt.get("accepted_canonical_revision", 0) or 0),
            "accepted_canonical_content_hash": receipt.get("accepted_canonical_content_hash", ""),
            "binding_action": receipt.get("binding_action", ""),
            "receipt_cursor": int(receipt.get("receipt_cursor", 0) or 0),
        })
        rows.sort(key=lambda item: (int(item.get("receipt_cursor", 0)), str(item.get("proposal_id", ""))))
        return rows

    def _build_search_generation(
        self,
        route_scope: str,
        catalog: Mapping[str, Any],
        changed_resource_id: str,
        changed_projection: Mapping[str, Any],
        *,
        current_pointer: Mapping[str, Any] | None = None,
    ) -> tuple[list[CommitObject], dict[str, Any], dict[str, Any]]:
        if not _generated_route_search_enabled(route_scope):
            raise GeneratedAssetValidationError(
                "generated_search_route_scope_not_indexed"
            )
        current = (
            _json_clone(dict(current_pointer))
            if current_pointer is not None
            else self._read_active_json(
                self._search_pointer_target(route_scope),
                {},
            )
        )
        base_generation_id = str(current.get("generation_id", ""))
        generation_id = f"generation_{uuid.uuid4().hex}"
        objects: list[CommitObject] = []
        search_documents: list[dict[str, Any]] = []
        for entry in sorted(
            catalog.get("entries", []),
            key=lambda item: str(item.get("canonical_resource_id", "")),
        ):
            if entry.get("lifecycle_status", "active") != "active":
                continue
            resource_id = str(entry.get("canonical_resource_id", ""))
            projection = (
                _json_clone(changed_projection)
                if resource_id == changed_resource_id and changed_projection
                else _json_clone(entry.get("search_projection", {}))
            )
            canonical_revision = int(
                entry.get("latest_canonical_revision", 0) or 0
            )
            compact_members = _compact_design_artifact_members(
                entry.get("artifact_members", [])
            )
            document = {
                "canonical_resource_id": resource_id,
                "route_scope": entry.get("route_scope", ""),
                "resource_type": entry.get("resource_type", ""),
                "contributor_user_ids": _generated_contributor_user_ids(
                    entry
                ),
                "governed_scope_ref": entry.get("governed_scope_ref", ""),
                "subject": projection.get("subject", entry.get("title", "")),
                "summary": projection.get("summary", entry.get("summary", "")),
                "evolution_excerpt": projection.get("evolution_excerpt", entry.get("evolution_excerpt", "")),
                "module_terms": projection.get("module_terms", entry.get("module_terms", [])),
                "artifact_members": compact_members,
                "artifact_member_count": len(
                    entry.get("artifact_members", [])
                    if isinstance(entry.get("artifact_members"), list)
                    else []
                ),
                "artifact_members_truncated": len(
                    entry.get("artifact_members", [])
                    if isinstance(entry.get("artifact_members"), list)
                    else []
                ) > len(compact_members),
                "tags": projection.get("tags", entry.get("tags", [])),
                "intents": projection.get("intents", entry.get("intents", [])),
                "question_types": projection.get("question_types", []),
                "design_domain": projection.get(
                    "design_domain", entry.get("design_domain", "")
                ),
                "object_kind": projection.get(
                    "object_kind", entry.get("object_kind", "")
                ),
                "object_level": entry.get("object_level", ""),
                "standalone_value": entry.get("standalone_value", ""),
                "parent_object_key": entry.get(
                    "parent_object_key", ""
                ),
                "design_object_key": projection.get(
                    "design_object_key",
                    entry.get("design_object_key", ""),
                ),
                "canonical_name": projection.get(
                    "canonical_name", entry.get("canonical_name", "")
                ),
                "object_aliases": projection.get(
                    "object_aliases", entry.get("object_aliases", [])
                ),
                "governed_scope_type": entry.get(
                    "governed_scope_type", ""
                ),
                "governed_scope_id": entry.get("governed_scope_id", ""),
                "canonical_revision": canonical_revision,
                "canonical_content_hash": (
                    _generated_search_entry_content_hash(
                        entry,
                        canonical_revision,
                    )
                ),
                "acl_partition": entry.get("acl_partition", {}),
                "publication_grants": dict(entry.get("heads", {})).get("latest_shared", {}),
                "updated_at": entry.get("updated_at", now_iso()),
            }
            search_documents.append(document)
            objects.append(
                CommitObject.from_json(
                    self._search_document_target(
                        route_scope,
                        generation_id,
                        resource_id,
                    ),
                    document,
                    role="search_generation",
                    immutable=True,
                )
            )
        objects.append(
            CommitObject(
                target_path=self._search_sqlite_target(
                    route_scope,
                    generation_id,
                ),
                content=_generated_search_sqlite_bytes(
                    route_scope=route_scope,
                    generation_id=generation_id,
                    documents=search_documents,
                ),
                role="search_generation",
                immutable=True,
            )
        )
        document_count = len(search_documents)
        objects.append(
            CommitObject.from_json(
                self._search_generation_target(route_scope, generation_id),
                {
                    "index_schema_version": GENERATED_SEARCH_INDEX_SCHEMA,
                    "generation_id": generation_id,
                    "base_generation_id": base_generation_id,
                    "route_scope": route_scope,
                    "document_count": document_count,
                    "completed_at": now_iso(),
                },
                role="search_generation",
                immutable=True,
            )
        )
        digest = compute_generation_digest(objects)
        metadata = {
            "base_generation_id": base_generation_id,
            "generation_id": generation_id,
            "digest": digest,
        }
        pointer = {
            **metadata,
            "index_schema_version": GENERATED_SEARCH_INDEX_SCHEMA,
            "route_scope": route_scope,
            "document_count": document_count,
            "catalog_high_watermark": int(
                catalog.get("high_watermark", 0) or 0
            ),
            "candidate_scan_budget": (
                _GENERATED_SEARCH_CANDIDATE_BUDGET
            ),
            "published_at": now_iso(),
        }
        return objects, metadata, pointer

    def _execute_plan(self, plan: CommitPlan) -> dict[str, Any]:
        journal = self.coordinator.execute(plan)
        generation_id = str(plan.search_generation.get("generation_id", ""))
        route_scope = str(plan.metadata.get("route_scope", ""))
        if generation_id and _generated_route_search_enabled(route_scope):
            self._prune_search_generations(
                route_scope,
                active_generation_id=generation_id,
            )
        return journal

    def _prune_search_generations(
        self,
        route_scope: str,
        *,
        active_generation_id: str,
    ) -> dict[str, Any]:
        pointer, pointer_hash = self._read_active_json_with_hash(
            self._search_pointer_target(route_scope),
            {},
        )
        if str(pointer.get("generation_id", "")) != active_generation_id:
            return {
                "removed_target_count": 0,
                "deferred_target_count": 0,
                "removed_targets": [],
                "deferred_targets": [],
                "skipped": True,
                "reason": "generated_search_pointer_advanced",
            }
        retained: list[str] = []
        generation_id = active_generation_id
        while (
            generation_id
            and generation_id not in retained
            and len(retained) < _GENERATED_SEARCH_GENERATIONS_TO_KEEP
        ):
            if re.fullmatch(r"generation_[0-9a-f]{32}", generation_id) is None:
                raise GeneratedAssetConflictError(
                    "generated_search_generation_id_invalid"
                )
            retained.append(generation_id)
            try:
                generation = json.loads(
                    self.coordinator.read_committed_bytes(
                        self._search_generation_target(
                            route_scope,
                            generation_id,
                        )
                    ).decode("utf-8")
                )
            except FileNotFoundError:
                break
            if not isinstance(generation, Mapping):
                raise GeneratedAssetConflictError(
                    "generated_search_generation_metadata_invalid"
                )
            generation_id = str(generation.get("base_generation_id", ""))

        generation_root = (
            "indexes/generated-route-search/"
            f"{route_scope}/generations/"
        )
        return self.coordinator.prune_derived_immutable_targets(
            target_prefix=generation_root,
            retained_prefixes=[
                f"{generation_root}{generation}/"
                for generation in retained
            ],
            role="search_generation",
            guard_target_path=self._search_pointer_target(route_scope),
            expected_guard_content_hash=pointer_hash,
        )

    def _upsert_catalog_entry(
        self,
        catalog: Mapping[str, Any],
        manifest: Mapping[str, Any],
        high_watermark: int,
    ) -> dict[str, Any]:
        entries = [
            item
            for item in catalog.get("entries", [])
            if item.get("canonical_resource_id") != manifest.get("canonical_resource_id")
        ]
        entries.append(_json_clone(manifest))
        entries.sort(key=lambda item: str(item.get("canonical_resource_id", "")))
        return {
            "route_scope": manifest.get("route_scope", catalog.get("route_scope", "")),
            "catalog_revision": int(catalog.get("catalog_revision", 0) or 0) + 1,
            "high_watermark": high_watermark,
            "entries": entries,
            "updated_at": now_iso(),
        }

    def _catalog_projections_for_principal(
        self,
        principal: AuthenticatedPrincipal,
        entry: Mapping[str, Any],
        *,
        governed_scope_ref: str,
        shared_only: bool = False,
    ) -> list[dict[str, Any]]:
        partition = dict(entry.get("acl_partition", {}))
        is_owner = (
            partition.get("kind") == "owner_private"
            and partition.get("owner_user_id") == principal.user_id
        )
        if is_owner and not governed_scope_ref and not shared_only:
            try:
                self._authorize_manifest(principal, entry, "discover", allow_tombstone=True)
            except (GeneratedAssetAuthorizationError, GovernanceAuthorizationError, GovernanceConflictError):
                return []
            return [_json_clone(entry)]

        if entry.get("lifecycle_status", "active") != "active" and partition.get("kind") == "project":
            scope_ref = str(partition.get("scope_ref", ""))
            if governed_scope_ref and governed_scope_ref != scope_ref:
                return []
            try:
                self._authorize_manifest(
                    principal,
                    entry,
                    "discover",
                    scope_ref=scope_ref,
                    allow_tombstone=True,
                )
            except (GeneratedAssetAuthorizationError, GovernanceAuthorizationError, GovernanceConflictError):
                return []
            projection = _json_clone(entry)
            projection.pop("binding_receipts", None)
            return [projection]

        projections: list[dict[str, Any]] = []
        shared = dict(dict(entry.get("heads", {})).get("latest_shared", {}))
        for grant_id, grant in sorted(shared.items()):
            scope_ref = str(grant.get("scope_ref", ""))
            if grant.get("state") != "active":
                continue
            if governed_scope_ref and scope_ref != governed_scope_ref:
                continue
            try:
                self._authorize_manifest(
                    principal,
                    entry,
                    "discover",
                    scope_ref=scope_ref,
                    allow_tombstone=True,
                )
            except (GeneratedAssetAuthorizationError, GovernanceAuthorizationError, GovernanceConflictError):
                continue
            projection = _json_clone(entry)
            projection["governed_scope_ref"] = scope_ref
            projection["requested_head"] = "latest_shared"
            projection["grant_id"] = grant_id
            projection["resolved_canonical_revision"] = int(grant.get("canonical_revision", 0) or 0)
            projection["canonical_content_hash"] = str(grant.get("canonical_content_hash", ""))
            projection["heads"] = {
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": {grant_id: _json_clone(grant)},
            }
            if shared_only or not is_owner:
                projection.pop("binding_receipts", None)
            projections.append(projection)
        return projections

    def _search_selectors_for_entry(
        self,
        principal: AuthenticatedPrincipal,
        entry: Mapping[str, Any],
    ) -> list[dict[str, Any]]:
        partition = dict(entry.get("acl_partition", {}))
        is_owner = (
            partition.get("kind") == "owner_private"
            and partition.get("owner_user_id") == principal.user_id
        )
        raw_selectors: list[dict[str, Any]] = []
        if is_owner:
            try:
                self._authorize_manifest(
                    principal,
                    entry,
                    "discover",
                )
            except (
                GeneratedAssetAuthorizationError,
                GovernanceAuthorizationError,
                GovernanceConflictError,
            ):
                return []
            heads = dict(entry.get("heads", {}))
            ref = heads.get("latest_owner") or heads.get(
                "latest_owner_confirmed"
            )
            if isinstance(ref, Mapping):
                raw_selectors.append(
                    {
                        "requested_head": "latest_owner",
                        "scope_ref": "",
                        "grant_id": "",
                        "exact_revision": int(
                            ref.get("canonical_revision", 0) or 0
                        ),
                        "content_hash": str(
                            ref.get("canonical_content_hash", "")
                        ),
                        "visibility": "private",
                    }
                )
        else:
            for projection in self._catalog_projections_for_principal(
                principal,
                entry,
                governed_scope_ref="",
            ):
                grant_id = str(projection.get("grant_id", ""))
                scope_ref = str(
                    projection.get("governed_scope_ref", "")
                )
                if not grant_id or not scope_ref:
                    continue
                raw_selectors.append(
                    {
                        "requested_head": "latest_shared",
                        "scope_ref": scope_ref,
                        "grant_id": grant_id,
                        "exact_revision": int(
                            projection.get(
                                "resolved_canonical_revision", 0
                            )
                            or 0
                        ),
                        "content_hash": str(
                            projection.get("canonical_content_hash", "")
                        ),
                        "visibility": "workspace",
                    }
                )
        result: list[dict[str, Any]] = []
        canonical_id = str(entry.get("canonical_resource_id", ""))
        for selector in raw_selectors:
            revision = int(selector.get("exact_revision", 0) or 0)
            content_hash = str(selector.get("content_hash", ""))
            if revision < 1 or not re.fullmatch(
                r"sha256:[0-9a-f]{64}", content_hash
            ):
                continue
            metadata = self.get_revision_metadata(canonical_id, revision)
            access = self.get_revision_access(canonical_id, revision)
            if not metadata or not access:
                continue
            if str(metadata.get("canonical_content_hash", "")) != content_hash:
                continue
            try:
                self._authorize_revision(
                    principal,
                    entry,
                    metadata,
                    access,
                    scope_ref=str(selector["scope_ref"]),
                    grant_id=str(selector["grant_id"]),
                )
            except (
                GeneratedAssetAuthorizationError,
                GovernanceAuthorizationError,
                GovernanceConflictError,
            ):
                continue
            result.append(selector)
        result.sort(
            key=lambda item: (
                str(item.get("scope_ref", "")),
                str(item.get("grant_id", "")),
                int(item.get("exact_revision", 0) or 0),
            )
        )
        return result

    def _generated_search_candidate_ids(
        self,
        *,
        route_scope: str,
        generation_id: str,
        principal: AuthenticatedPrincipal,
        posting_terms: Sequence[str],
        limit: int,
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Read a fixed-size candidate set from one immutable generation.

        Central shared recall is partitioned by the exact current Scope ACL
        version and lifecycle epoch.  A stale grant therefore cannot consume
        the bounded candidate window before canonical re-authorization.
        """

        page_limit = max(
            1,
            min(int(limit), _GENERATED_SEARCH_CANDIDATE_BUDGET),
        )
        target = self._search_sqlite_target(route_scope, generation_id)
        try:
            path = self.coordinator.resolve_committed_target(target)
        except FileNotFoundError:
            return {
                "canonical_resource_ids": [],
                "candidate_total_hint": 0,
                "truncated": False,
            }
        uri = path.as_uri() + "?mode=ro&immutable=1"
        requested_scope_refs = (
            None
            if required_governed_scope_refs is None
            else {
                str(scope_ref).strip()
                for scope_ref in required_governed_scope_refs
                if str(scope_ref).strip()
            }
        )
        if self.scope_directory is not None:
            authorized = self.scope_directory.collect_authorized_governed_scopes(
                principal,
                "read",
            )
            partitions = (
                [f"owner:{principal.user_id}"]
                if requested_scope_refs is None
                else []
            )
            partitions.extend(
                _generated_authorized_scope_partitions(
                    authorized.get("items", []),
                    requested_scope_refs=requested_scope_refs,
                )
            )
        elif requested_scope_refs is None:
            # Standalone repositories have no central scope authority.  Their
            # closed index uses the proposal's exact member projection rather
            # than a global shared bucket.
            partitions = [
                f"owner:{principal.user_id}",
                f"access:user:{principal.user_id}",
                f"access:team:{principal.team_id}",
            ]
        else:
            partitions = [
                f"access-scope:{scope_ref}:{principal_ref}"
                for scope_ref in sorted(requested_scope_refs)
                for principal_ref in (
                    f"user:{principal.user_id}",
                    f"team:{principal.team_id}",
                )
            ]
        if not partitions:
            return {
                "canonical_resource_ids": [],
                "candidate_total_hint": 0,
                "truncated": False,
            }
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            meta = {
                str(row["key"]): str(row["value"])
                for row in connection.execute(
                    "SELECT key, value FROM search_meta"
                )
            }
            if (
                meta.get("index_schema_version")
                != GENERATED_SEARCH_INDEX_SCHEMA
                or meta.get("route_scope") != route_scope
                or meta.get("generation_id") != generation_id
                or int(meta.get("candidate_budget", "0") or 0)
                != _GENERATED_SEARCH_CANDIDATE_BUDGET
            ):
                raise GeneratedAssetConflictError(
                    "generated_search_index_metadata_invalid"
                )
            partition_marks = ",".join("?" for _ in partitions)
            if posting_terms:
                terms = list(
                    dict.fromkeys(str(item) for item in posting_terms)
                )[:_GENERATED_SEARCH_MAX_QUERY_TERMS]
                term_marks = ",".join("?" for _ in terms)
                parameters = [*partitions, *terms]
                stats = connection.execute(
                    "SELECT COUNT(DISTINCT posting.resource_id) "
                    "AS total_count "
                    "FROM postings posting "
                    "JOIN resource_partitions partition "
                    "ON partition.resource_id=posting.resource_id "
                    f"WHERE partition.partition_key IN ({partition_marks}) "
                    f"AND posting.term IN ({term_marks})",
                    parameters,
                ).fetchone()
                rows = connection.execute(
                    "SELECT posting.resource_id, "
                    "COUNT(DISTINCT posting.term) AS hit_count "
                    "FROM postings posting "
                    "JOIN resource_partitions partition "
                    "ON partition.resource_id=posting.resource_id "
                    f"WHERE partition.partition_key IN ({partition_marks}) "
                    f"AND posting.term IN ({term_marks}) "
                    "GROUP BY posting.resource_id "
                    "ORDER BY hit_count DESC, posting.resource_id ASC "
                    "LIMIT ?",
                    [*parameters, page_limit + 1],
                ).fetchall()
            else:
                stats = connection.execute(
                    "SELECT COUNT(DISTINCT resource_id) AS total_count "
                    "FROM resource_partitions "
                    f"WHERE partition_key IN ({partition_marks})",
                    partitions,
                ).fetchone()
                rows = connection.execute(
                    "SELECT DISTINCT resource_id "
                    "FROM resource_partitions "
                    f"WHERE partition_key IN ({partition_marks}) "
                    "ORDER BY resource_id ASC "
                    "LIMIT ?",
                    [*partitions, page_limit + 1],
                ).fetchall()
            ids = [str(row["resource_id"]) for row in rows[:page_limit]]
            if any(not _SAFE_ID.fullmatch(item) for item in ids):
                raise GeneratedAssetConflictError(
                    "generated_search_index_resource_id_invalid"
                )
            return {
                "canonical_resource_ids": ids,
                "candidate_total_hint": int(stats["total_count"] or 0),
                "truncated": int(stats["total_count"] or 0) > page_limit
                or len(rows) > page_limit,
            }
        except (sqlite3.DatabaseError, KeyError, TypeError, ValueError) as exc:
            raise GeneratedAssetConflictError(
                "generated_search_index_invalid"
            ) from exc
        finally:
            connection.close()

    def _generated_contributor_candidate_ids(
        self,
        *,
        route_scope: str,
        generation_id: str,
        principal: AuthenticatedPrincipal,
        contributor_user_id: str,
        limit: int,
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> dict[str, Any]:
        """Recall one contributor inside the caller's authorized partitions."""

        if not _SAFE_ID.fullmatch(contributor_user_id):
            raise GeneratedAssetValidationError(
                "generated_contributor_user_id_invalid"
            )
        page_limit = max(
            1,
            min(int(limit), _GENERATED_SEARCH_CANDIDATE_BUDGET),
        )
        target = self._search_sqlite_target(route_scope, generation_id)
        try:
            path = self.coordinator.resolve_committed_target(target)
        except FileNotFoundError:
            return {
                "canonical_resource_ids": [],
                "candidate_total_hint": 0,
                "truncated": False,
            }
        if required_governed_scope_refs is None:
            partitions = [f"owner:{principal.user_id}"]
            if self.scope_directory is not None:
                authorized = (
                    self.scope_directory.collect_authorized_governed_scopes(
                        principal,
                        "read",
                    )
                )
                partitions.extend(
                    _generated_authorized_scope_partitions(
                        authorized.get("items", []),
                    )
                )
            else:
                partitions.extend(
                    [
                        f"access:user:{principal.user_id}",
                        f"access:team:{principal.team_id}",
                    ]
                )
        else:
            requested_scope_refs = {
                str(scope_ref).strip()
                for scope_ref in required_governed_scope_refs
                if str(scope_ref).strip()
            }
            if self.scope_directory is not None:
                authorized = (
                    self.scope_directory.collect_authorized_governed_scopes(
                        principal,
                        "read",
                    )
                )
                partitions = _generated_authorized_scope_partitions(
                    authorized.get("items", []),
                    requested_scope_refs=requested_scope_refs,
                )
            else:
                partitions = [
                    f"access-scope:{scope_ref}:{principal_ref}"
                    for scope_ref in sorted(requested_scope_refs)
                    for principal_ref in (
                        f"user:{principal.user_id}",
                        f"team:{principal.team_id}",
                    )
                ]
        partitions = list(dict.fromkeys(partitions))
        if not partitions:
            return {
                "canonical_resource_ids": [],
                "candidate_total_hint": 0,
                "truncated": False,
            }
        uri = path.as_uri() + "?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("PRAGMA query_only = ON")
            meta = {
                str(row["key"]): str(row["value"])
                for row in connection.execute(
                    "SELECT key, value FROM search_meta"
                )
            }
            if (
                meta.get("index_schema_version")
                != GENERATED_SEARCH_INDEX_SCHEMA
                or meta.get("route_scope") != route_scope
                or meta.get("generation_id") != generation_id
                or int(meta.get("candidate_budget", "0") or 0)
                != _GENERATED_SEARCH_CANDIDATE_BUDGET
            ):
                raise GeneratedAssetConflictError(
                    "generated_search_index_metadata_invalid"
                )
            partition_marks = ",".join("?" for _ in partitions)
            stats = connection.execute(
                "SELECT COUNT(DISTINCT contributor.resource_id) "
                "AS total_count "
                "FROM contributors contributor "
                "JOIN resource_partitions partition "
                "ON partition.resource_id=contributor.resource_id "
                f"WHERE partition.partition_key IN ({partition_marks}) "
                "AND contributor.contributor_user_id=?",
                [*partitions, contributor_user_id],
            ).fetchone()
            rows = connection.execute(
                "SELECT contributor.resource_id, "
                "MAX(contributor.updated_at) AS newest_at "
                "FROM contributors contributor "
                "JOIN resource_partitions partition "
                "ON partition.resource_id=contributor.resource_id "
                f"WHERE partition.partition_key IN ({partition_marks}) "
                "AND contributor.contributor_user_id=? "
                "GROUP BY contributor.resource_id "
                "ORDER BY newest_at DESC, contributor.resource_id DESC "
                "LIMIT ?",
                [*partitions, contributor_user_id, page_limit + 1],
            ).fetchall()
            ids = [
                str(row["resource_id"])
                for row in rows[:page_limit]
            ]
            if any(not _SAFE_ID.fullmatch(item) for item in ids):
                raise GeneratedAssetConflictError(
                    "generated_search_index_resource_id_invalid"
                )
            return {
                "canonical_resource_ids": ids,
                "candidate_total_hint": int(
                    stats["total_count"] or 0
                ),
                "truncated": int(stats["total_count"] or 0) > page_limit
                or len(rows) > page_limit,
            }
        except (sqlite3.DatabaseError, KeyError, TypeError, ValueError) as exc:
            raise GeneratedAssetConflictError(
                "generated_search_index_invalid"
            ) from exc
        finally:
            connection.close()

    @staticmethod
    def _generated_scope_matches(
        requested_scope: str,
        selector: Mapping[str, Any],
        *,
        required_governed_scope_refs: Sequence[str] | None = None,
    ) -> bool:
        normalized = str(requested_scope or "all").casefold()
        scope_ref = str(selector.get("scope_ref", ""))
        shared = bool(scope_ref)
        if (
            required_governed_scope_refs is not None
            and scope_ref not in set(required_governed_scope_refs)
        ):
            return False
        if normalized in {"project", "workspace", "team"}:
            return shared
        if normalized in {"personal", "private"}:
            return not shared
        return True

    def _generated_resource_projection(
        self,
        principal: AuthenticatedPrincipal,
        entry: Mapping[str, Any],
        document: Mapping[str, Any],
        selector: Mapping[str, Any],
    ) -> dict[str, Any]:
        canonical_id = str(entry.get("canonical_resource_id", ""))
        route_scope = str(entry.get("route_scope", ""))
        content_hash = str(selector["content_hash"])
        exact_revision = int(selector["exact_revision"])
        shared = bool(selector.get("scope_ref"))
        summary = str(
            document.get("summary")
            or entry.get("summary")
            or entry.get("description")
            or ""
        )
        title = str(
            document.get("subject")
            or entry.get("title")
            or "Generated context"
        )
        caller = f"user:{principal.user_id}"
        return {
            "resource_id": canonical_id,
            "resource_type": str(
                document.get("resource_type")
                or entry.get("resource_type")
                or "generated_context"
            ),
            "title": title,
            "description": summary,
            "owner_user_id": str(entry.get("owner_user_id", "")),
            "space": "workspace" if shared else "personal",
            "workspace_id": "",
            "visibility": "workspace" if shared else "private",
            "source": {
                "source_type": "canonical_generated_asset",
                "locator": "",
                "path_display": "",
                "repo_fingerprint": "",
                "relative_path": "",
                "owner_endpoint_id": "",
                "last_known_hash": content_hash,
                "metadata": {
                    "manifest_kind": "generated_route_asset",
                    "identity_kind": "canonical_generated_asset",
                    "canonical_resource_id": canonical_id,
                    "exact_canonical_revision": exact_revision,
                    "exact_canonical_content_hash": content_hash,
                    "requested_head": str(
                        selector.get("requested_head", "")
                    ),
                    "route_scope": route_scope,
                    "design_domain": str(
                        document.get("design_domain", "")
                    ),
                    "object_kind": str(
                        document.get("object_kind", "")
                    ),
                    "object_level": str(
                        document.get("object_level", "")
                    ),
                    "standalone_value": str(
                        document.get("standalone_value", "")
                    ),
                    "parent_object_key": str(
                        document.get("parent_object_key", "")
                    ),
                    "design_object_key": str(
                        document.get("design_object_key", "")
                    ),
                    "canonical_name": str(
                        document.get("canonical_name", title)
                    ),
                    "object_aliases": [
                        str(item)
                        for item in document.get("object_aliases", [])
                    ],
                    "module_terms": [
                        str(item)
                        for item in document.get("module_terms", [])
                    ],
                    "artifact_members": [
                        _json_clone(item)
                        for item in document.get("artifact_members", [])
                        if isinstance(item, Mapping)
                    ],
                    "artifact_member_count": int(
                        document.get("artifact_member_count", 0) or 0
                    ),
                    "artifact_members_truncated": bool(
                        document.get("artifact_members_truncated", False)
                    ),
                    "evolution_excerpt": str(
                        document.get("evolution_excerpt", "")
                    ),
                    "governed_scope_ref": str(
                        selector.get("scope_ref", "")
                    ),
                    "grant_id": str(selector.get("grant_id", "")),
                    "lifecycle_epoch": int(
                        entry.get("lifecycle_epoch", 0) or 0
                    ),
                    "does_not_expose_locator": True,
                },
            },
            "content_strategy": {
                "mode": "snapshot_authorized",
                "snapshot_policy": "exact_canonical_revision",
                "max_bytes": 262144,
                "allowed_load_modes": [
                    "summary",
                    "search",
                    "line_range",
                    "full_text",
                ],
            },
            "access": {
                "discover": [caller],
                "read": [caller],
                "publish_state": "shared" if shared else "private",
                "permission_hint": (
                    "canonical_generated_exact_revision_required"
                ),
            },
            "content_index": {
                "summary": summary,
                "tags": [str(item) for item in document.get("tags", [])],
                "intents": [
                    str(item) for item in document.get("intents", [])
                ],
                "examples": [],
            },
            "quality": {
                "confidence": 1.0,
                "review_state": "canonical",
            },
            "status": "shared" if shared else "private",
            "created_at": str(entry.get("created_at", now_iso())),
            "updated_at": str(entry.get("updated_at", now_iso())),
        }

    def _authorize_change(
        self,
        principal: AuthenticatedPrincipal,
        manifest: Mapping[str, Any],
    ) -> None:
        partition = dict(manifest.get("acl_partition", {}))
        if partition.get("kind") == "owner_private":
            if partition.get("owner_user_id") == principal.user_id:
                return
            for grant in dict(dict(manifest.get("heads", {})).get("latest_shared", {})).values():
                if _principal_matches_access(
                    principal,
                    grant.get("access_principals", []),
                ):
                    return
                if self.scope_directory is not None and grant.get("scope_ref"):
                    try:
                        self.scope_directory.authorize_governed_scope(
                            principal,
                            str(grant["scope_ref"]),
                            "discover",
                            int(grant.get("acl_version", 0) or 0),
                            int(
                                grant.get("scope_lifecycle_epoch", 0)
                                or 0
                            ),
                        )
                        return
                    except (GovernanceAuthorizationError, GovernanceConflictError):
                        pass
            raise GeneratedAssetAuthorizationError("generated_change_feed_audience_required")
        self._authorize_manifest(
            principal,
            manifest,
            "discover",
            scope_ref=str(partition.get("scope_ref", "")),
            allow_tombstone=True,
        )

    @staticmethod
    def owner_sync_receipt_projection(value: Any) -> dict[str, Any]:
        if not isinstance(value, Mapping):
            return {}
        return {
            key: _json_clone(item)
            for key, item in value.items()
            if key in _OWNER_SYNC_RECEIPT_FIELDS
        }

    @classmethod
    def _owner_sync_catalog_projection(
        cls,
        value: Mapping[str, Any],
    ) -> dict[str, Any]:
        result = {
            "canonical_resource_id": str(
                value.get("canonical_resource_id", "")
            ),
            "lifecycle_status": str(
                value.get("lifecycle_status", "active")
            ),
            "binding_receipts": [
                _json_clone(item)
                for item in value.get("binding_receipts", [])
                if isinstance(item, Mapping)
            ],
        }
        receipt = cls.owner_sync_receipt_projection(
            value.get("terminal_receipt")
        )
        if receipt:
            result["terminal_receipt"] = receipt
        return result

    @classmethod
    def _owner_sync_change_projection(
        cls,
        value: Mapping[str, Any],
    ) -> dict[str, Any]:
        result = {
            key: _json_clone(value[key])
            for key in (
                "cursor",
                "change_type",
                "route_scope",
                "canonical_resource_id",
                "changed_at",
            )
            if key in value
        }
        receipt = cls.owner_sync_receipt_projection(
            value.get("terminal_receipt")
        )
        if receipt:
            result["terminal_receipt"] = receipt
        return result

    def _project_change_for_principal(
        self,
        principal: AuthenticatedPrincipal,
        change: Mapping[str, Any],
    ) -> dict[str, Any]:
        projected = _json_clone(change)
        manifest = dict(projected.get("manifest", {}))
        partition = dict(manifest.get("acl_partition", {}))
        is_owner = (
            (
                partition.get("kind") == "owner_private"
                and partition.get("owner_user_id") == principal.user_id
            )
            or (
                manifest.get("route_scope") == "user_distillation"
                and partition.get("kind") == "project"
                and manifest.get("owner_user_id") == principal.user_id
            )
            or (
                bool(manifest.get("origin_endpoint_id"))
                and manifest.get("origin_endpoint_id") == principal.endpoint_id
            )
        )
        if is_owner:
            if manifest.get("route_scope") == "user_distillation":
                receipt = self.owner_sync_receipt_projection(
                    projected.get("terminal_receipt")
                )
                if receipt:
                    projected["terminal_receipt"] = receipt
                else:
                    projected.pop("terminal_receipt", None)
            elif manifest.get("origin_endpoint_id") != principal.endpoint_id:
                # Design receipts bind an endpoint-local immutable revision.
                # The origin endpoint needs the complete closed receipt; a
                # second endpoint may discover the canonical Note but must not
                # replay another machine's local binding receipt.
                projected.pop("terminal_receipt", None)
            return projected
        manifest.pop("binding_receipts", None)
        authorized_shared: dict[str, Any] = {}
        for grant_id, grant in dict(dict(manifest.get("heads", {})).get("latest_shared", {})).items():
            allowed = (
                _principal_matches_access(
                    principal,
                    grant.get("access_principals", []),
                )
                or partition.get("kind") == "project"
                and _principal_matches_access(
                    principal,
                    partition.get("access_principals", []),
                )
            )
            if not allowed and self.scope_directory is not None and grant.get("scope_ref"):
                try:
                    self.scope_directory.authorize_governed_scope(
                        principal,
                        str(grant["scope_ref"]),
                        "discover",
                        int(grant.get("acl_version", 0) or 0),
                        int(
                            grant.get("scope_lifecycle_epoch", 0) or 0
                        ),
                    )
                    allowed = True
                except (GovernanceAuthorizationError, GovernanceConflictError):
                    pass
            if allowed:
                authorized_shared[grant_id] = grant
        if "heads" in manifest:
            manifest["heads"] = {
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": authorized_shared,
            }
        projected["manifest"] = manifest
        if "heads" in projected:
            projected["heads"] = {
                "latest_owner": None,
                "latest_owner_confirmed": None,
                "latest_shared": authorized_shared,
            }
        projected.pop("terminal_receipt", None)
        return projected

    def _catalog(self, route_scope: str) -> dict[str, Any]:
        return self._read_active_json(
            self._catalog_target(route_scope),
            {
                "route_scope": route_scope,
                "catalog_revision": 0,
                "high_watermark": 0,
                "entries": [],
            },
        )

    def _feed_state(self, route_scope: str) -> dict[str, Any]:
        return self._read_active_json(
            self._feed_state_target(route_scope),
            {
                "route_scope": route_scope,
                "retention_floor": 1,
                "high_watermark": 0,
            },
        )

    def _mutable_json_object(self, target: str, value: Any) -> CommitObject:
        expected_hash = ""
        try:
            expected_hash = sha256_bytes(self.coordinator.read_committed_bytes(target))
        except FileNotFoundError:
            pass
        return CommitObject.from_json(
            target,
            value,
            role="control",
            expected_content_hash=expected_hash,
        )

    @staticmethod
    def _mutable_json_object_at_hash(
        target: str,
        value: Any,
        expected_content_hash: str,
    ) -> CommitObject:
        return CommitObject.from_json(
            target,
            value,
            role="control",
            expected_content_hash=expected_content_hash,
        )

    def _read_active_json_with_hash(
        self,
        target: str,
        default: Any,
    ) -> tuple[Any, str]:
        try:
            raw = self.coordinator.read_committed_bytes(target)
        except FileNotFoundError:
            return _json_clone(default), ""
        return json.loads(raw.decode("utf-8")), sha256_bytes(raw)

    def _read_active_json(self, target: str, default: Any) -> Any:
        value, _content_hash = self._read_active_json_with_hash(
            target,
            default,
        )
        return value

    def _write_snapshot(self, snapshot_id: str, value: Mapping[str, Any]) -> None:
        self._validate_id(snapshot_id, "catalog_snapshot_id")
        path = self.catalog_snapshot_root / f"{snapshot_id}.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        cutoff = time.time() - _GENERATED_CATALOG_SNAPSHOT_TTL_SECONDS
        for stale in path.parent.glob("catalog_*.json"):
            try:
                if stale.stat().st_mtime < cutoff:
                    stale.unlink()
            except FileNotFoundError:
                continue
        content = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
        tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        tmp.write_bytes(content)
        atomic_replace(tmp, path)

    def _read_snapshot(self, snapshot_id: str) -> dict[str, Any] | None:
        self._validate_id(snapshot_id, "catalog_snapshot_id")
        path = self.catalog_snapshot_root / f"{snapshot_id}.json"
        if not path.is_file():
            return None
        value = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(value, dict):
            return None
        created_at_epoch = value.get("created_at_epoch")
        if (
            isinstance(created_at_epoch, bool)
            or not isinstance(created_at_epoch, (int, float))
            or float(created_at_epoch)
            <= time.time() - _GENERATED_CATALOG_SNAPSHOT_TTL_SECONDS
        ):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            return None
        return value

    def _receipt_partition_manifest(
        self,
        proposal: Mapping[str, Any],
        principal: AuthenticatedPrincipal,
    ) -> dict[str, Any]:
        return {
            "manifest_kind": "generated_route_asset",
            "identity_kind": "canonical_generated_asset",
            "route_scope": proposal.get("route_scope", ""),
            "resource_type": proposal.get("resource_type", "proposal_receipt"),
            "canonical_resource_id": str(proposal.get("canonical_resource_id", "")),
            "governed_scope_ref": proposal.get("governed_scope_ref", ""),
            "acl_partition": self._proposal_partition(proposal, principal),
            "lifecycle_status": "active",
        }

    def _principal_partition(self, principal: AuthenticatedPrincipal) -> str:
        return sha256_text(f"{principal.team_id}:{principal.user_id}:{principal.endpoint_id}")

    def _require_principal(self, principal: AuthenticatedPrincipal) -> None:
        if not principal.user_id or not principal.endpoint_id or not principal.team_id:
            raise GeneratedAssetAuthorizationError("authenticated_principal_required")

    def _validate_id(self, value: str, field_name: str) -> None:
        if not _SAFE_ID.fullmatch(value or ""):
            raise GeneratedAssetValidationError(f"{field_name}_invalid")

    @staticmethod
    def _validate_public_project_id(value: str) -> None:
        try:
            validate_public_project_work_project_id(value)
        except PublicProjectWorkContractError as exc:
            raise GeneratedAssetValidationError("project_id_invalid") from exc

    @staticmethod
    def _manifest_target(canonical_resource_id: str) -> str:
        return f"resources/generated/{canonical_resource_id}/manifest.json"

    @staticmethod
    def _heads_target(canonical_resource_id: str) -> str:
        return f"resources/generated/{canonical_resource_id}/heads.json"

    @staticmethod
    def _revision_metadata_target(canonical_resource_id: str, revision: int) -> str:
        return f"resources/generated/{canonical_resource_id}/revisions/{revision}.json"

    @staticmethod
    def _revision_access_target(canonical_resource_id: str, revision: int) -> str:
        return f"resources/generated/{canonical_resource_id}/revision-access/{revision}.json"

    @staticmethod
    def _revision_body_target(canonical_resource_id: str, revision: int, content_hash: str) -> str:
        digest = _digest_token(content_hash)
        return f"resources/generated/{canonical_resource_id}/revisions/{revision}-{digest}.md"

    @staticmethod
    def _timeline_target(canonical_resource_id: str, revision: int) -> str:
        return f"timeline/resource_revisions/{canonical_resource_id}/{revision}.json"

    @staticmethod
    def _catalog_target(route_scope: str) -> str:
        return f"catalog/generated/{route_scope}.json"

    @staticmethod
    def _search_pointer_target(route_scope: str) -> str:
        return f"indexes/generated-route-search/{route_scope}/current.json"

    @staticmethod
    def _search_document_target(
        route_scope: str,
        generation_id: str,
        canonical_resource_id: str,
    ) -> str:
        return (
            "indexes/generated-route-search/"
            f"{route_scope}/generations/{generation_id}/docs/"
            f"{canonical_resource_id}.json"
        )

    @staticmethod
    def _search_generation_target(
        route_scope: str,
        generation_id: str,
    ) -> str:
        return (
            "indexes/generated-route-search/"
            f"{route_scope}/generations/{generation_id}/generation.json"
        )

    @staticmethod
    def _search_sqlite_target(
        route_scope: str,
        generation_id: str,
    ) -> str:
        return (
            "indexes/generated-route-search/"
            f"{route_scope}/generations/{generation_id}/postings.sqlite3"
        )

    @staticmethod
    def _feed_state_target(route_scope: str) -> str:
        return f"timeline/generated-change-feed/{route_scope}/state.json"

    @staticmethod
    def _feed_change_target(route_scope: str, cursor: int) -> str:
        return f"timeline/generated-change-feed/{route_scope}/changes/{cursor}.json"

    @staticmethod
    def _receipt_target(route_scope: str, proposal_id: str) -> str:
        shard = _digest_token(sha256_text(proposal_id))[:2]
        return f"proposals/{route_scope}/receipts/{shard}/{proposal_id}.json"

    @staticmethod
    def _review_target(route_scope: str, proposal_id: str) -> str:
        return f"proposals/{route_scope}/review/{proposal_id}.json"

    @staticmethod
    def _review_receipt_target(route_scope: str, command_id: str) -> str:
        return f"proposals/{route_scope}/review-receipts/{command_id}.json"

    @staticmethod
    def _command_receipt_target(route_scope: str, command_id: str) -> str:
        return f"commands/generated/{route_scope}/receipts/{command_id}.json"

    def _purge_revision_files(self, canonical_resource_id: str) -> None:
        self._validate_id(canonical_resource_id, "canonical_resource_id")
        roots = [
            self.team_root / "resources" / "generated" / canonical_resource_id / "revisions",
            self.team_root / "resources" / "generated" / canonical_resource_id / "revision-access",
            self.team_root / "timeline" / "resource_revisions" / canonical_resource_id,
        ]
        for root in roots:
            if not root.exists():
                continue
            for path in sorted(root.rglob("*"), reverse=True):
                if path.is_file():
                    path.unlink()
            for path in sorted(root.rglob("*"), reverse=True):
                if path.is_dir():
                    try:
                        path.rmdir()
                    except OSError:
                        pass
            try:
                root.rmdir()
            except OSError:
                pass


def _validate_user_share_scope_contract(
    canonical_manifest: Mapping[str, Any],
    revision_metadata: Mapping[str, Any],
    *,
    scope_ref: str,
    expected_acl_version: int,
    expected_scope_lifecycle_epoch: int,
) -> None:
    """Keep private/project evidence from being shared outside its revision scope.

    The generated repository is route-neutral for storage, but publication is
    the last authority boundary.  A User card therefore has to prove that the
    exact immutable revision was admitted for the requested scope.  Expanding
    from the primary current-work scope additionally requires a safety-
    generalization digest on that same attestation.
    """

    if str(canonical_manifest.get("route_scope", "")) != "user_distillation":
        return
    snapshot = revision_metadata.get("revision_manifest_snapshot", {})
    if not isinstance(snapshot, Mapping):
        raise GeneratedAssetConflictError("user_share_revision_manifest_missing")
    attestations = snapshot.get("scope_application_attestations", [])
    if not isinstance(attestations, list):
        raise GeneratedAssetConflictError("user_share_scope_attestations_missing")
    matching = [
        item
        for item in attestations
        if isinstance(item, Mapping) and str(item.get("scope_ref", "")) == scope_ref
    ]
    if len(matching) != 1:
        raise GeneratedAssetAuthorizationError(
            "user_share_target_scope_not_attested_by_revision"
        )
    attestation = matching[0]
    if (
        int(attestation.get("expected_acl_version", 0) or 0)
        != int(expected_acl_version)
        or int(attestation.get("observed_scope_lifecycle_epoch", 0) or 0)
        != int(expected_scope_lifecycle_epoch)
    ):
        raise GeneratedAssetConflictError("user_share_scope_attestation_stale")
    is_primary_current = (
        str(attestation.get("scope_role", "")) == "primary"
        and str(attestation.get("transfer_basis", ""))
        == "current_work_application"
    )
    safety_hash = str(attestation.get("safety_generalization_hash", ""))
    if not is_primary_current and not safety_hash.startswith("sha256:"):
        raise GeneratedAssetAuthorizationError(
            "user_share_safety_generalization_required"
        )


class GeneratedProposalEngine:
    """Route-neutral central Proposal ingress, leasing, and strategy dispatch."""

    def __init__(
        self,
        repository: CentralGeneratedAssetRepository,
        strategies: Mapping[str, GeneratedRouteStrategy] | None = None,
    ) -> None:
        self.repository = repository
        self.paths = repository.paths
        self.store = repository.store
        self.team_root = repository.team_root
        self.strategies: dict[str, GeneratedRouteStrategy] = dict(strategies or {})

    def register_strategy(self, strategy: GeneratedRouteStrategy) -> None:
        route_scope = str(getattr(strategy, "route_scope", ""))
        if not _SAFE_ID.fullmatch(route_scope):
            raise GeneratedAssetValidationError("generated_strategy_route_scope_invalid")
        if route_scope in self.strategies:
            raise GeneratedAssetConflictError("generated_strategy_already_registered")
        self.strategies[route_scope] = strategy

    def submit(
        self,
        principal: AuthenticatedPrincipal,
        proposal: Mapping[str, Any],
    ) -> dict[str, Any]:
        value = _json_clone(dict(proposal))
        self.repository._validate_proposal(principal, value)
        route_scope = str(value["route_scope"])
        if route_scope not in self.strategies:
            raise GeneratedAssetValidationError("generated_route_strategy_not_registered")
        # Route-specific privacy, identity, scope and payload-shape checks are
        # ingress requirements.  Invalid proposals must never enter pending.
        self.strategies[route_scope].validate_proposal(value, principal)
        partition = self.repository._proposal_partition(value, principal)
        if partition.get("kind") == "project" and self.repository.scope_directory is not None:
            self.repository.scope_directory.authorize_governed_scope(
                principal,
                str(partition["scope_ref"]),
                "propose",
                int(partition.get("acl_version", 0) or 0),
                int(partition.get("lifecycle_epoch", 0) or 0),
            )
        proposal_id = str(value["proposal_id"])
        payload_hash = str(value["proposal_payload_hash"])
        terminal = self.repository.coordinator.read_terminal_receipt(proposal_id)
        if terminal:
            if terminal["proposal_payload_hash"] != payload_hash:
                raise GeneratedAssetConflictError("generated_proposal_id_conflict")
            return {
                "status": "terminal",
                "terminal_receipt": terminal["receipt_payload"],
            }
        path = self._pending_path(route_scope, proposal_id, payload_hash)
        existing_paths = list(path.parent.glob(f"{proposal_id}-*.json"))
        for existing in existing_paths:
            if existing != path:
                raise GeneratedAssetConflictError("generated_proposal_id_conflict")
        if path.exists():
            if json.loads(path.read_text(encoding="utf-8")) != value:
                raise GeneratedAssetConflictError("immutable_generated_proposal_conflict")
        else:
            _atomic_write_json(path, value)
        status = self._read_status(route_scope, proposal_id) or {
            "proposal_id": proposal_id,
            "proposal_payload_hash": payload_hash,
            "route_scope": route_scope,
            "phase": "queued",
            "attempts": 0,
            "worker_id": "",
            "lease_token": "",
            "lease_expires_at_epoch": 0,
            "retry_after_epoch": 0,
            "last_error": "",
            "recent_errors": [],
            "created_at": now_iso(),
            "first_attempt_at": "",
            "last_attempt_at": "",
            "attempt_started_at_epoch": 0.0,
            "last_attempt_duration_ms": 0,
            "completed_at": "",
            "failed_at": "",
            "updated_at": now_iso(),
        }
        _atomic_write_json(self._status_path(route_scope, proposal_id), status)
        return {
            "status": "proposal_submitted",
            "proposal_id": proposal_id,
            "proposal_payload_hash": payload_hash,
        }

    def get_status(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str,
        proposal_id: str,
        proposal_payload_hash: str = "",
    ) -> dict[str, Any] | None:
        terminal = self.repository.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=proposal_payload_hash,
        )
        if terminal:
            receipt = dict(terminal["receipt_payload"])
            self._authorize_proposal_result(principal, receipt)
            return {"phase": "terminal", "terminal_receipt": receipt}
        proposal = self._read_pending(route_scope, proposal_id)
        if proposal is None:
            return None
        self._authorize_proposal_result(principal, proposal)
        return self._read_status(route_scope, proposal_id)

    def get_receipt(
        self,
        principal: AuthenticatedPrincipal,
        *,
        proposal_id: str,
        proposal_payload_hash: str = "",
    ) -> dict[str, Any] | None:
        terminal = self.repository.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=proposal_payload_hash,
        )
        if terminal is None:
            return None
        receipt = dict(terminal["receipt_payload"])
        self._authorize_proposal_result(principal, receipt)
        return receipt

    def resolve_review(
        self,
        principal: AuthenticatedPrincipal,
        command: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Execute the selected review action, then finalize the open review."""

        value = _json_clone(dict(command))
        route_scope = str(value.get("route_scope", ""))
        proposal_id = str(value.get("proposal_id", ""))
        command_id = str(value.get("review_command_id", ""))
        action = str(value.get("action", ""))
        for item, name in (
            (route_scope, "route_scope"),
            (proposal_id, "proposal_id"),
            (command_id, "review_command_id"),
        ):
            self.repository._validate_id(item, name)
        if action not in {"bind_existing", "create_new_sense", "submit_revised", "discard"}:
            raise GeneratedAssetValidationError("generated_review_action_invalid")
        command_hash = _payload_hash(value, exclude={"command_payload_hash"})
        if value.get("command_payload_hash") and value.get("command_payload_hash") != command_hash:
            raise GeneratedAssetConflictError("generated_review_command_hash_mismatch")
        existing = self.repository.get_review_resolution(
            principal,
            route_scope=route_scope,
            review_command_id=command_id,
        )
        if existing:
            if existing.get("command_payload_hash") != command_hash:
                raise GeneratedAssetConflictError("generated_review_command_id_conflict")
            self._finalize_reviewed_proposal(
                principal,
                route_scope=route_scope,
                proposal_id=proposal_id,
                proposal_payload_hash=str(value.get("proposal_payload_hash", "")),
            )
            return existing
        terminal = self.repository.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=str(value.get("proposal_payload_hash", "")),
        )
        if not terminal or terminal["receipt_payload"].get("outcome") != "review_required":
            raise FileNotFoundError("generated_review_not_found")
        original_receipt = dict(terminal["receipt_payload"])
        if int(value.get("expected_receipt_cursor", 0) or 0) != int(
            original_receipt.get("receipt_cursor", 0) or 0
        ):
            raise GeneratedAssetConflictError("generated_review_receipt_cursor_conflict")
        review = self.repository._read_active_json(
            self.repository._review_target(route_scope, proposal_id),
            None,
        )
        if (
            not review
            or review.get("status") != "open"
            or review.get("owner_user_id") != principal.user_id
        ):
            raise GeneratedAssetAuthorizationError("generated_review_owner_required")
        original_proposal = dict(review.get("proposal", {}))
        if original_proposal.get("route_scope") != route_scope:
            raise GeneratedAssetConflictError("generated_review_route_mismatch")
        strategy = self.strategies.get(route_scope)
        if strategy is None:
            raise GeneratedAssetValidationError("generated_route_strategy_not_registered")

        effect_receipt: dict[str, Any] | None = None
        if action == "bind_existing":
            effect_receipt = self._resolve_review_bind_existing(
                principal,
                value,
                review,
                original_proposal,
                strategy,
            )
        elif action == "create_new_sense":
            effect_receipt = self._resolve_review_create_new_sense(
                principal,
                value,
                review,
                original_proposal,
                strategy,
            )
        elif action == "submit_revised":
            effect_receipt = self._resolve_review_submit_revised(
                principal,
                value,
                original_proposal,
                strategy,
            )
        resolved = self.repository.resolve_review(
            principal,
            value,
            effect_receipt=effect_receipt,
        )
        strategy.finalize_commit(original_proposal, original_receipt, principal)
        return resolved

    def _finalize_reviewed_proposal(
        self,
        principal: AuthenticatedPrincipal,
        *,
        route_scope: str,
        proposal_id: str,
        proposal_payload_hash: str,
    ) -> None:
        strategy = self.strategies.get(route_scope)
        if strategy is None:
            raise GeneratedAssetValidationError(
                "generated_route_strategy_not_registered"
            )
        terminal = self.repository.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=proposal_payload_hash,
        )
        if terminal is None:
            raise FileNotFoundError("generated_review_not_found")
        receipt = dict(terminal["receipt_payload"])
        strategy.finalize_commit(receipt, receipt, principal)

    def _resolve_review_bind_existing(
        self,
        principal: AuthenticatedPrincipal,
        command: dict[str, Any],
        review: dict[str, Any],
        original: dict[str, Any],
        strategy: GeneratedRouteStrategy,
    ) -> dict[str, Any]:
        target_id = str(command.get("target_canonical_resource_id", ""))
        self.repository._validate_id(target_id, "target_canonical_resource_id")
        target_revision = int(command.get("target_canonical_revision", 0) or 0)
        target_hash = str(command.get("target_canonical_content_hash", ""))
        if target_revision < 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", target_hash):
            raise GeneratedAssetValidationError("generated_review_exact_target_required")
        manifest = self.repository.get_manifest(target_id)
        if not manifest or manifest.get("lifecycle_status", "active") != "active":
            raise FileNotFoundError("canonical_generated_asset_not_found")
        proposed = generated_route_decision_from_mapping(
            dict(review.get("proposed_decision", {}))
        )
        head_name = str(
            command.get("target_head_name")
            or proposed.head_name
            or "latest_owner"
        )
        grant_id = str(
            command.get("target_grant_id")
            or proposed.grant_id
            or ""
        )
        ref = self.repository._write_head_ref(
            self.repository.get_heads(target_id),
            head_name,
            grant_id,
        )
        if (
            not ref
            or int(ref.get("canonical_revision", 0) or 0) != target_revision
            or str(ref.get("canonical_content_hash", "")) != target_hash
        ):
            raise GeneratedAssetConflictError("generated_review_target_head_changed")
        proposal = self._synthetic_review_proposal(
            original,
            command,
            canonical_resource_id=target_id,
            base_revision=target_revision,
            base_hash=target_hash,
        )
        self.repository._validate_existing_identity(proposal, manifest)
        strategy.validate_proposal(proposal, principal)
        decision = GeneratedRouteDecision(
            route_decision_code="owner_review_bind_existing",
            engine_action="bind_existing",
            canonical_resource_id=target_id,
            manifest=dict(proposed.manifest),
            search_projection=dict(proposed.search_projection),
            head_name=head_name,
            grant_id=grant_id,
            reason="owner_resolved_semantic_identity",
            actual_candidate_id=target_id,
            observed_target_revision=target_revision,
            observed_target_content_hash=target_hash,
        )
        return self.repository.commit_revision(principal, proposal, decision)

    def _resolve_review_create_new_sense(
        self,
        principal: AuthenticatedPrincipal,
        command: dict[str, Any],
        review: dict[str, Any],
        original: dict[str, Any],
        strategy: GeneratedRouteStrategy,
    ) -> dict[str, Any]:
        proposal = self._synthetic_review_proposal(
            original,
            command,
            canonical_resource_id="",
            base_revision=0,
            base_hash="",
        )
        strategy.validate_proposal(proposal, principal)
        decision = generated_route_decision_from_mapping(
            dict(review.get("proposed_decision", {}))
        )
        decision.route_decision_code = "owner_review_new_sense"
        decision.engine_action = "create_revision"
        decision.canonical_resource_id = ""
        decision.stale_base_action = "conflict"
        decision.actual_candidate_id = ""
        decision.reason = "owner_created_distinct_semantic_identity"
        return self.repository.commit_revision(principal, proposal, decision)

    def _resolve_review_submit_revised(
        self,
        principal: AuthenticatedPrincipal,
        command: dict[str, Any],
        original: dict[str, Any],
        strategy: GeneratedRouteStrategy,
    ) -> dict[str, Any]:
        revised_raw = command.get("revised_proposal")
        if not isinstance(revised_raw, Mapping):
            raise GeneratedAssetValidationError("generated_review_revised_proposal_required")
        revised = _json_clone(dict(revised_raw))
        if (
            revised.get("proposal_id") == original.get("proposal_id")
            or revised.get("route_scope") != original.get("route_scope")
            or revised.get("owner_user_id") != principal.user_id
            or revised.get("origin_endpoint_id") != principal.endpoint_id
        ):
            raise GeneratedAssetConflictError("generated_review_revised_proposal_identity_invalid")
        expected_id = str(command.get("revised_proposal_id", ""))
        if expected_id and revised.get("proposal_id") != expected_id:
            raise GeneratedAssetConflictError("generated_review_revised_proposal_id_mismatch")
        self.repository._validate_proposal(principal, revised)
        strategy.validate_proposal(revised, principal)
        submitted = self.submit(principal, revised)
        if submitted.get("status") == "terminal":
            return dict(submitted["terminal_receipt"])
        return self.process(
            principal,
            str(revised["proposal_id"]),
            route_scope=str(revised["route_scope"]),
            lease_token="",
        )

    @staticmethod
    def _synthetic_review_proposal(
        original: Mapping[str, Any],
        command: Mapping[str, Any],
        *,
        canonical_resource_id: str,
        base_revision: int,
        base_hash: str,
    ) -> dict[str, Any]:
        proposal = _json_clone(dict(original))
        command_id = str(command["review_command_id"])
        proposal["proposal_id"] = (
            "review_effect_"
            + _digest_token(sha256_text(f"generated-review-effect.v1:{command_id}"))[:32]
        )
        proposal["canonical_resource_id"] = canonical_resource_id
        proposal["base_canonical_revision"] = int(base_revision)
        proposal["base_canonical_content_hash"] = str(base_hash)
        proposal["governance_run_id"] = f"review-resolution:{command_id}"
        proposal["submitted_at"] = str(original.get("submitted_at", now_iso()))
        proposal["proposal_payload_hash"] = _payload_hash(
            proposal,
            exclude={"proposal_payload_hash", "submitted_at"},
        )
        return proposal

    @staticmethod
    def _authorize_proposal_result(
        principal: AuthenticatedPrincipal,
        value: Mapping[str, Any],
    ) -> None:
        if value.get("owner_user_id") != principal.user_id:
            raise GeneratedAssetAuthorizationError("generated_proposal_owner_required")
        endpoint_id = str(value.get("origin_endpoint_id", ""))
        if endpoint_id and endpoint_id != principal.endpoint_id:
            raise GeneratedAssetAuthorizationError("generated_proposal_endpoint_required")

    def release_quota_deferred(self, route_scope: str) -> int:
        """Make quota-deferred proposals runnable after limits are disabled."""

        released = 0
        status_root = self.team_root / "proposals" / route_scope / "status"
        if not status_root.is_dir():
            return 0
        with self.store.lock():
            for path in sorted(status_root.glob("*.json")):
                status = json.loads(path.read_text(encoding="utf-8"))
                if (
                    status.get("phase") != "retryable"
                    or not str(status.get("last_error", "")).startswith(
                        "quota_deferred:"
                    )
                ):
                    continue
                status.update(
                    {
                        "retry_after_epoch": 0,
                        "last_error": "",
                        "updated_at": now_iso(),
                    }
                )
                _atomic_write_json(path, status)
                released += 1
        return released

    def claim(
        self,
        route_scope: str,
        worker_id: str,
        *,
        limit: int = 16,
        lease_seconds: int = 300,
        now_epoch: int | None = None,
    ) -> list[dict[str, Any]]:
        if not worker_id:
            raise GeneratedAssetValidationError("generated_worker_id_required")
        current = int(time.time()) if now_epoch is None else int(now_epoch)
        root = self._pending_root(route_scope)
        root.mkdir(parents=True, exist_ok=True)
        claimed: list[dict[str, Any]] = []
        with self.store.lock():
            for path in sorted(root.glob("*.json")):
                if len(claimed) >= max(1, min(int(limit), 100)):
                    break
                proposal = json.loads(path.read_text(encoding="utf-8"))
                proposal_id = str(proposal["proposal_id"])
                if self.repository.coordinator.read_terminal_receipt(proposal_id):
                    continue
                status = self._read_status(route_scope, proposal_id) or {}
                phase = str(status.get("phase", "queued"))
                stale = phase in {"leased", "running"} and int(status.get("lease_expires_at_epoch", 0)) <= current
                ready = (
                    phase == "queued"
                    or phase == "retryable" and int(status.get("retry_after_epoch", 0)) <= current
                    or stale
                )
                if not ready:
                    continue
                attempt_at = now_iso()
                status.update({
                    "proposal_id": proposal_id,
                    "proposal_payload_hash": proposal["proposal_payload_hash"],
                    "route_scope": route_scope,
                    "phase": "leased",
                    "attempts": int(status.get("attempts", 0) or 0) + 1,
                    "worker_id": worker_id,
                    "lease_token": uuid.uuid4().hex,
                    "lease_expires_at_epoch": current + max(1, int(lease_seconds)),
                    "retry_after_epoch": 0,
                    "first_attempt_at": str(
                        status.get("first_attempt_at") or attempt_at
                    ),
                    "last_attempt_at": attempt_at,
                    "attempt_started_at_epoch": time.time(),
                    "updated_at": attempt_at,
                })
                _atomic_write_json(self._status_path(route_scope, proposal_id), status)
                claimed.append({"proposal": proposal, "status": status})
        return claimed

    def process(
        self,
        principal: AuthenticatedPrincipal,
        proposal_id: str,
        *,
        route_scope: str,
        lease_token: str = "",
    ) -> dict[str, Any]:
        proposal = self._read_pending(route_scope, proposal_id)
        if proposal is None:
            terminal = self.repository.coordinator.read_terminal_receipt(proposal_id)
            if terminal:
                return dict(terminal["receipt_payload"])
            raise FileNotFoundError("generated_proposal_not_found")
        self.repository._validate_proposal(principal, proposal)
        status = self._read_status(route_scope, proposal_id)
        if status and status.get("lease_token") and status.get("lease_token") != lease_token:
            raise GeneratedAssetConflictError("generated_proposal_lease_conflict")
        strategy = self.strategies.get(route_scope)
        if strategy is None:
            raise GeneratedAssetValidationError("generated_route_strategy_not_registered")
        strategy.validate_proposal(proposal, principal)
        terminal = self.repository.coordinator.read_terminal_receipt(
            proposal_id,
            proposal_payload_hash=str(proposal["proposal_payload_hash"]),
        )
        if terminal is not None:
            receipt = dict(terminal["receipt_payload"])
            strategy.finalize_commit(proposal, receipt, principal)
            if status is not None:
                self.mark_completed(
                    route_scope,
                    proposal_id,
                    lease_token=lease_token,
                    receipt=receipt,
                )
            try:
                self._pending_path(
                    route_scope,
                    proposal_id,
                    str(proposal["proposal_payload_hash"]),
                ).unlink()
            except FileNotFoundError:
                pass
            return receipt
        partition_key = strategy.partition_key(proposal, principal)
        if not partition_key:
            raise GeneratedAssetValidationError("generated_strategy_partition_key_required")
        current_id = str(proposal.get("canonical_resource_id", ""))
        current = self.repository.get_manifest(current_id) if current_id else None
        candidate_ids = strategy.candidate_ids(self.repository, proposal, principal)
        candidates = [
            item
            for item in (self.repository.get_manifest(resource_id) for resource_id in candidate_ids)
            if item is not None
        ]
        decision = strategy.decide(proposal, current, candidates, principal)
        receipt = self.repository.commit_revision(principal, proposal, decision)
        strategy.finalize_commit(proposal, receipt, principal)
        if status is not None:
            self.mark_completed(
                route_scope,
                proposal_id,
                lease_token=lease_token,
                receipt=receipt,
            )
        try:
            self._pending_path(route_scope, proposal_id, str(proposal["proposal_payload_hash"])).unlink()
        except FileNotFoundError:
            pass
        return receipt

    def mark_completed(
        self,
        route_scope: str,
        proposal_id: str,
        *,
        lease_token: str,
        receipt: Mapping[str, Any],
    ) -> dict[str, Any]:
        status = self._read_status(route_scope, proposal_id)
        if not status:
            raise FileNotFoundError("generated_proposal_status_not_found")
        if status.get("lease_token") != lease_token:
            raise GeneratedAssetConflictError("generated_proposal_lease_conflict")
        completed_at = str(receipt.get("completed_at") or now_iso())
        attempt_duration_ms = proposal_attempt_duration_ms(status)
        status.update(
            {
                "phase": "completed",
                "worker_id": "",
                "lease_token": "",
                "lease_expires_at_epoch": 0,
                "retry_after_epoch": 0,
                "attempt_started_at_epoch": 0.0,
                "last_attempt_duration_ms": attempt_duration_ms,
                "last_error": "",
                "completed_at": completed_at,
                "updated_at": completed_at,
            }
        )
        _atomic_write_json(self._status_path(route_scope, proposal_id), status)
        return status

    def mark_retryable(
        self,
        route_scope: str,
        proposal_id: str,
        *,
        lease_token: str,
        error: str,
        retry_after_epoch: int,
    ) -> dict[str, Any]:
        status = self._read_status(route_scope, proposal_id)
        if not status:
            raise FileNotFoundError("generated_proposal_status_not_found")
        if status.get("lease_token") != lease_token:
            raise GeneratedAssetConflictError("generated_proposal_lease_conflict")
        recorded_at = now_iso()
        attempt_duration_ms = proposal_attempt_duration_ms(status)
        status.update({
            "phase": "retryable",
            "worker_id": "",
            "lease_token": "",
            "lease_expires_at_epoch": 0,
            "retry_after_epoch": int(retry_after_epoch),
            "attempt_started_at_epoch": 0.0,
            "last_attempt_duration_ms": attempt_duration_ms,
            "last_error": str(error)[:1000],
            "recent_errors": append_recent_error(
                status.get("recent_errors"),
                error,
                recorded_at,
                duration_ms=attempt_duration_ms,
            ),
            "updated_at": recorded_at,
        })
        _atomic_write_json(self._status_path(route_scope, proposal_id), status)
        return status

    def mark_failed(
        self,
        route_scope: str,
        proposal_id: str,
        *,
        lease_token: str,
        error: str,
    ) -> dict[str, Any]:
        status = self._read_status(route_scope, proposal_id)
        if not status:
            raise FileNotFoundError("generated_proposal_status_not_found")
        if status.get("lease_token") != lease_token:
            raise GeneratedAssetConflictError("generated_proposal_lease_conflict")
        failed_at = now_iso()
        attempt_duration_ms = proposal_attempt_duration_ms(status)
        status.update(
            {
                "phase": "failed",
                "worker_id": "",
                "lease_token": "",
                "lease_expires_at_epoch": 0,
                "retry_after_epoch": 0,
                "attempt_started_at_epoch": 0.0,
                "last_attempt_duration_ms": attempt_duration_ms,
                "last_error": str(error)[:1000],
                "recent_errors": append_recent_error(
                    status.get("recent_errors"),
                    error,
                    failed_at,
                    duration_ms=attempt_duration_ms,
                ),
                "failed_at": failed_at,
                "updated_at": failed_at,
            }
        )
        _atomic_write_json(self._status_path(route_scope, proposal_id), status)
        return status

    def _pending_root(self, route_scope: str) -> Path:
        return self.team_root / "proposals" / route_scope / "pending"

    def _pending_path(self, route_scope: str, proposal_id: str, payload_hash: str) -> Path:
        return self._pending_root(route_scope) / f"{proposal_id}-{_digest_token(payload_hash)}.json"

    def _status_path(self, route_scope: str, proposal_id: str) -> Path:
        return self.team_root / "proposals" / route_scope / "status" / f"{proposal_id}.json"

    def _read_pending(self, route_scope: str, proposal_id: str) -> dict[str, Any] | None:
        paths = list(self._pending_root(route_scope).glob(f"{proposal_id}-*.json"))
        if not paths:
            return None
        if len(paths) != 1:
            raise GeneratedAssetConflictError("generated_proposal_id_conflict")
        return json.loads(paths[0].read_text(encoding="utf-8"))

    def _read_status(self, route_scope: str, proposal_id: str) -> dict[str, Any] | None:
        path = self._status_path(route_scope, proposal_id)
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


def append_recent_error(
    current: Any,
    error: str,
    recorded_at: str,
    *,
    limit: int = 8,
    duration_ms: int = 0,
) -> list[dict[str, Any]]:
    items = [
        dict(item)
        for item in (current if isinstance(current, list) else [])
        if isinstance(item, Mapping)
    ]
    items.append(
        {
            "error": str(error)[:1000],
            "recorded_at": str(recorded_at),
            "duration_ms": max(0, int(duration_ms)),
        }
    )
    return items[-max(1, int(limit)):]


def proposal_attempt_duration_ms(
    status: Mapping[str, Any],
    *,
    current_epoch: float | None = None,
) -> int:
    started = float(status.get("attempt_started_at_epoch", 0.0) or 0.0)
    if started <= 0:
        return 0
    finished = time.time() if current_epoch is None else float(current_epoch)
    return max(0, round((finished - started) * 1000))


def _generated_route_search_enabled(route_scope: str) -> bool:
    return str(route_scope) in _GENERATED_SEARCH_ROUTE_SCOPES


def _generated_search_entry_content_hash(
    entry: Mapping[str, Any],
    canonical_revision: int,
) -> str:
    heads = dict(entry.get("heads", {}))
    refs: list[Mapping[str, Any]] = []
    for name in ("latest_owner", "latest_owner_confirmed"):
        value = heads.get(name)
        if isinstance(value, Mapping):
            refs.append(value)
    refs.extend(
        item
        for item in dict(heads.get("latest_shared", {})).values()
        if isinstance(item, Mapping)
    )
    for ref in refs:
        if int(ref.get("canonical_revision", 0) or 0) != int(
            canonical_revision
        ):
            continue
        content_hash = str(ref.get("canonical_content_hash", ""))
        if re.fullmatch(r"sha256:[0-9a-f]{64}", content_hash):
            return content_hash
    return ""


def _compact_design_artifact_member(
    value: Mapping[str, Any],
) -> dict[str, Any] | None:
    artifact_ref = value.get("artifact_ref")
    if not isinstance(artifact_ref, Mapping):
        return None
    canonical_resource_id = str(artifact_ref.get("artifact_id", ""))
    canonical_view_id = str(artifact_ref.get("artifact_view_id", ""))
    digest = str(value.get("full_version_digest", ""))
    scope_ref = str(value.get("governed_scope_ref", ""))
    if (
        artifact_ref.get("identity_kind") != "canonical_artifact"
        or not canonical_resource_id.startswith("cart_")
        or not canonical_view_id.startswith("cview_")
        or re.fullmatch(r"sha256:[0-9a-f]{64}", digest) is None
        or not scope_ref
    ):
        return None
    raw_terms = value.get("module_terms", [])
    terms = raw_terms if isinstance(raw_terms, list) else []
    return {
        "canonical_resource_id": canonical_resource_id[:192],
        "canonical_view_id": canonical_view_id[:192],
        "full_version_digest": digest,
        "governed_scope_ref": scope_ref[:512],
        "title": str(value.get("title", ""))[:500],
        "document_role": str(value.get("document_role", ""))[:128],
        "binding_display": safe_design_member_binding_display(
            value.get("binding_display", "")
        ),
        "module_terms": [
            str(item)[:200]
            for item in terms[:_DESIGN_SEARCH_COMPACT_MEMBER_TERM_LIMIT]
            if isinstance(item, str) and item.strip()
        ],
    }
def _compact_design_artifact_members(value: Any) -> list[dict[str, Any]]:
    if not isinstance(value, list):
        return []
    result: list[dict[str, Any]] = []
    seen: set[str] = set()
    for item in value:
        if not isinstance(item, Mapping):
            continue
        compact = _compact_design_artifact_member(item)
        if compact is None:
            continue
        canonical_view_id = str(compact["canonical_view_id"])
        if canonical_view_id in seen:
            continue
        seen.add(canonical_view_id)
        result.append(compact)
        if len(result) >= _DESIGN_SEARCH_COMPACT_MEMBER_LIMIT:
            break
    return result


def _generated_search_lexical_terms(value: Any) -> list[str]:
    try:
        return bounded_search_query_terms(
            value,
            reason_prefix="generated_search_query",
        )
    except ValueError as exc:
        raise GeneratedAssetValidationError(str(exc)) from exc


def _generated_search_terms(value: str, *, limit: int) -> list[str]:
    return sparse_search_document_terms(
        [value],
        max_terms=limit,
    )


def _generated_binding_receipts(
    manifest: Mapping[str, Any],
) -> list[dict[str, Any]]:
    raw = manifest.get("binding_receipts", [])
    if not isinstance(raw, list):
        raise GeneratedAssetValidationError(
            "generated_binding_receipts_invalid"
        )
    result: list[dict[str, Any]] = []
    for value in raw:
        if (
            not isinstance(value, Mapping)
            or set(value) != _GENERATED_BINDING_RECEIPT_FIELDS
        ):
            raise GeneratedAssetValidationError(
                "generated_binding_receipt_schema_invalid"
            )
        receipt = _json_clone(dict(value))
        for field_name in (
            "proposal_id",
            "owner_user_id",
            "origin_endpoint_id",
            "local_resource_id",
            "canonical_resource_id",
        ):
            if not _SAFE_ID.fullmatch(str(receipt.get(field_name, ""))):
                raise GeneratedAssetValidationError(
                    f"generated_binding_receipt_{field_name}_invalid"
                )
        for field_name in (
            "proposal_payload_hash",
            "local_content_hash",
            "accepted_canonical_content_hash",
        ):
            if re.fullmatch(
                r"sha256:[0-9a-f]{64}",
                str(receipt.get(field_name, "")),
            ) is None:
                raise GeneratedAssetValidationError(
                    f"generated_binding_receipt_{field_name}_invalid"
                )
        for field_name in (
            "local_revision",
            "accepted_canonical_revision",
            "receipt_cursor",
        ):
            raw_number = receipt.get(field_name)
            if (
                isinstance(raw_number, bool)
                or not isinstance(raw_number, int)
                or raw_number < 1
            ):
                raise GeneratedAssetValidationError(
                    f"generated_binding_receipt_{field_name}_invalid"
                )
        if receipt.get("binding_action") not in {"created", "bound"}:
            raise GeneratedAssetValidationError(
                "generated_binding_receipt_action_invalid"
            )
        result.append(receipt)
    return result


def _generated_contributor_user_ids(
    manifest: Mapping[str, Any],
) -> list[str]:
    return sorted(
        {
            str(receipt["owner_user_id"])
            for receipt in _generated_binding_receipts(manifest)
        }
    )


def _generated_search_partitions(
    document: Mapping[str, Any],
) -> list[str]:
    partitions: list[str] = []
    acl = dict(document.get("acl_partition", {}))
    if acl.get("kind") == "owner_private" and acl.get("owner_user_id"):
        partitions.append(f"owner:{acl['owner_user_id']}")
    active_grants = [
        grant
        for grant in dict(document.get("publication_grants", {})).values()
        if isinstance(grant, Mapping) and grant.get("state") == "active"
    ]
    if active_grants:
        partitions.extend(
            partition
            for grant in active_grants
            if (
                partition := _generated_scope_partition(
                    str(grant.get("scope_ref", "")).strip(),
                    int(grant.get("acl_version", 0) or 0),
                    int(
                        grant.get("scope_lifecycle_epoch", 0) or 0
                    ),
                )
            )
        )
        partitions.extend(
            f"access:{principal_ref}"
            for principal_ref in {
                str(principal_ref).strip()
                for grant in active_grants
                for principal_ref in grant.get("access_principals", [])
            }
            if _valid_access_principal(principal_ref)
        )
        partitions.extend(
            f"access-scope:{scope_ref}:{principal_ref}"
            for grant in active_grants
            for scope_ref in [str(grant.get("scope_ref", "")).strip()]
            for principal_ref in {
                str(value).strip()
                for value in grant.get("access_principals", [])
            }
            if scope_ref and _valid_access_principal(principal_ref)
        )
    return list(dict.fromkeys(partitions))


def _generated_scope_partition(
    scope_ref: str,
    acl_version: int,
    lifecycle_epoch: int,
) -> str:
    if not scope_ref or int(acl_version) < 1 or int(lifecycle_epoch) < 1:
        return ""
    return (
        f"scope:{scope_ref}:acl:{int(acl_version)}:"
        f"lifecycle:{int(lifecycle_epoch)}"
    )


def _valid_access_principal(value: str) -> bool:
    kind, separator, subject = str(value).partition(":")
    return bool(
        separator
        and kind in {"user", "team"}
        and _SAFE_ID.fullmatch(subject)
    )


def _principal_matches_access(
    principal: AuthenticatedPrincipal,
    access_principals: Any,
) -> bool:
    if not isinstance(access_principals, (list, tuple, set, frozenset)):
        return False
    allowed = {str(item) for item in access_principals}
    return bool(
        {
            f"user:{principal.user_id}",
            f"team:{principal.team_id}",
        }
        & allowed
    )


def _generated_authorized_scope_partitions(
    raw_items: Any,
    *,
    requested_scope_refs: set[str] | None = None,
) -> list[str]:
    if not isinstance(raw_items, list):
        return []
    partitions: list[str] = []
    for raw in raw_items:
        if not isinstance(raw, Mapping):
            continue
        scope_ref = str(raw.get("scope_ref", "")).strip()
        if (
            not scope_ref
            or requested_scope_refs is not None
            and scope_ref not in requested_scope_refs
        ):
            continue
        partition = _generated_scope_partition(
            scope_ref,
            int(raw.get("acl_version", 0) or 0),
            int(raw.get("lifecycle_epoch", 0) or 0),
        )
        if partition:
            partitions.append(partition)
    return list(dict.fromkeys(partitions))


def _generated_search_sqlite_bytes(
    *,
    route_scope: str,
    generation_id: str,
    documents: Sequence[Mapping[str, Any]],
) -> bytes:
    resource_partitions: set[tuple[str, str]] = set()
    contributor_resources: dict[tuple[str, str], str] = {}
    postings: dict[str, set[str]] = {}
    for document in documents:
        resource_id = str(document.get("canonical_resource_id", ""))
        if not _SAFE_ID.fullmatch(resource_id):
            raise GeneratedAssetValidationError(
                "generated_search_document_resource_id_invalid"
            )
        terms = sparse_search_document_terms(
            [
                [
                    document.get("subject", ""),
                    document.get("canonical_name", ""),
                    document.get("object_aliases", []),
                ],
                [
                    document.get("design_domain", ""),
                    document.get("object_kind", ""),
                    document.get("design_object_key", ""),
                ],
                document.get("module_terms", []),
                document.get("tags", []),
                [
                    document.get("intents", []),
                    document.get("question_types", []),
                ],
            ],
            max_terms=_GENERATED_SEARCH_MAX_DOCUMENT_TERMS,
        )
        contributor_user_ids = [
            str(item)
            for item in document.get("contributor_user_ids", [])
            if _SAFE_ID.fullmatch(str(item))
        ]
        if len(contributor_user_ids) != len(
            document.get("contributor_user_ids", [])
        ):
            raise GeneratedAssetValidationError(
                "generated_search_contributor_user_ids_invalid"
            )
        for partition in _generated_search_partitions(document):
            resource_partitions.add((partition, resource_id))
        for contributor_user_id in contributor_user_ids:
            contributor_resources[(contributor_user_id, resource_id)] = str(
                document.get("updated_at", "")
            )
        for term in terms:
            postings.setdefault(term, set()).add(resource_id)

    connection = sqlite3.connect(":memory:")
    try:
        connection.executescript(
            """
            PRAGMA journal_mode = OFF;
            PRAGMA synchronous = OFF;
            PRAGMA temp_store = MEMORY;
            CREATE TABLE search_meta (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            ) WITHOUT ROWID;
            CREATE TABLE resource_partitions (
                partition_key TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                PRIMARY KEY (partition_key, resource_id)
            ) WITHOUT ROWID;
            CREATE INDEX resource_partition_by_resource
                ON resource_partitions(resource_id, partition_key);
            CREATE TABLE postings (
                term TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                PRIMARY KEY (term, resource_id)
            ) WITHOUT ROWID;
            CREATE INDEX postings_by_resource
                ON postings(resource_id, term);
            CREATE TABLE contributors (
                contributor_user_id TEXT NOT NULL,
                resource_id TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (contributor_user_id, resource_id)
            ) WITHOUT ROWID;
            """
        )
        connection.executemany(
            "INSERT INTO search_meta(key, value) VALUES(?, ?)",
            [
                ("index_schema_version", GENERATED_SEARCH_INDEX_SCHEMA),
                ("route_scope", route_scope),
                ("generation_id", generation_id),
                (
                    "candidate_budget",
                    str(_GENERATED_SEARCH_CANDIDATE_BUDGET),
                ),
            ],
        )
        connection.executemany(
            "INSERT INTO resource_partitions("
            "partition_key, resource_id) VALUES(?, ?)",
            sorted(resource_partitions),
        )
        connection.executemany(
            "INSERT INTO contributors("
            "contributor_user_id, resource_id, updated_at) "
            "VALUES(?, ?, ?)",
            [
                (contributor_user_id, resource_id, updated_at)
                for (
                    contributor_user_id,
                    resource_id,
                ), updated_at in sorted(contributor_resources.items())
            ],
        )
        connection.executemany(
            "INSERT INTO postings(term, resource_id) VALUES(?, ?)",
            [
                (term, resource_id)
                for term, resource_ids in sorted(postings.items())
                for resource_id in sorted(resource_ids)
            ],
        )
        connection.commit()
        return bytes(connection.serialize())
    finally:
        connection.close()


def _digest_token(value: str) -> str:
    token = str(value).removeprefix("sha256:")
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise GeneratedAssetValidationError("sha256_digest_invalid")
    return token


def _commit_id(proposal_id: str, payload_hash: str, suffix: str = "") -> str:
    material = f"{proposal_id}:{payload_hash}:{suffix}"
    return f"generated_{_digest_token(sha256_text(material))[:32]}"


def _commit_variant_token(
    objects: Sequence[CommitObject],
    *,
    receipt_payload: Mapping[str, Any],
    canonical_base: Mapping[str, Any],
    head_update: Mapping[str, Any] | None = None,
    manifest_update: Mapping[str, Any] | None = None,
    search_generation: Mapping[str, Any] | None = None,
    metadata: Mapping[str, Any] | None = None,
) -> str:
    """Return a stable id fragment for one exact staged plan variant.

    A Proposal can be semantically re-decided after a target CAS conflict.
    Reusing the old commit id would collide with the discarded journal even
    though the new plan correctly observes a later canonical revision.
    """

    material = {
        "objects": [item.to_dict(include_content=False) for item in objects],
        "receipt_payload": _json_clone(dict(receipt_payload)),
        "canonical_base": _json_clone(dict(canonical_base)),
        "head_update": _json_clone(dict(head_update or {})),
        "manifest_update": _json_clone(dict(manifest_update or {})),
        "search_generation": _json_clone(dict(search_generation or {})),
        "metadata": _json_clone(dict(metadata or {})),
    }
    return _digest_token(sha256_text(_canonical_json(material)))[:24]


def _grant_id(scope_ref: str) -> str:
    return f"grant_{_digest_token(sha256_text(scope_ref))[:24]}"


def _payload_hash(value: Mapping[str, Any], *, exclude: set[str] | None = None) -> str:
    copied = {key: item for key, item in value.items() if key not in (exclude or set())}
    serialized = json.dumps(copied, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return sha256_text(serialized)


def generated_command_payload_hash(command: Mapping[str, Any]) -> str:
    return _payload_hash(command, exclude={"command_payload_hash"})


def _json_clone(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False))


def _canonical_json(value: Any) -> str:
    return json.dumps(
        value,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )


def _atomic_write_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2).encode("utf-8") + b"\n"
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
    tmp.write_bytes(content)
    atomic_replace(tmp, path)


__all__ = [
    "CanonicalRevisionRef",
    "CentralGeneratedAssetRepository",
    "GeneratedAssetAuthorizationError",
    "GeneratedAssetConflictError",
    "GeneratedDecisionStaleError",
    "GeneratedAssetValidationError",
    "GeneratedCatalogGapError",
    "GeneratedProposalEngine",
    "GeneratedRouteDecision",
    "GeneratedRouteStrategy",
    "GENERATED_SEARCH_INDEX_SCHEMA",
    "generated_command_payload_hash",
]
